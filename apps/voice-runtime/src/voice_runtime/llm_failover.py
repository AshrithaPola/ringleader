"""A fallback LLM behind the same interface, with a circuit breaker per provider (D42).

The deployment's primary and fallback LLMs sit in one Pipecat `LLMSwitcher`, which Flows and the
pipeline treat as a single LLM. Which one answers is decided here:

- **Per turn:** the primary, unless its circuit breaker is open; then the fallback (if its own
  breaker allows). When the primary's breaker lets a trial through again, the next turn tries it.
- **On failure:** a timeout, a dropped connection, a 5xx or a rate limit (429) from the active LLM
  counts against its breaker, and ProviderFailureHandler switches to the other LLM and retries the
  reply there once (with the usual filler line). Groq's limits are per model, so a 429 on the
  primary model leaves the fallback model's own budget (D53). Other errors (a 4xx, a bad key)
  don't switch: they are bugs or configuration to fix, and the existing escalation handles them.
- **Breakers are per provider and model, for the whole process**, so one call's outage spares the
  next call the wait: after `failures` timeouts, 5xx or 429s within `window_s`, the provider is skipped
  for `open_s`, then one trial request decides (half-open).

Metrics per provider: requests by outcome, first-token latency, failovers and breaker state. When
both LLMs are at one provider (Groq's two models, D53) they are labelled provider/model instead.
"""

import time
from collections import deque
from collections.abc import Callable
from typing import Any, Literal

from loguru import logger
from pipecat.frames.frames import ManuallySwitchServiceFrame
from pipecat.pipeline.llm_switcher import LLMSwitcher
from pipecat.pipeline.service_switcher import ServiceSwitcherStrategyManual
from pipecat.processors.frame_processor import FrameProcessor

from voice_runtime.config import Deployment
from voice_runtime.observability import LLM_BREAKER, LLM_FAILOVERS, LLM_FIRST_TOKEN, LLM_REQUESTS

FailureKind = Literal["timeout", "server_error", "rate_limited", "other"]
State = Literal["closed", "open", "half_open"]
STATE_VALUE = {"closed": 0, "half_open": 1, "open": 2}
DEFAULTS = {"failures": 3, "window_s": 60, "open_s": 30}


def classify(exception: BaseException | None, error: str = "") -> FailureKind:
    """Timeouts, dropped connections, 5xx and 429 switch LLMs; anything else doesn't (D42, D53)."""
    if exception is None:
        return "timeout" if "timeout" in error.lower() else "other"
    name = type(exception).__name__
    if isinstance(exception, TimeoutError) or name in {"APITimeoutError", "ReadTimeout"}:
        return "timeout"
    if name in {"APIConnectionError", "ConnectError", "RemoteProtocolError", "InternalServerError"}:
        return "server_error"
    status = getattr(exception, "status_code", None)
    if name == "RateLimitError" or status == 429:  # Groq's free tier, any provider's burst
        return "rate_limited"
    if isinstance(status, int) and status >= 500:  # Anthropic's 529 "overloaded" too
        return "server_error"
    return "other"


