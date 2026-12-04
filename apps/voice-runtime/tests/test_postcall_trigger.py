"""The call-ended event (D37): sent once the transcript is saved, inside the call's span, and
never allowed to break the end of a call."""

import base64
import os
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from test_tracing import FakeGateway, scripted_call

from postcall_models import CallEnded
from postcall_models.codec import CodecConfigError, EncryptionCodec
from voice_runtime import session
from voice_runtime.postcall import NoCallEvents, TemporalCallEvents, call_events

KEY = base64.b64encode(os.urandom(32)).decode()


class Recorder:
    def __init__(self, fail: bool = False) -> None:
        self.events: list[tuple[CallEnded, int]] = []
        self.fail = fail

    async def call_ended(self, ev: CallEnded) -> None:
        self.events.append((ev, trace.get_current_span().get_span_context().trace_id))
        if self.fail:
            raise ConnectionError("temporal is down")


def _saved(monkeypatch: pytest.MonkeyPatch, ok: bool) -> None:
    async def save(*_a: Any) -> bool:
        return ok

    monkeypatch.setattr(session, "_save", save)


def test_a_saved_call_emits_one_event_inside_its_own_trace(
    spans: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    _saved(monkeypatch, True)
    rec = Recorder()
    call_id = scripted_call(FakeGateway(), monkeypatch, events=rec)
    [(ev, trace_id)] = rec.events
    [call] = [s for s in spans.get_finished_spans() if s.name == "call"]
    assert ev == CallEnded(call_id=call_id, customer_id="clinic-demo",
                           trace_id=format(call.context.trace_id, "032x"))  # fmt: skip
    assert trace_id == call.context.trace_id


def test_an_unsaved_call_emits_nothing(
    spans: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    _saved(monkeypatch, False)
    rec = Recorder()
    scripted_call(FakeGateway(), monkeypatch, events=rec)
    assert rec.events == []


def test_temporal_being_down_never_breaks_the_end_of_a_call(
    spans: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    _saved(monkeypatch, True)
    rec = Recorder(fail=True)
    scripted_call(FakeGateway(), monkeypatch, events=rec)  # returns normally
    assert len(rec.events) == 1


def test_temporal_is_used_only_when_configured() -> None:
    assert isinstance(call_events({}), NoCallEvents)
    env = {"TEMPORAL_ADDRESS": "localhost:7233", "TEMPORAL_PAYLOAD_KEY": KEY}
    events = call_events(env)
    assert isinstance(events, TemporalCallEvents) and events.address == "localhost:7233"
    assert call_events(env) is events  # one client
    # Its client encrypts every payload (D49).
    assert isinstance(events.data_converter.payload_codec, EncryptionCodec)  # type: ignore[union-attr]


def test_temporal_without_the_payload_key_is_refused() -> None:
    with pytest.raises(CodecConfigError, match="TEMPORAL_PAYLOAD_KEY is not set"):
        call_events({"TEMPORAL_ADDRESS": "localhost:7299"})
