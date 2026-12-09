"""Keeping a live eval run inside the LLM provider's rate limits (D53).

Groq's free plan limits each model, per organization, to 30 requests and 8,000 tokens a minute
and 1,000 requests and 200,000 tokens a day (https://console.groq.com/docs/rate-limits,
2026-12-08). A live eval run is many calls back to back, so without care it hits a 429 within
the first minute. Three things keep it inside:

- **Pacing:** before each scenario, `RateLimiter.pace` waits until the last minute's requests
  have aged out, so every call starts with a full minute's budget.
- **Throttling:** `ThrottledTransport` sits under the LLM SDK (as its httpx2 transport) and
  holds each request until the rolling one-minute window has room for it: one request, and its
  tokens estimated as body characters / 4 plus an expected reply.
- **Retrying a 429:** it waits what the response says (retry-after, else Groq's
  x-ratelimit-reset-* headers, else a backoff) and sends the request again, up to `max_retries`.
  A wait longer than `max_wait_s` is a daily limit: the 429 goes back to the SDK, the call's
  failure handling takes it, and the run reports it.

A held request still counts towards the call: the caller hears the filler line, as on a slow
reply. So time spent throttled is recorded per run, and the latency scorer doesn't gate a
throttled run's latency (it reports it).
"""

import asyncio
import json
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx2
from loguru import logger

CHARS_PER_TOKEN = 4
EXPECTED_REPLY_TOKENS = 150  # a short spoken reply, plus low-effort reasoning
WINDOW_S = 60.0


@dataclass(frozen=True)
class Limits:
    rpm: int
    tpm: int
    rpd: int | None = None
    tpd: int | None = None


# Groq's free plan (see the module docstring). Keep in step with postcall_crew.cost.
GROQ_FREE = {
    "openai/gpt-oss-120b": Limits(rpm=30, tpm=8_000, rpd=1_000, tpd=200_000),
    "openai/gpt-oss-20b": Limits(rpm=30, tpm=8_000, rpd=1_000, tpd=200_000),
    # Preview model, compared live for latency (D54); limits from its response headers.
    "qwen/qwen3.8-27b": Limits(rpm=30, tpm=8_000, rpd=1_000, tpd=200_000),
}

Sleep = Callable[[float], Awaitable[None]]


@dataclass
class Stats:
    requests: int = 0
    tokens: int = 0  # estimated
    rate_limited: int = 0  # 429s received
    waited_s: float = 0.0  # held by the limiter or waiting out a 429
    waiting: int = 0  # requests being held right now


class RateLimiter:
    """A rolling one-minute window of requests and (estimated) tokens."""

    def __init__(
        self, limits: Limits, *, clock: Callable[[], float] = time.monotonic,
        sleep: Sleep = asyncio.sleep,
    ) -> None:  # fmt: skip
        self.limits, self._clock, self._sleep = limits, clock, sleep
        self._sent: deque[tuple[float, int]] = deque()  # (when, tokens)
        self._blocked_until = 0.0
        self._lock = asyncio.Lock()
        self.stats = Stats()

    def _trim(self, now: float) -> None:
        while self._sent and now - self._sent[0][0] >= WINDOW_S:
            self._sent.popleft()

    def delay(self, tokens: int) -> float:
        """Seconds until one more request of `tokens` fits the window (0: now)."""
        now = self._clock()
        self._trim(now)
        wait = max(0.0, self._blocked_until - now)
        requests, used = len(self._sent), sum(t for _, t in self._sent)
        # A request bigger than the whole minute's budget goes alone, into an empty window.
        need = min(tokens, self.limits.tpm)
        for when, t in self._sent:
            if requests < self.limits.rpm and used + need <= self.limits.tpm:
                break
            requests, used = requests - 1, used - t
            wait = max(wait, when + WINDOW_S - now)
        return wait

    async def acquire(self, tokens: int) -> None:
        async with self._lock:  # one at a time, in order
            while (wait := self.delay(tokens)) > 0:
                await self._hold(wait)
            self._sent.append((self._clock(), tokens))
            self.stats.requests += 1
            self.stats.tokens += tokens

    def block(self, seconds: float) -> None:
        """After a 429: nothing more goes until the provider said it may."""
        self._blocked_until = max(self._blocked_until, self._clock() + seconds)

    async def pace(self) -> float:
        """Before a scenario: wait until the window is empty. Returns the seconds waited."""
        async with self._lock:
            now = self._clock()
            self._trim(now)
            wait = max(self._blocked_until - now, *(w + WINDOW_S - now for w, _ in self._sent), 0)
            if wait > 0:
                await self._sleep(wait)  # between calls: not counted against a call
            return wait

    async def _hold(self, seconds: float) -> None:
        self.stats.waiting += 1
        try:
            await self._sleep(seconds)
        finally:
            self.stats.waiting -= 1
            self.stats.waited_s += seconds


