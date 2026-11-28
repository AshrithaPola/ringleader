"""Caller context prefetch (D41): the calling number is looked up at call start, in parallel with
the greeting and never blocking it. The result stays out of the LLM's sight, and is released only
after verification names the same record. Verification is still required before any write.

Whole calls through the real pipeline and graph with the scripted fake LLM and a fake gateway.
"""

import asyncio
import json
import time
import uuid
from typing import Any

import httpx
import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pipecat.frames.frames import Frame, LLMContextFrame, TTSSpeakFrame
from pipecat.processors.frame_processor import FrameDirection
from test_flows import APPT, CLINIC, JORDAN, Action, Call, FakeGateway, ScriptedLLM

from voice_runtime import flows as flows_module
from voice_runtime.compliance import opening
from voice_runtime.observability import PREFETCH

NUMBER = "+12025550111"
REF = "0123456789abcdef"
OTHER_APPT = {**APPT, "appointment_id": str(uuid.uuid4())}
LOOKUP = {
    "matched": True,
    "subject_ref": REF,
    "context": {"find_patient_appointments": {"appointments": [OTHER_APPT]}},
}


class TimedGateway(FakeGateway):
    """A FakeGateway whose lookup_caller takes `delay` seconds; records when things happened."""

    def __init__(self, delay: float = 0.0, **queues: Any) -> None:
        super().__init__(**queues)
        self.delay = delay
        self.lookup_done_at: float | None = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:  # type: ignore[override]
        if request.url.path.endswith("/lookup_caller") and self.delay:
            await asyncio.sleep(self.delay)
        response = super().__call__(request)
        if request.url.path.endswith("/lookup_caller"):
            self.lookup_done_at = time.monotonic()
        return response


class SeeingLLM(ScriptedLLM):
    """Also keeps every context the LLM was given, per node, as JSON text."""

    def __init__(self, script: dict[str, list[Action]]) -> None:
        super().__init__(script)
        self.contexts: list[tuple[str, str]] = []

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        if isinstance(frame, LLMContextFrame):
            node = (self.fm.current_node if self.fm else None) or "?"
            self.contexts.append((node, json.dumps(frame.context.get_messages(), default=str)))
        await super().process_frame(frame, direction)

    def saw(self, text: str) -> list[str]:
        return [node for node, ctx in self.contexts if text in ctx]


def verified(ref: str = REF) -> list[tuple[int, dict[str, Any]]]:
    return [(200, {"verified": True, "attempts_remaining": 2, "subject_ref": ref})]


CANCEL_PREFETCHED: dict[str, list[Action]] = {
    "greet": [("call", "start_verification", {})],
    "verify": [("call", "verify_caller", JORDAN)],
    # No find_patient_appointments: the prefetched appointment can be chosen straight away.
    "request": [("call", "cancel", {"appointment_id": OTHER_APPT["appointment_id"]})],
    "confirm_cancel": [("call", "cancel_appointment", {})],
    "wrap_up": [("call", "end_call", {})],
}


def outcome(label: str) -> float:
    return PREFETCH.labels(CLINIC.customer.id, label)._value.get()


# -- never blocks the greeting ----------------------------------------------------------------


def test_the_greeting_does_not_wait_for_the_lookup() -> None:
    gateway = TimedGateway(delay=1.0, lookup_caller=[(200, LOOKUP)])
    call = Call({}, gateway, caller_number=NUMBER)
    spoken_at: list[float] = []
    tts_process = call.tts.process_frame

    async def timed(frame: Frame, direction: FrameDirection) -> None:
        if isinstance(frame, TTSSpeakFrame):
            spoken_at.append(time.monotonic())
        await tts_process(frame, direction)

    call.tts.process_frame = timed  # type: ignore[method-assign]
    call.run(settle=0.5)
    assert call.tts.said[0] == opening(CLINIC)
    assert gateway.lookup_done_at is not None
    assert spoken_at[0] < gateway.lookup_done_at - 0.8  # spoken while the lookup was still out
    assert gateway.tools_called()[0] == "lookup_caller"


def test_a_failed_or_slow_lookup_changes_nothing_for_the_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(flows_module, "PREFETCH_TIMEOUT_S", 0.1)
    before = outcome("timeout")
    call = Call(CANCEL_PREFETCHED, TimedGateway(delay=0.5), caller_number=NUMBER)
    call.run("Cancel my appointment.", "Yes.")
    assert call.tts.said[0] == opening(CLINIC)
    assert outcome("timeout") == before + 1
    # Nothing prefetched, so the appointment wasn't on offer and the choice was refused.
    assert "cancel_appointment" not in call.gateway.tools_called()

    down = FakeGateway(lookup_caller=[httpx.ConnectError("down")] * 2)
    call = Call({}, down, caller_number=NUMBER).run()
    assert call.tts.said[0] == opening(CLINIC)


# -- released only to the verified same person ------------------------------------------------


