"""Shared test setup: capture spans in memory so tests never touch a real ORBIT server."""
import os
import sys
from pathlib import Path

os.environ.setdefault("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://127.0.0.1:9/v1/traces")  # nothing listens

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

_EXPORTER = InMemorySpanExporter()
_PROVIDER = TracerProvider()
_PROVIDER.add_span_processor(SimpleSpanProcessor(_EXPORTER))
trace.set_tracer_provider(_PROVIDER)


@pytest.fixture
def spans():
    _EXPORTER.clear()
    yield _EXPORTER
    _EXPORTER.clear()


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "platform"))
from classify import classify, usage_of  # noqa: E402


def served(payload):
    """Add what the server adds to /api/runs/{id}, so UI tests feed the page realistic payloads."""
    for s in payload["steps"]:
        s.setdefault("classification", classify(s["name"], s.get("attributes", {}), s.get("parent_span_id")))
        s.setdefault("usage", usage_of(s.get("attributes", {})))
    return payload
