"""Log lines to Loki (D27, D65) for the Python processes that take part in a call's trace: the
voice runtime, the post-call worker and the crew worker.

Here, with no dependencies, because the crew worker runs in its own environment (CrewAI pins)
and can't import voice_runtime. Each line is the process's JSON log line; the stream's only
label is `service`, so Grafana finds a trace's lines by the trace_id inside them (a label per
trace would make a stream per call).

Best effort: lines are queued and pushed in small batches from a background thread; a slow or
down Loki drops lines (stdout still has them) and never blocks the caller.
"""

import contextlib
import json
import logging
import queue
import sys
import threading
import time
import urllib.parse
import urllib.request
from typing import Any

PUSH_PATH = "/loki/api/v1/push"


class LokiPusher:
    """A queue of (ns timestamp, JSON line) pushed to Loki once a second by a daemon thread."""

    def __init__(self, url: str, service: str, max_queue: int = 10_000) -> None:
        # urlopen also reads file:// and ftp:// URLs: only an http(s) LOKI_URL is accepted.
        if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            raise ValueError(f"LOKI_URL must be an http(s) URL, not {url!r}")
        self.url = url.rstrip("/") + PUSH_PATH
        self.service = service
        self._queue: queue.Queue[tuple[str, str]] = queue.Queue(max_queue)
        threading.Thread(target=self._run, name="loki-push", daemon=True).start()

    def put(self, line: str) -> None:
        with contextlib.suppress(queue.Full):
            self._queue.put_nowait((str(time.time_ns()), line))

    def _run(self) -> None:
        while True:
            batch = [self._queue.get()]
            time.sleep(1)
            while not self._queue.empty() and len(batch) < 1000:
                batch.append(self._queue.get_nowait())
            self.push(batch)

    def body(self, batch: list[tuple[str, str]]) -> dict[str, Any]:
        return {"streams": [{"stream": {"service": self.service}, "values": batch}]}

    def push(self, batch: list[tuple[str, str]]) -> None:
        request = urllib.request.Request(
            self.url, json.dumps(self.body(batch)).encode(), {"Content-Type": "application/json"}
        )
        with contextlib.suppress(OSError):
            # The URL's scheme was checked in __init__ (http or https only).
            urllib.request.urlopen(request, timeout=3).close()  # nosemgrep


def trace_ids() -> dict[str, str]:
    """trace_id and span_id of the current OpenTelemetry span, or {} (none, or no OTel)."""
    try:
        from opentelemetry import trace
    except ImportError:
        return {}
    ctx = trace.get_current_span().get_span_context()
    if not ctx.is_valid:
        return {}
    return {"trace_id": format(ctx.trace_id, "032x"), "span_id": format(ctx.span_id, "016x")}


class JsonFormatter(logging.Formatter):
    """A stdlib log record as the platform's JSON line, with the current trace id."""

    def __init__(self, service: str) -> None:
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        line: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
            + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "service": self.service,
            **trace_ids(),
        }
        if record.exc_info and record.exc_info[1] is not None:
            line["exception"] = repr(record.exc_info[1])
        return json.dumps(line, default=str)


class LokiHandler(logging.Handler):
    """Stdlib logging to Loki (the crew worker; CrewAI and Temporal log through `logging`)."""

    def __init__(self, pusher: LokiPusher) -> None:
        super().__init__()
        self.pusher = pusher
        self.setFormatter(JsonFormatter(pusher.service))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.pusher.put(self.format(record))
        except Exception:
            self.handleError(record)


def configure_stdlib_logging(service: str, level: str, loki_url: str | None) -> None:
    """JSON lines on stdout and, with a LOKI_URL, to Loki: for processes using `logging`."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    out = logging.StreamHandler(sys.stdout)
    out.setFormatter(JsonFormatter(service))
    root.addHandler(out)
    if loki_url:
        root.addHandler(LokiHandler(LokiPusher(loki_url, service)))
    root.setLevel(level)
