"""The live runs' rate limiter (D53), on a fake clock: nothing sleeps, nothing is called."""

import asyncio
import json
from typing import Any

import httpx2
import pytest

from evals.ratelimit import (
    GROQ_FREE,
    Limits,
    RateLimiter,
    ThrottledTransport,
    estimate_tokens,
    limits_for,
    parse_duration,
    retry_wait,
)


class Clock:
    """A clock that only moves when the limiter sleeps."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(round(seconds, 3))
        self.now += seconds


def limiter(rpm: int = 30, tpm: int = 8_000) -> tuple[RateLimiter, Clock]:
    clock = Clock()
    return RateLimiter(Limits(rpm, tpm), clock=clock, sleep=clock.sleep), clock


def test_requests_go_at_once_while_the_minute_has_room() -> None:
    lim, clock = limiter(rpm=3)
    for _ in range(3):
        asyncio.run(lim.acquire(100))
    assert clock.slept == [] and lim.stats.requests == 3


def test_the_fourth_request_waits_for_the_first_to_age_out() -> None:
    lim, clock = limiter(rpm=3)
    for gap in (0, 10, 10):
        clock.now += gap
        asyncio.run(lim.acquire(100))
    asyncio.run(lim.acquire(100))
    assert clock.slept == [40.0]  # the first went at t=0; 60 s later it no longer counts
    assert lim.stats.waited_s == pytest.approx(40.0)


def test_tokens_are_limited_as_well_as_requests() -> None:
    lim, clock = limiter(tpm=8_000)
    asyncio.run(lim.acquire(5_000))
    clock.now += 5
    asyncio.run(lim.acquire(2_000))
    asyncio.run(lim.acquire(2_000))  # 9,000 in the minute: waits for the 5,000 to age out
    assert clock.slept == [55.0]


def test_a_request_bigger_than_a_minutes_budget_goes_alone() -> None:
    lim, clock = limiter(tpm=8_000)
    asyncio.run(lim.acquire(20_000))  # an empty window: it goes (the provider decides)
    asyncio.run(lim.acquire(100))
    assert clock.slept == [60.0]


def test_pace_waits_for_an_empty_window_and_a_429_blocks_everything() -> None:
    lim, clock = limiter()
    asyncio.run(lim.acquire(100))
    clock.now += 15
    assert asyncio.run(lim.pace()) == pytest.approx(45.0)
    assert asyncio.run(lim.pace()) == 0
    lim.block(7.5)
    asyncio.run(lim.acquire(100))
    assert clock.slept[-1] == 7.5


@pytest.mark.parametrize(
    ("value", "seconds"),
    [("7.66s", 7.66), ("2m59.56s", 179.56), ("1h2m3s", 3723.0), ("250ms", 0.25), ("12", 12.0),
     ("", None), ("soon", None)],
)  # fmt: skip
def test_groq_reset_durations_parse(value: str, seconds: float | None) -> None:
    assert parse_duration(value) == (pytest.approx(seconds) if seconds is not None else None)


def test_a_429_says_how_long_to_wait() -> None:
    assert retry_wait(httpx2.Headers({"retry-after": "3"}), 0) == 3
    reset = {"x-ratelimit-reset-tokens": "7.66s", "x-ratelimit-reset-requests": "2.1s"}
    assert retry_wait(httpx2.Headers(reset), 0) == pytest.approx(7.66)
    assert retry_wait(httpx2.Headers({}), 2) == 4  # backoff when the response says nothing


def test_tokens_are_estimated_from_the_body_and_a_short_reply() -> None:
    body = json.dumps({"messages": [{"role": "user", "content": "x" * 400}],
                       "max_completion_tokens": 512}).encode()  # fmt: skip
    req = httpx2.Request("POST", "https://api.groq.com/openai/v1/chat/completions", content=body)
    assert estimate_tokens(req) == len(body) // 4 + 150


def test_the_free_plan_is_the_default_only_on_groqs_free_plan() -> None:
    assert limits_for("groq", "openai/gpt-oss-120b", "free") == GROQ_FREE["openai/gpt-oss-120b"]
    assert limits_for("groq", "openai/gpt-oss-120b", "developer") is None
    # Every Groq model a deployment may name is throttled on the free plan, Qwen included.
    assert limits_for("groq", "qwen/qwen3.8-27b", "free") == Limits(30, 8_000, 1_000, 200_000)
    assert limits_for("anthropic", "claude-haiku-5-5", "free") is None


def _transport(
    replies: list[int], lim: RateLimiter, **kw: Any
) -> tuple[ThrottledTransport, list[int]]:
    seen: list[int] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        status = replies.pop(0) if replies else 200
        seen.append(status)
        headers = {"retry-after": "2"} if status == 429 else {}
        return httpx2.Response(status, json={}, headers=headers)

    return ThrottledTransport(lim, inner=httpx2.MockTransport(handle), **kw), seen


def _post(transport: ThrottledTransport) -> int:
    async def go() -> int:
        async with httpx2.AsyncClient(transport=transport) as client:
            r = await client.post("https://api.groq.com/openai/v1/chat/completions", json={})
            return r.status_code

    return asyncio.run(go())


def test_a_429_is_waited_out_and_retried() -> None:
    lim, clock = limiter()
    transport, seen = _transport([429, 429], lim)
    assert _post(transport) == 200
    assert seen == [429, 429, 200] and clock.slept == [2.0, 2.0]
    assert lim.stats.rate_limited == 2 and lim.stats.requests == 3


def test_retries_stop_and_the_429_goes_back_to_the_caller() -> None:
    lim, _ = limiter()
    transport, seen = _transport([429] * 5, lim, max_retries=2)
    assert _post(transport) == 429 and len(seen) == 3
    # A wait longer than max_wait_s is a daily limit: no point holding the call for it.
    lim2, clock2 = limiter()
    transport, seen = _transport([429], lim2, max_wait_s=1)
    assert _post(transport) == 429 and seen == [429] and clock2.slept == []
