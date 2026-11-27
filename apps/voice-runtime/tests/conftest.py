"""Every test run records spans in memory, so tests can check traces (D27)."""

from collections.abc import Iterator

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from voice_runtime.tracing import setup_tracing

EXPORTER = InMemorySpanExporter()
setup_tracing({}, EXPORTER)  # the global provider can only be set once per process


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    EXPORTER.clear()
    yield EXPORTER
    EXPORTER.clear()
