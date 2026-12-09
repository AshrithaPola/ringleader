"""The fallback LLM (D42): switch on a timeout, 5xx or 429 (D53), circuit breakers per provider, per-provider
metrics. Mocks only: the "LLMs" are stand-in stages and the scripted fake LLM; no provider is
called (LIVE_VERIFICATION lists what a real check needs)."""

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from pipecat.frames.frames import (
    Frame,
    LLMContextFrame,
    LLMRunFrame,
    ManuallySwitchServiceFrame,
    TranscriptionFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.workers.runner import WorkerRunner
from test_failures import ANSWER, SORRY, Sink, Stage
from test_flows import CLINIC, HAPPY_BOOKING, Call, ScriptedLLM

from voice_runtime.config import load_deployment
from voice_runtime.config.loader import DeploymentConfigError
from voice_runtime.failures import FILLER, ProviderFailureHandler
from voice_runtime.llm_failover import (
    LLM_BREAKER,
    LLM_FAILOVERS,
    LLM_FIRST_TOKEN,
    LLM_REQUESTS,
    CircuitBreaker,
    FailoverLLM,
    LLMFailover,
    classify,
    reset_breakers,
)
from voice_runtime.pipeline import (
    BudgetedGroqLLM,
    BudgetedOpenAILLM,
    build_services,
    with_fallback,
)

KEYS = {"DEEPGRAM_API_KEY": "dg", "GROQ_API_KEY": "gsk", "ANTHROPIC_API_KEY": "sk",
        "OPENAI_API_KEY": "sk-oa"}  # fmt: skip
# The clinic's two LLMs are both Groq models (D53), so metrics name them provider/model.
P, F = "groq/openai/gpt-oss-120b", "groq/openai/gpt-oss-20b"


@pytest.fixture(autouse=True)
def fresh_breakers() -> Iterator[None]:
    reset_breakers()
    yield
    reset_breakers()


class StatusError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status_code = status


class APIConnectionError(Exception):  # named like the SDKs' class; classify goes by name
    pass


class RateLimitError(Exception):  # likewise: the OpenAI (Groq) and Anthropic SDKs' 429
    pass


def count(metric: Any, *labels: str) -> float:
    return float(metric.labels(*labels)._value.get())


# -- classification ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exception", "error", "kind"),
    [
        (TimeoutError(), "", "timeout"),
        (None, "LLM completion timeout", "timeout"),
        (APIConnectionError(), "", "server_error"),
        (StatusError(500), "", "server_error"),
        (StatusError(503), "", "server_error"),
        (StatusError(529), "", "server_error"),  # Anthropic "overloaded"
        (StatusError(400), "", "other"),  # our bug: switching wouldn't fix it
        (StatusError(401), "", "other"),  # a bad key: fix the config
        (StatusError(429), "", "rate_limited"),  # per model at Groq: the fallback has its own
        (RateLimitError(), "", "rate_limited"),
        (ValueError("nope"), "", "other"),
        (None, "something odd", "other"),
    ],
)
def test_only_timeouts_5xx_and_429_switch(
    exception: Exception | None, error: str, kind: str
) -> None:
    assert classify(exception, error) == kind


# -- the circuit breaker ----------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_breaker_opens_after_failures_within_the_window_then_half_opens() -> None:
    clock = Clock()
    b = CircuitBreaker("p", f"m-{uuid.uuid4()}", failures=3, window_s=60, open_s=30, clock=clock)
    b.record_failure()
    clock.now += 61  # outside the window: forgotten
    b.record_failure()
    b.record_failure()
    assert b.state == "closed" and b.allow()
    b.record_failure()
    assert b.state == "open" and not b.allow()
    assert LLM_BREAKER.labels("p", b.model)._value.get() == 2
    clock.now += 30
    assert b.state == "half_open"
    assert b.allow()  # one trial...
    assert not b.allow()  # ...at a time
    b.record_success()
    assert b.state == "closed" and LLM_BREAKER.labels("p", b.model)._value.get() == 0


def test_a_failed_trial_opens_the_breaker_again_and_a_stale_trial_expires() -> None:
    clock = Clock()
    b = CircuitBreaker("p", f"m-{uuid.uuid4()}", failures=1, open_s=30, clock=clock)
    b.record_failure()
    clock.now += 30
    assert b.allow()
    b.record_failure()  # the trial failed
    assert b.state == "open"
    clock.now += 30
    assert b.allow()  # claimed by a call that never sent a request...
    clock.now += 30
    assert b.allow()  # ...expires after another open period


