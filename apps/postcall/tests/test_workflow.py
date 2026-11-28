"""The post-call workflow on Temporal's test server, with fake activities (D37).

Covers: steps in order, retries with backoff, a worker dying midway (the next worker resumes at
the failed step, earlier steps not re-run), a stored result skipping the crew, a non-retryable
failure, the outcome metric, one workflow per call however many events, and trace linking.
"""

import asyncio
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from temporalio import activity
from temporalio.client import Client, WorkflowFailureError
from temporalio.contrib.opentelemetry import TracingInterceptor
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.exceptions import ApplicationError
from temporalio.runtime import MetricBuffer, MetricBufferDurationFormat, Runtime, TelemetryConfig
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from postcall.activities import LoadedCall
from postcall.warehouse.tables import CallRow
from postcall.workflow import PostCallOutcome, PostCallWorkflow
from postcall_models import (
    CREW_ACTIVITY,
    CREW_TASK_QUEUE,
    WORKFLOW,
    CallEnded,
    CrewInput,
    CrewResult,
    Turn,
    workflow_id,
)
from voice_runtime.postcall import TemporalCallEvents

pytestmark = pytest.mark.asyncio(loop_scope="module")

T0 = datetime(2026, 3, 2, 15, 0, tzinfo=UTC)
METRICS = MetricBuffer(10_000, duration_format=MetricBufferDurationFormat.SECONDS)


def crew_result(call_id: str) -> CrewResult:
    return CrewResult.model_validate(
        {
            "call_id": call_id, "customer_id": "clinic-demo", "crew_version": "crew-1",
            "summary": {"intent": "book", "outcome": "booked", "resolved": True,
                        "escalation_reason": None, "sentiment": "positive", "summary": "Booked."},
            "qa": {"checks": [{"id": "a", "result": "pass", "evidence": "[1]"},
                              {"id": "b", "result": "fail", "evidence": "[2]"}]},
            "followup": {"channel": "sms", "subject": None, "body": "Booked."},
            "usage": {"model": "anthropic/claude-haiku-5-5", "input_tokens": 3600,
                      "output_tokens": 450, "requests": 3, "usd": 0.000585, "source": "provider"},
        }
    )  # fmt: skip


class Fakes:
    """Activities with the real names; `fail` makes a step raise on chosen attempts."""

    def __init__(self, existing: bool = False) -> None:
        self.calls: Counter[str] = Counter()
        self.attempts: Counter[str] = Counter()
        self.fail: dict[str, Callable[[int], BaseException | None]] = {}
        self.existing = existing

    def _enter(self, name: str) -> None:
        self.attempts[name] += 1
        rule = self.fail.get(name)
        error = rule(activity.info().attempt) if rule else None
        if error is not None:
            raise error
        self.calls[name] += 1

    def main(self) -> list[Callable[..., Any]]:
        @activity.defn(name="load_transcript")
        def load_transcript(ev: CallEnded) -> LoadedCall:
            self._enter("load_transcript")
            return LoadedCall(
                call=CallRow(call_id=ev.call_id, customer_id=ev.customer_id, channel="phone",
                             started_at=T0, ended_at=T0, trace_id=ev.trace_id),
                turns=2, tool_events=[],
                existing=crew_result(ev.call_id) if self.existing else None,
            )  # fmt: skip

        @activity.defn(name="redact")
        def redact(ev: CallEnded) -> CrewInput:
            self._enter("redact")
            return CrewInput.model_validate(
                {
                    "call_id": ev.call_id, "customer_id": ev.customer_id, "customer_name": "X",
                    "vertical": "v", "persona": "P", "llm_model": "anthropic/claude-haiku-5-5",
                    "max_output_tokens": 1024,
                    "checklist": [{"id": "a", "check": "x"}, {"id": "b", "check": "y"}],
                    "followup_channel": "sms", "followup_instructions": "short",
                    "turns": [Turn(seq=0, role="caller", text="Hi, I'm [NAME].").model_dump()],
                }
            )  # fmt: skip

        @activity.defn(name="write_results")
        def write_results(result: CrewResult) -> None:
            self._enter("write_results")

        @activity.defn(name="load_warehouse")
        def load_warehouse(ev: CallEnded) -> int:
            self._enter("load_warehouse")
            return 7

        return [load_transcript, redact, write_results, load_warehouse]

    def crew(self) -> list[Callable[..., Any]]:
        @activity.defn(name=CREW_ACTIVITY)
        def run_crew(inp: CrewInput) -> CrewResult:
            self._enter(CREW_ACTIVITY)
            return crew_result(inp.call_id)

        return [run_crew]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def env() -> AsyncIterator[WorkflowEnvironment]:
    runtime = Runtime(telemetry=TelemetryConfig(metrics=METRICS))
    e = await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter, runtime=runtime
    )
    yield e
    await e.shutdown()