def test_context_is_released_after_verification_of_the_same_record() -> None:
    gateway = TimedGateway(lookup_caller=[(200, LOOKUP)], verify_caller=verified())
    llm = SeeingLLM(CANCEL_PREFETCHED)
    before = outcome("used")
    Call({}, gateway, caller_number=NUMBER, llm=llm).run("Cancel my appointment.", "Yes.")
    assert outcome("used") == before + 1
    # The prefetched appointment was offered without a find_patient_appointments round trip...
    assert gateway.tools_called() == [
        "lookup_caller", "verify_caller", "cancel_appointment"
    ]  # fmt: skip
    assert gateway.calls[-1][1]["appointment_id"] == OTHER_APPT["appointment_id"]
    # ...and the LLM saw it only from the node after verification on.
    seen = llm.saw(OTHER_APPT["appointment_id"])
    assert seen and not {"greet", "verify"} & set(seen)


def test_nothing_is_released_when_verification_names_someone_else() -> None:
    gateway = TimedGateway(lookup_caller=[(200, LOOKUP)], verify_caller=verified("f" * 16))
    llm = SeeingLLM(CANCEL_PREFETCHED)
    before = outcome("other_person")
    call = Call({}, gateway, caller_number=NUMBER, llm=llm).run("Cancel my appointment.", "Yes.")
    assert outcome("other_person") == before + 1
    # The id appears only as the LLM's own (refused) choice, never as released context.
    assert set(llm.saw(OTHER_APPT["appointment_id"])) == {"request"}
    assert llm.saw("Already looked up") == []
    assert "cancel_appointment" not in gateway.tools_called()
    assert call.fm is not None and call.fm.state["offers"]["appointments"] == {}


def test_the_lookup_never_verifies_and_writes_still_need_verification() -> None:
    script: dict[str, list[Action]] = {
        # Straight for the write, before verifying: the tool isn't even on offer at greet.
        "greet": [("call", "cancel_appointment", {}), ("call", "cancel", {"appointment_id": "x"})],
    }
    gateway = TimedGateway(lookup_caller=[(200, LOOKUP)])
    call = Call(script, gateway, caller_number=NUMBER).run("Cancel it.", "Just cancel it.")
    assert call.fm is not None and call.fm.state["verified"] is False
    assert call.llm.refused == ["cancel_appointment", "cancel"]
    assert gateway.tools_called() == ["lookup_caller"]


def test_the_llm_never_sees_the_number_or_the_subject_ref() -> None:
    gateway = TimedGateway(lookup_caller=[(200, LOOKUP)], verify_caller=verified())
    llm = SeeingLLM(CANCEL_PREFETCHED)
    Call({}, gateway, caller_number=NUMBER, llm=llm).run("Cancel my appointment.", "Yes.")
    assert llm.saw(NUMBER) == []
    assert llm.saw(REF) == []
    assert "lookup_caller" not in set().union(*(tools for _, tools in llm.seen))


def test_no_number_or_not_enabled_means_no_lookup() -> None:
    gateway = FakeGateway()
    Call({}, gateway).run()
    assert gateway.tools_called() == []
    d = CLINIC.model_copy(deep=True)
    d.tools.enabled = [t for t in d.tools.enabled if t != "lookup_caller"]
    gateway = FakeGateway()
    Call({}, gateway, d=d, caller_number=NUMBER).run()
    assert gateway.tools_called() == []


def test_the_lookup_is_traced_without_the_number(spans: InMemorySpanExporter) -> None:
    Call({}, TimedGateway(lookup_caller=[(200, LOOKUP)]), caller_number=NUMBER).run()
    [span] = [s for s in spans.get_finished_spans() if s.name == "prefetch"]
    assert (span.attributes or {})["prefetch.outcome"] == "matched"
    assert NUMBER not in repr([s.attributes for s in spans.get_finished_spans()])


# -- the real gateway ---------------------------------------------------------------------------


@pytest.mark.db
@pytest.mark.gateway
def test_lookup_and_verification_agree_through_the_real_gateway() -> None:
    import os

    import psycopg

    from voice_runtime.gateway import GatewayClient, GatewaySettings

    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        row = conn.execute(
            "select first_name || ' ' || last_name, date_of_birth::text, phone_e164 from patients p"
            " where customer_id = 'clinic-demo' and (select count(*) from patients q where"
            "  q.customer_id = p.customer_id and q.phone_e164 = p.phone_e164) = 1"
            " and (select count(*) from patients q where q.customer_id = p.customer_id and"
            "  q.last_name = p.last_name and q.first_name = p.first_name and"
            "  q.date_of_birth = p.date_of_birth) = 1 order by mrn limit 1"
        ).fetchone()
    assert row, "no seeded patient with a unique number; run make seed"
    name, dob, phone = row

    async def go() -> None:
        client = GatewayClient(GatewaySettings.from_env(os.environ), str(uuid.uuid4()))
        try:
            found = await client.call("lookup_caller", {"phone_e164": phone})
            assert found["matched"] is True
            assert "find_patient_appointments" in found["context"]
            verified = await client.call("verify_caller", {"full_name": name, "date_of_birth": dob})
            assert verified["subject_ref"] == found["subject_ref"]
        finally:
            await client.aclose()

    asyncio.run(go())