# -- failover inside a call --------------------------------------------------------------------


class FlakyLLM(Stage):
    """A stand-in LLM whose failures carry an exception, like the SDKs' (5xx, timeouts)."""

    def __init__(self, name: str, *, exc: Exception | None = None, **kwargs: Any) -> None:
        super().__init__(name, llm=True, **kwargs)
        self.exc = exc or StatusError(503)
        self.frames = 0

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        if isinstance(frame, TranscriptionFrame | LLMRunFrame):  # work, not lifecycle frames
            self.frames += 1
        await super().process_frame(frame, direction)

    async def push_error(
        self, error_msg: str, exception: Exception | None = None, **kw: Any
    ) -> None:  # type: ignore[override]
        await super().push_error(error_msg, exception=self.exc, **kw)


def _call(
    primary: FrameProcessor, fallback: FrameProcessor, *, breakers: tuple[CircuitBreaker, ...] = ()
) -> tuple[str, bool, LLMFailover]:
    """One caller question through STT -> (primary | fallback) -> TTS; like test_failures._call."""

    stt, tts, sink = Stage("stt"), Stage("tts", tts=True), Sink()
    switcher = FailoverLLM(llms=[primary, fallback])  # type: ignore[list-item]
    switcher.failover = LLMFailover(
        CLINIC,
        switcher,
        primary,
        fallback,
        breakers=breakers or None,  # type: ignore[arg-type]
    )
    worker = PipelineWorker(Pipeline([stt, switcher, tts, sink]), idle_timeout_secs=None)
    handler = ProviderFailureHandler(
        worker, CLINIC, stt=stt, llm=switcher, tts=tts, output=sink, failover=switcher.failover
    )
    tts.handler = handler
    worker.add_observer(handler)
    worker.add_event_handler("on_pipeline_error", handler.on_pipeline_error)

    async def caller_hangs_up() -> None:
        while ANSWER.encode() not in sink.audio and not handler.escalated:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        if not handler.escalated:
            await worker.cancel()

    async def run() -> None:
        handler.start()
        await worker.queue_frame(TranscriptionFrame("What are your Saturday hours?", "caller", "t"))
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker)
        await asyncio.wait_for(asyncio.gather(runner.run(), caller_hangs_up()), timeout=10)
        handler.stop()

    asyncio.run(run())
    return sink.audio.decode(errors="replace"), handler.escalated, switcher.failover


def _breakers(**primary: Any) -> tuple[CircuitBreaker, CircuitBreaker]:
    tag = uuid.uuid4().hex[:6]
    return (
        CircuitBreaker("groq", f"primary-{tag}", **primary),
        CircuitBreaker("groq", f"fallback-{tag}"),
    )


@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        (StatusError(503), "server_error"),
        (StatusError(529), "server_error"),
        (TimeoutError(), "timeout"),
        (StatusError(429), "rate_limited"),  # Groq's free tier, mid-call (D53)
    ],
)
def test_a_5xx_timeout_or_429_moves_the_reply_to_the_fallback(exc: Exception, reason: str) -> None:
    primary = FlakyLLM("primary", fails=1, exc=exc)
    fallback = FlakyLLM("fallback")
    switched = count(LLM_FAILOVERS, "clinic-demo", P, F, reason)
    breakers = _breakers()
    audio, escalated, failover = _call(primary, fallback, breakers=breakers)
    assert (audio, escalated) == (f"{FILLER}{ANSWER}", False)  # the filler, then the fallback
    assert failover.active is fallback
    assert fallback.frames >= 1
    assert count(LLM_FAILOVERS, "clinic-demo", P, F, reason) == switched + 1
    assert breakers[0]._recent  # the failure counts against the primary's breaker


def test_other_errors_retry_the_same_llm_without_switching() -> None:
    primary = FlakyLLM("primary", fails=1, exc=StatusError(400))
    fallback = FlakyLLM("fallback")
    audio, escalated, failover = _call(primary, fallback, breakers=_breakers())
    assert (audio, escalated) == (f"{FILLER}{ANSWER}", False)  # D16's one retry, on the primary
    assert failover.active is primary
    assert fallback.frames == 0