def workers(client: Client, fakes: Fakes, pool: ThreadPoolExecutor, queue: str) -> list[Worker]:
    return [
        # No sticky cache: a stopped worker's cached workflow would otherwise hold the next
        # workflow task until the sticky timeout.
        Worker(client, task_queue=queue, workflows=[PostCallWorkflow], activities=fakes.main(),
               activity_executor=pool, max_cached_workflows=0),
        Worker(client, task_queue=CREW_TASK_QUEUE, activities=fakes.crew(), activity_executor=pool),
    ]  # fmt: skip


async def run(
    env: WorkflowEnvironment, fakes: Fakes, ev: CallEnded | None = None
) -> PostCallOutcome:
    ev = ev or CallEnded(call_id=str(uuid.uuid4()), customer_id="clinic-demo")
    queue = f"q-{uuid.uuid4()}"
    with ThreadPoolExecutor(8) as pool:
        main, crew = workers(env.client, fakes, pool, queue)
        async with main, crew:
            out: PostCallOutcome = await env.client.execute_workflow(
                WORKFLOW, ev, id=workflow_id(ev.call_id), task_queue=queue,
                result_type=PostCallOutcome,
            )  # fmt: skip
            return out


STEPS = ["load_transcript", "redact", CREW_ACTIVITY, "write_results", "load_warehouse"]


async def test_every_step_runs_once_in_order(env: WorkflowEnvironment) -> None:
    fakes = Fakes()
    out = await run(env, fakes)
    assert list(fakes.calls) == STEPS and set(fakes.calls.values()) == {1}
    assert out.qa_score == 0.5 and out.cost_usd == 0.000585 and out.warehouse_rows == 7
    assert not out.crew_skipped


async def test_a_failing_step_is_retried_and_earlier_steps_are_not(
    env: WorkflowEnvironment,
) -> None:
    fakes = Fakes()
    fakes.fail[CREW_ACTIVITY] = lambda attempt: RuntimeError("model 529") if attempt < 3 else None
    fakes.fail["load_warehouse"] = lambda attempt: OSError("locked") if attempt == 1 else None
    await run(env, fakes)
    assert fakes.attempts[CREW_ACTIVITY] == 3 and fakes.attempts["load_warehouse"] == 2
    assert fakes.calls == Counter(dict.fromkeys(STEPS, 1))


async def test_the_crew_gets_three_attempts_then_the_workflow_fails(
    env: WorkflowEnvironment,
) -> None:
    fakes = Fakes()
    fakes.fail[CREW_ACTIVITY] = lambda attempt: ValueError("QA checks don't match")
    with pytest.raises(WorkflowFailureError):
        await run(env, fakes)
    assert fakes.attempts[CREW_ACTIVITY] == 3
    assert fakes.calls["write_results"] == 0 and fakes.calls["load_warehouse"] == 0


async def test_an_unknown_call_fails_at_once(env: WorkflowEnvironment) -> None:
    fakes = Fakes()
    fakes.fail["load_transcript"] = lambda a: ApplicationError("no call", type="CallNotFound")
    with pytest.raises(WorkflowFailureError):
        await run(env, fakes)
    assert fakes.attempts["load_transcript"] == 1 and fakes.calls["redact"] == 0


async def test_a_stored_result_is_not_paid_for_twice(env: WorkflowEnvironment) -> None:
    fakes = Fakes(existing=True)
    out = await run(env, fakes)
    assert out.crew_skipped and fakes.calls[CREW_ACTIVITY] == 0
    assert fakes.calls["write_results"] == 1 and fakes.calls["load_warehouse"] == 1


async def test_a_new_worker_resumes_at_the_step_that_failed(env: WorkflowEnvironment) -> None:
    """Worker A runs load, redact and the crew, then fails writing results and dies. Worker B,
    a fresh process as far as Temporal knows, finishes it: the first three steps never re-run."""
    fakes = Fakes()
    fakes.fail["write_results"] = lambda attempt: OSError("db down") if attempt == 1 else None
    ev = CallEnded(call_id=str(uuid.uuid4()), customer_id="clinic-demo")
    queue = f"q-{uuid.uuid4()}"
    with ThreadPoolExecutor(8) as pool:
        main, crew = workers(env.client, fakes, pool, queue)
        async with main, crew:
            handle = await env.client.start_workflow(
                WORKFLOW, ev, id=workflow_id(ev.call_id), task_queue=queue,
                result_type=PostCallOutcome,
            )  # fmt: skip
            for _ in range(200):  # until worker A has seen the failure
                if fakes.attempts["write_results"]:
                    break
                await asyncio.sleep(0.02)
        assert fakes.attempts["write_results"] == 1 and fakes.calls["write_results"] == 0
        main_b, crew_b = workers(env.client, fakes, pool, queue)  # same fakes, new workers
        async with main_b, crew_b:
            out = await handle.result()
    assert out.warehouse_rows == 7
    assert fakes.calls == Counter(dict.fromkeys(STEPS, 1))
    assert fakes.attempts["write_results"] == 2


