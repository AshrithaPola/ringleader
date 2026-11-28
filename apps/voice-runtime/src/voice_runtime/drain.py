"""Graceful shutdown (D44): on SIGTERM, stop taking new calls and let active ones finish.

Uvicorn's own shutdown closes every open connection at once, websockets included, which would
cut off every call in progress. So the first SIGTERM (or SIGINT) only starts **draining**:

1. New calls are refused: `/healthz` answers 503 so a load balancer stops sending them, a new
   phone call that still arrives hears the call-back line and is hung up, and a new browser
   session gets 503. A media stream whose call we already answered is still taken.
2. Active calls go on, up to `DRAIN_TIMEOUT_S` (default 300 s; set the orchestrator's grace
   period above it).
3. Calls still going at the limit hear a short apology and are ended, then the server exits.

A second signal skips the wait. Only then does uvicorn's normal shutdown run.
"""

import asyncio
import signal
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from types import FrameType

import uvicorn
from loguru import logger

from voice_runtime.observability import DRAINING

DEFAULT_DRAIN_TIMEOUT_S = 300.0
END_GRACE_S = 10.0  # after the apology is queued, how long a call may take to end
DRAIN_LINE = (
    "I'm sorry, I have to end this call now. Please call back in a few minutes and we'll pick "
    "up where we left off."
)

Stop = Callable[[str], Awaitable[None]]  # speak this line, then end the call


class CallTracker:
    """The calls this process is handling, and whether it still takes new ones."""

    def __init__(self) -> None:
        self.accepting = True
        self._calls: dict[str, Stop] = {}
        self._idle = asyncio.Event()
        self._idle.set()

    @property
    def active(self) -> int:
        return len(self._calls)

    @asynccontextmanager
    async def track(self, call_id: str, stop: Stop) -> AsyncIterator[None]:
        self._calls[call_id] = stop
        self._idle.clear()
        try:
            yield
        finally:
            self._calls.pop(call_id, None)
            if not self._calls:
                self._idle.set()

    def start_draining(self) -> None:
        if self.accepting:
            self.accepting = False
            DRAINING.set(1)
            logger.warning("draining: no new calls", active_calls=self.active)

    async def drain(self, timeout_s: float, end_grace_s: float = END_GRACE_S) -> int:
        """Wait for active calls to finish; end the ones still going after `timeout_s`.
        Returns how many had to be ended."""
        self.start_draining()
        try:
            await asyncio.wait_for(self._idle.wait(), timeout_s)
            logger.info("drained: every call finished")
            return 0
        except TimeoutError:
            pass
        left = list(self._calls.items())
        logger.warning("drain limit reached; ending calls", calls=len(left))
        await asyncio.gather(*(stop(DRAIN_LINE) for _, stop in left), return_exceptions=True)
        try:
            await asyncio.wait_for(self._idle.wait(), end_grace_s)
        except TimeoutError:
            logger.error("calls did not end after the apology", calls=self.active)
        return len(left)


class DrainingServer(uvicorn.Server):
    """uvicorn, except the first exit signal drains calls before the real shutdown starts."""

    def __init__(self, config: uvicorn.Config, tracker: CallTracker, drain_timeout_s: float):
        super().__init__(config)
        self.tracker, self.drain_timeout_s = tracker, drain_timeout_s
        self._drain_task: asyncio.Task[int] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._signalled = False

    async def serve(self, sockets: list[object] | None = None) -> None:  # type: ignore[override]
        self._loop = asyncio.get_running_loop()
        await super().serve(sockets)  # type: ignore[arg-type]

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        if self._signalled or self._loop is None:
            logger.warning("second signal: shutting down now", active_calls=self.tracker.active)
            self.should_exit = True
            if sig == signal.SIGINT:
                self.force_exit = True
            return
        self._signalled = True
        self._loop.call_soon_threadsafe(self._begin_drain)

    def _begin_drain(self) -> None:
        if self._drain_task is None:
            self._drain_task = asyncio.create_task(self._drain_then_exit())

    async def _drain_then_exit(self) -> int:
        ended = await self.tracker.drain(self.drain_timeout_s)
        self.should_exit = True  # now uvicorn closes connections; none are calls any more
        return ended