def test_when_both_fail_the_call_escalates() -> None:
    primary = FlakyLLM("primary", fails=5)
    fallback = FlakyLLM("fallback", fails=5)
    audio, escalated, _ = _call(primary, fallback, breakers=_breakers())
    assert escalated and audio.endswith(SORRY)


def test_an_open_primary_breaker_starts_the_call_on_the_fallback() -> None:
    breakers = _breakers(failures=1)
    breakers[0].record_failure()  # an earlier call's outage opened it
    primary, fallback = FlakyLLM("primary", delay=0), FlakyLLM("fallback", delay=0)
    audio, escalated, failover = _call(primary, fallback, breakers=breakers)
    assert (audio, escalated) == (ANSWER, False)  # no wait, no filler
    assert failover.active is fallback
    assert primary.frames == 0


def test_per_provider_metrics_count_replies_and_first_tokens() -> None:
    ok_before = count(LLM_REQUESTS, "clinic-demo", F, "ok")
    err_before = count(LLM_REQUESTS, "clinic-demo", P, "server_error")
    hist = LLM_FIRST_TOKEN.labels("clinic-demo", F)
    seen_before = sum(b.get() for b in hist._buckets)  # type: ignore[attr-defined]
    _call(FlakyLLM("primary", fails=1), FlakyLLM("fallback"), breakers=_breakers())
    assert count(LLM_REQUESTS, "clinic-demo", F, "ok") == ok_before + 1
    assert count(LLM_REQUESTS, "clinic-demo", P, "server_error") == err_before + 1
    assert sum(b.get() for b in hist._buckets) == seen_before + 1  # type: ignore[attr-defined]


# -- choosing per turn ------------------------------------------------------------------------


class Recorder:
    def __init__(self) -> None:
        self.frames: list[Frame] = []
        self.strategy = type("S", (), {"_active_service": None})()

    async def queue_frame(self, frame: Frame) -> None:
        self.frames.append(frame)


def test_each_turn_returns_to_the_primary_once_its_breaker_allows() -> None:
    clock = Clock()
    primary_b = CircuitBreaker("groq", f"p-{uuid.uuid4()}", failures=1, open_s=30, clock=clock)
    fallback_b = CircuitBreaker("groq", f"f-{uuid.uuid4()}", clock=clock)
    primary, fallback, switcher = Stage("p"), Stage("f"), Recorder()
    failover = LLMFailover(CLINIC, switcher, primary, fallback, breakers=(primary_b, fallback_b))  # type: ignore[arg-type]

    assert asyncio.run(failover.fail_over(primary, "server_error"))
    assert failover.active is fallback and primary_b.state == "open"
    asyncio.run(failover.choose_for_turn())  # still open: stay on the fallback
    assert failover.active is fallback
    clock.now += 30  # half-open: the next turn is the primary's trial
    asyncio.run(failover.choose_for_turn())
    assert failover.active is primary
    assert [f.service for f in switcher.frames if isinstance(f, ManuallySwitchServiceFrame)] == [
        fallback, primary
    ]  # fmt: skip


def test_no_switch_to_a_fallback_whose_own_breaker_is_open() -> None:
    primary_b, fallback_b = _breakers()
    fallback_b.failures = 1
    fallback_b.record_failure()
    primary, fallback = Stage("p"), Stage("f")
    failover = LLMFailover(CLINIC, Recorder(), primary, fallback, breakers=(primary_b, fallback_b))  # type: ignore[arg-type]
    assert not asyncio.run(failover.fail_over(primary, "timeout"))
    assert failover.active is primary


# -- through the conversation graph -----------------------------------------------------------


class DownLLM(ScriptedLLM):
    """A primary that answers every inference with a 503."""

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        if isinstance(frame, LLMContextFrame):
            await FrameProcessor.process_frame(self, frame, direction)
            await self.push_error("HTTP 503", exception=StatusError(503))
            return
        await super().process_frame(frame, direction)


def test_the_graph_carries_on_on_the_fallback_with_the_same_tools() -> None:
    down = DownLLM({})
    call = Call(HAPPY_BOOKING, wrap_llm=lambda fallback: with_fallback(CLINIC, down, fallback))
    call.run("I'd like to book a check-up.", "Yes, that's right.")
    # The fallback (the scripted LLM) ran the whole booking, with each node's tools registered.
    assert call.gateway.tools_called() == ["verify_caller", "search_open_slots", "book_appointment"]
    assert call.nodes()[-1] == "wrap_up"