def estimate_tokens(request: httpx2.Request) -> int:
    """The request's prompt (body characters / 4) and an expected short reply."""
    body = request.content
    expected = EXPECTED_REPLY_TOKENS
    try:
        sent = json.loads(body)
        cap = sent.get("max_completion_tokens") or sent.get("max_tokens")
        expected = min(int(cap), EXPECTED_REPLY_TOKENS) if cap else expected
    except (ValueError, TypeError, AttributeError):
        pass
    return len(body) // CHARS_PER_TOKEN + expected


_DURATION = re.compile(r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m(?!s))?(?:(\d+(?:\.\d+)?)s)?"
                       r"(?:(\d+(?:\.\d+)?)ms)?$")  # fmt: skip


def parse_duration(value: str) -> float | None:
    """Groq's reset headers: "7.66s", "2m59.56s", "1h2m3s", "250ms"; or plain seconds."""
    value = value.strip()
    try:
        return float(value)
    except ValueError:
        pass
    m = _DURATION.match(value)
    if not value or not m or not any(m.groups()):
        return None
    h, mins, s, ms = (float(g) if g else 0.0 for g in m.groups())
    return h * 3600 + mins * 60 + s + ms / 1000


def retry_wait(headers: httpx2.Headers, attempt: int) -> float:
    """How long a 429 says to wait: retry-after, else the later of Groq's reset headers, else
    an exponential backoff (1, 2, 4 ... s)."""
    if (v := headers.get("retry-after")) and (s := parse_duration(v)) is not None:
        return s
    resets = [parse_duration(headers.get(h, "")) for h in
              ("x-ratelimit-reset-tokens", "x-ratelimit-reset-requests")]  # fmt: skip
    known = [r for r in resets if r is not None]
    return max(known) if known else float(2**attempt)


class ThrottledTransport(httpx2.AsyncBaseTransport):
    """The LLM SDK's transport during a live eval run: throttles, and retries a 429."""

    def __init__(
        self,
        limiter: RateLimiter,
        inner: httpx2.AsyncBaseTransport | None = None,
        *,
        max_retries: int = 4,
        max_wait_s: float = 90.0,
    ) -> None:
        self.limiter, self.inner = limiter, inner or httpx2.AsyncHTTPTransport()
        self.max_retries, self.max_wait_s = max_retries, max_wait_s

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        tokens = estimate_tokens(request)
        attempt = 0
        while True:
            await self.limiter.acquire(tokens)
            response = await self.inner.handle_async_request(request)
            if response.status_code != 429:
                return response
            self.limiter.stats.rate_limited += 1
            await response.aread()
            wait = retry_wait(response.headers, attempt)
            if attempt >= self.max_retries or wait > self.max_wait_s:
                logger.warning("LLM rate limit: giving up", wait_s=round(wait, 1), attempt=attempt)
                return response  # the call's own failure handling takes it from here
            await response.aclose()
            logger.warning("LLM rate limit: waiting", wait_s=round(wait, 1), attempt=attempt)
            self.limiter.block(wait)
            attempt += 1

    async def aclose(self) -> None:
        await self.inner.aclose()


def limits_for(provider: str, model: str, plan: str) -> Limits | None:
    """The limits a live run keeps to by default: Groq's free plan, when that is the plan."""
    if provider == "groq" and plan == "free":
        return GROQ_FREE.get(model)
    return None