class CircuitBreaker:
    """closed → open after `failures` failures within `window_s`; open → half-open after `open_s`;
    half-open lets one trial through: a success closes it, a failure opens it again."""

    def __init__(
        self,
        provider: str,
        model: str,
        *,
        failures: int = 3,
        window_s: float = 60,
        open_s: float = 30,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.provider, self.model = provider, model
        self.failures, self.window_s, self.open_s = failures, window_s, open_s
        self._clock = clock
        self._recent: deque[float] = deque()
        self._opened_at: float | None = None
        self._trial_in_flight = False
        self._trial_at = 0.0
        self._publish()

    @property
    def state(self) -> State:
        if self._opened_at is None:
            return "closed"
        return "half_open" if self._clock() - self._opened_at >= self.open_s else "open"

    def allow(self) -> bool:
        """May a request go to this provider now? Half-open admits one trial at a time."""
        state = self.state
        if state == "closed":
            return True
        # A trial claimed by a call that never sent a request expires after another open_s.
        stale = self._clock() - self._trial_at >= self.open_s
        if state == "half_open" and (not self._trial_in_flight or stale):
            self._trial_in_flight, self._trial_at = True, self._clock()
            return True
        return False

    def record_success(self) -> None:
        self._recent.clear()
        self._opened_at, self._trial_in_flight = None, False
        self._publish()

    def record_failure(self) -> None:
        now = self._clock()
        if self.state == "half_open":  # the trial failed: open for another full period
            self._opened_at, self._trial_in_flight = now, False
            self._publish()
            return
        self._recent.append(now)
        while self._recent and now - self._recent[0] > self.window_s:
            self._recent.popleft()
        if len(self._recent) >= self.failures and self._opened_at is None:
            self._opened_at = now
            logger.warning("LLM circuit breaker opened", provider=self.provider, model=self.model)
        self._publish()

    def _publish(self) -> None:
        LLM_BREAKER.labels(self.provider, self.model).set(STATE_VALUE[self.state])


_BREAKERS: dict[tuple[str, str], CircuitBreaker] = {}


def breaker_for(provider: str, model: str, d: Deployment) -> CircuitBreaker:
    """The process-wide breaker for a provider and model (the first deployment's settings win)."""
    key = (provider, model)
    if key not in _BREAKERS:
        cfg = d.providers.llm_circuit_breaker
        _BREAKERS[key] = CircuitBreaker(
            provider,
            model,
            failures=(cfg.failures if cfg else None) or DEFAULTS["failures"],
            window_s=(cfg.window_s if cfg else None) or DEFAULTS["window_s"],
            open_s=(cfg.open_s if cfg else None) or DEFAULTS["open_s"],
        )
    return _BREAKERS[key]


def reset_breakers() -> None:  # tests
    _BREAKERS.clear()


class FailoverLLM(LLMSwitcher[ServiceSwitcherStrategyManual]):
    """The LLMSwitcher a deployment with a fallback gets; carries its LLMFailover."""

    failover: "LLMFailover"


class LLMFailover:
    """Chooses between the primary and fallback LLMs inside one LLMSwitcher (D42)."""

    def __init__(
        self,
        d: Deployment,
        switcher: LLMSwitcher[ServiceSwitcherStrategyManual],
        primary: FrameProcessor,
        fallback: FrameProcessor,
        *,
        breakers: tuple[CircuitBreaker, CircuitBreaker] | None = None,
    ) -> None:
        assert d.providers.llm_fallback is not None
        self.d, self.switcher = d, switcher
        self.primary, self.fallback = primary, fallback
        p, f = d.providers.llm, d.providers.llm_fallback
        same = p.provider == f.provider
        self._names = {
            id(primary): f"{p.provider}/{p.model}" if same else p.provider,
            id(fallback): f"{f.provider}/{f.model}" if same else f.provider,
        }
        self._breakers = {
            id(primary): breakers[0] if breakers else breaker_for(p.provider, p.model, d),
            id(fallback): breakers[1] if breakers else breaker_for(f.provider, f.model, d),
        }
        self._started_at: dict[int, float] = {}
        self._answered: set[int] = set()  # replies whose first token was already counted
        self.active = primary
        # Start on the fallback if the primary is known to be down (no wait on the first turn).
        if not self.breaker(primary).allow() and self.breaker(fallback).allow():
            self._set_initial(fallback)

    # -- who is who ------------------------------------------------------------------------

    @property
    def services(self) -> list[FrameProcessor]:
        return [self.primary, self.fallback]

    def owns(self, processor: Any) -> bool:
        return processor is self.primary or processor is self.fallback

    def name(self, service: FrameProcessor) -> str:
        return self._names[id(service)]

    def breaker(self, service: FrameProcessor) -> CircuitBreaker:
        return self._breakers[id(service)]

    def other(self, service: FrameProcessor) -> FrameProcessor:
        return self.fallback if service is self.primary else self.primary

    # -- decisions ---------------------------------------------------------------------------

    async def fail_over(self, failed: FrameProcessor, kind: FailureKind) -> bool:
        """Count a failure against `failed`; switch to the other LLM if it may take requests.
        Returns whether the reply should be retried on the other LLM."""
        self.record(failed, kind)
        if kind == "other" or failed is not self.active:
            return False
        target = self.other(failed)
        if not target.is_usable or not self.breaker(target).allow():
            return False
        await self._switch(target, kind)
        return True

    async def choose_for_turn(self) -> None:
        """Before a new caller turn: back to the primary when its breaker allows, or off it
        while its breaker is open."""
        if self.active is self.fallback and self.breaker(self.primary).state != "open":
            if self.primary.is_usable and self.breaker(self.primary).allow():
                await self._switch(self.primary, "recovered")
        elif (
            self.active is self.primary
            and self.breaker(self.primary).state == "open"
            and self.fallback.is_usable
            and self.breaker(self.fallback).allow()
        ):
            await self._switch(self.fallback, "breaker")

    def record(self, service: FrameProcessor, outcome: str) -> None:
        LLM_REQUESTS.labels(self.d.customer.id, self.name(service), outcome).inc()
        if outcome in ("timeout", "server_error", "rate_limited"):
            self.breaker(service).record_failure()
        self._started_at.pop(id(service), None)

    def reply_started(self, service: FrameProcessor, now: float) -> None:
        self._started_at.setdefault(id(service), now)
        self._answered.discard(id(service))

    def first_token(self, service: FrameProcessor, now: float) -> None:
        if id(service) in self._answered:
            return
        self._answered.add(id(service))
        started = self._started_at.pop(id(service), None)
        if started is not None:
            LLM_FIRST_TOKEN.labels(self.d.customer.id, self.name(service)).observe(now - started)
        self.breaker(service).record_success()
        LLM_REQUESTS.labels(self.d.customer.id, self.name(service), "ok").inc()

    async def _switch(self, target: FrameProcessor, reason: str) -> None:
        source, self.active = self.active, target
        LLM_FAILOVERS.labels(self.d.customer.id, self.name(source), self.name(target), reason).inc()
        logger.warning("switching LLM", to=self.name(target), reason=reason)
        # An ordered control frame: it reaches the switcher before any retry queued after it.
        await self.switcher.queue_frame(ManuallySwitchServiceFrame(service=target))

    def _set_initial(self, service: FrameProcessor) -> None:
        """Before the pipeline starts, so no frame is needed (private: pinned pipecat)."""
        self.switcher.strategy._active_service = service
        self.active = service
        LLM_FAILOVERS.labels(
            self.d.customer.id, self.name(self.primary), self.name(service), "breaker"
        ).inc()