# -- configuration ----------------------------------------------------------------------------


def _with_llms(d: Any, llm: dict[str, Any], fallback: dict[str, Any] | None) -> Any:
    p = d.providers
    fb = p.llm.model_copy(update=fallback) if fallback else None
    providers = p.model_copy(update={"llm": p.llm.model_copy(update=llm), "llm_fallback": fb})
    return d.model_copy(update={"providers": providers})


@pytest.mark.parametrize("name", ["clinic-demo", "it-helpdesk-demo"])
def test_both_customers_build_two_groq_models_behind_one_switcher(name: str) -> None:
    from pathlib import Path

    d = load_deployment(Path(__file__).parents[3] / f"deployments/{name}/deployment.yaml")
    _, llm, _ = build_services(d, {"DEEPGRAM_API_KEY": "dg", "GROQ_API_KEY": "gsk"})  # one key
    assert isinstance(llm, FailoverLLM)
    primary, fallback = llm.failover.services
    assert isinstance(primary, BudgetedGroqLLM) and isinstance(fallback, BudgetedGroqLLM)
    assert (primary._settings.model, fallback._settings.model) == (
        "openai/gpt-oss-120b", "openai/gpt-oss-20b"
    )  # fmt: skip
    for service in (primary, fallback):  # the attempt budget, and no SDK retries (D16, D42)
        assert service._client.max_retries == 0
        assert service._client.timeout == d.latency_budget.provider_timeout_ms / 1000
    assert (llm.failover.name(primary), llm.failover.name(fallback)) == (P, F)


def test_a_cross_provider_fallback_still_builds_and_is_named_by_provider() -> None:
    """Claude primary with Groq behind it, or Groq with OpenAI: supported by config (D42, D53)."""
    d = _with_llms(CLINIC, {"provider": "anthropic", "model": "claude-haiku-5-5", "effort": None},
                   {"provider": "groq", "model": "openai/gpt-oss-120b"})  # fmt: skip
    _, llm, _ = build_services(d, KEYS)
    assert isinstance(llm, FailoverLLM)
    primary, fallback = llm.failover.services
    assert type(primary).__name__ == "AnthropicLLMService"
    assert isinstance(fallback, BudgetedGroqLLM)
    assert (llm.failover.name(primary), llm.failover.name(fallback)) == ("anthropic", "groq")

    d = _with_llms(CLINIC, {}, {"provider": "openai", "model": "gpt-4.1-mini", "effort": None})
    _, llm, _ = build_services(d, KEYS)
    assert isinstance(llm.failover.services[1], BudgetedOpenAILLM)


def test_no_fallback_means_one_llm() -> None:
    d = _with_llms(CLINIC, {}, None)
    _, llm, _ = build_services(d, KEYS)
    assert isinstance(llm, BudgetedGroqLLM)


def test_a_fallback_identical_to_the_primary_is_refused(tmp_path: Any) -> None:
    from pathlib import Path

    src = Path(__file__).parents[3] / "deployments/clinic-demo"
    (tmp_path / "knowledge").symlink_to(src / "knowledge")
    text = (src / "deployment.yaml").read_text()
    fallback = "  llm_fallback:\n    provider: groq\n    model: openai/gpt-oss-20b"
    assert fallback in text
    (tmp_path / "deployment.yaml").write_text(
        text.replace(fallback, fallback.replace("gpt-oss-20b", "gpt-oss-120b"))
    )
    with pytest.raises(
        DeploymentConfigError, match=r"differ from providers\.llm in provider or model"
    ):
        load_deployment(tmp_path / "deployment.yaml")


def test_effort_none_is_refused_off_groq(tmp_path: Any) -> None:
    from pathlib import Path

    src = Path(__file__).parents[3] / "deployments/clinic-demo"
    (tmp_path / "knowledge").symlink_to(src / "knowledge")
    text = (src / "deployment.yaml").read_text()
    fallback = "  llm_fallback:\n    provider: groq\n    model: openai/gpt-oss-20b\n    effort: low"
    assert fallback in text
    claude = (
        "  llm_fallback:\n    provider: anthropic\n    model: claude-haiku-5-5\n    effort: none"
    )
    (tmp_path / "deployment.yaml").write_text(text.replace(fallback, claude))
    with pytest.raises(DeploymentConfigError, match=r"llm_fallback\.effort: 'none' is a Groq"):
        load_deployment(tmp_path / "deployment.yaml")
