"""Logs to Loki for every Python process in a call's trace (D27, D65)."""

import json
import logging
import time
from collections.abc import Iterator
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider

from postcall_models import loki
from postcall_models.loki import (
    JsonFormatter,
    LokiHandler,
    LokiPusher,
    configure_stdlib_logging,
    trace_ids,
)

TRACER = TracerProvider().get_tracer("test")  # a recording tracer, without touching the global


@pytest.fixture
def pushed(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[dict[str, Any]]]:
    """What reaches Loki's push API, without a network."""
    bodies: list[dict[str, Any]] = []

    class Answer:
        def close(self) -> None: ...

    def urlopen(request: Any, timeout: float) -> Answer:
        assert request.full_url == "http://loki.test:3100/loki/api/v1/push"
        bodies.append(json.loads(request.data))
        return Answer()

    monkeypatch.setattr(loki.urllib.request, "urlopen", urlopen)
    yield bodies


@pytest.mark.parametrize("bad", ["file:///etc/passwd", "ftp://loki", "loki:3100"])
def test_only_an_http_url_is_accepted(bad: str) -> None:
    with pytest.raises(ValueError, match="http"):
        LokiPusher(bad, "postcall-worker")
    LokiPusher("https://loki.example.com/", "postcall-worker")  # accepted


def test_lines_are_pushed_in_one_stream_labelled_by_service(pushed: list[dict[str, Any]]) -> None:
    pusher = LokiPusher("http://loki.test:3100/", "postcall-crew")
    pusher.put('{"msg": "one"}')
    pusher.put('{"msg": "two"}')
    deadline = time.monotonic() + 5
    while not pushed and time.monotonic() < deadline:
        time.sleep(0.05)
    [stream] = pushed[0]["streams"]
    assert stream["stream"] == {"service": "postcall-crew"}  # no per-call label (cardinality)
    assert [json.loads(line)["msg"] for _, line in stream["values"]] == ["one", "two"]
    assert all(ts.isdigit() and len(ts) >= 19 for ts, _ in stream["values"])  # nanoseconds


def test_a_down_loki_drops_lines_and_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(*_a: Any, **_k: Any) -> None:
        raise ConnectionRefusedError

    monkeypatch.setattr(loki.urllib.request, "urlopen", refused)
    LokiPusher("http://loki.test:3100", "x").push([("1", "{}")])  # no exception


def _record(msg: str = "crew output contradicts the tool log: summary.outcome") -> logging.LogRecord:
    return logging.LogRecord("postcall_crew.crew", logging.WARNING, __file__, 1, msg, None, None)


def test_a_line_inside_a_span_carries_its_trace_id() -> None:
    formatter = JsonFormatter("postcall-crew")
    outside = json.loads(formatter.format(_record()))
    assert "trace_id" not in outside and trace_ids() == {}
    with TRACER.start_as_current_span("run_crew") as span:
        inside = json.loads(formatter.format(_record()))
    ctx = span.get_span_context()
    assert inside["trace_id"] == format(ctx.trace_id, "032x")
    assert inside["span_id"] == format(ctx.span_id, "016x")
    assert inside | {"ts": "-"} == {
        "ts": "-", "level": "WARNING", "logger": "postcall_crew.crew", "service": "postcall-crew",
        "msg": "crew output contradicts the tool log: summary.outcome",
        "trace_id": inside["trace_id"], "span_id": inside["span_id"],
    }  # fmt: skip


def test_the_handler_queues_the_formatted_line() -> None:
    sent: list[str] = []
    pusher = LokiPusher("http://loki.test:3100", "postcall-crew")
    pusher.put = sent.append  # type: ignore[method-assign]
    with TRACER.start_as_current_span("run_crew"):
        LokiHandler(pusher).emit(_record())
    assert json.loads(sent[0])["trace_id"]


def test_stdlib_logging_goes_to_stdout_as_json_and_to_loki_when_set(
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = logging.getLogger()
    before = (list(root.handlers), root.level)
    try:
        configure_stdlib_logging("postcall-crew", "INFO", "http://loki.test:3100")
        kinds = [type(h).__name__ for h in root.handlers]
        assert kinds == ["StreamHandler", "LokiHandler"]
        logging.getLogger("x").debug("dropped: below INFO")
        logging.getLogger("x").info("kept")
        out = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert [line["msg"] for line in out] == ["kept"]
        configure_stdlib_logging("postcall-crew", "INFO", None)
        assert [type(h).__name__ for h in root.handlers] == ["StreamHandler"]
    finally:
        root.handlers[:] = before[0]
        root.setLevel(before[1])