def _counts() -> Counter[tuple[str, str]]:
    seen: Counter[tuple[str, str]] = Counter()
    for u in METRICS.retrieve_updates():
        if u.metric.name == "postcall_workflows":
            seen[str(u.attributes["customer"]), str(u.attributes["result"])] += int(u.value)
    return seen


async def test_outcomes_are_counted_per_customer_and_result(env: WorkflowEnvironment) -> None:
    _counts()  # drain
    await run(env, Fakes(), CallEnded(call_id=str(uuid.uuid4()), customer_id="it-helpdesk-demo"))
    failing = Fakes()
    failing.fail["redact"] = lambda a: ApplicationError("?", type="UnknownCustomer")
    with pytest.raises(WorkflowFailureError):
        await run(env, failing)
    seen = _counts()
    assert seen["it-helpdesk-demo", "ok"] == 1 and seen["clinic-demo", "failed"] == 1


async def test_repeated_call_ended_events_start_one_workflow(env: WorkflowEnvironment) -> None:
    fakes = Fakes()
    ev = CallEnded(call_id=str(uuid.uuid4()), customer_id="clinic-demo")
    queue = f"q-{uuid.uuid4()}"
    events = TemporalCallEvents(client=env.client, task_queue=queue)
    with ThreadPoolExecutor(8) as pool:
        main, crew = workers(env.client, fakes, pool, queue)
        async with main, crew:
            await events.call_ended(ev)
            await events.call_ended(ev)  # still running: joins it
            await env.client.get_workflow_handle(workflow_id(ev.call_id)).result()
            await events.call_ended(ev)  # finished: already done, nothing new
    assert fakes.calls == Counter(dict.fromkeys(STEPS, 1))


async def test_post_call_spans_join_the_calls_trace(env: WorkflowEnvironment) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test")
    interceptor = TracingInterceptor(tracer)
    client = Client(**{**env.client.config(), "interceptors": [interceptor]})
    fakes = Fakes()
    ev = CallEnded(call_id=str(uuid.uuid4()), customer_id="clinic-demo")
    queue = f"q-{uuid.uuid4()}"
    with ThreadPoolExecutor(8) as pool:
        main, crew = workers(client, fakes, pool, queue)
        async with main, crew:
            with tracer.start_as_current_span("call") as call_span:  # as in session.run_call
                await TemporalCallEvents(client=client, task_queue=queue).call_ended(ev)
            await client.get_workflow_handle(workflow_id(ev.call_id)).result()
    call_trace = call_span.get_span_context().trace_id
    spans = exporter.get_finished_spans()
    names = {s.name for s in spans if s.context and s.context.trace_id == call_trace}
    assert f"StartWorkflow:{WORKFLOW}" in names and f"RunWorkflow:{WORKFLOW}" in names
    assert {f"RunActivity:{s}" for s in STEPS} <= names


async def test_the_grafana_dashboard_queries_metrics_the_worker_exports() -> None:
    """Scrape a real worker's Prometheus endpoint after one ok and one failing workflow."""
    import json
    import re
    import socket
    import urllib.request
    from pathlib import Path

    from temporalio.runtime import PrometheusConfig

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    rt = Runtime(
        telemetry=TelemetryConfig(metrics=PrometheusConfig(bind_address=f"127.0.0.1:{port}"))
    )
    e = await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter, runtime=rt
    )
    try:
        await run(e, Fakes())
        flaky = Fakes()
        flaky.fail["redact"] = lambda a: OSError("x") if a == 1 else None
        await run(e, flaky)
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics").read().decode()
    finally:
        await e.shutdown()
    exported = {
        line.split("{")[0].split(" ")[0]
        for line in body.splitlines()
        if line and not line.startswith("#")
    }
    path = (
        Path(__file__).resolve().parents[3] / "infra/grafana/provisioning/dashboards/postcall.json"
    )
    exprs = [
        t["expr"]
        for p in json.loads(path.read_text())["panels"]
        for t in p["targets"]
        if "expr" in t
    ]
    used = {m for e_ in exprs for m in re.findall(r"\b(postcall_[a-z_]+|temporal_[a-z_]+)", e_)}
    assert used >= {"postcall_workflows", "temporal_activity_execution_failed"}
    assert used <= exported, sorted(used - exported)
