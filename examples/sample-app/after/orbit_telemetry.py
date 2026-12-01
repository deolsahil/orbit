"""Send a trace of your Python app to ORBIT with one import and one keyword per function.

    from orbit_telemetry import observe

    @observe                          # any step: retrieval, a tool, a whole request
    def retrieve(question): ...

    @observe(model="llama3.1:8b")     # a real model call (shown as LLM inference)
    def generate(question, docs): ...

Copy this file next to your code. Nothing else to set up: it connects to ORBIT on
http://127.0.0.1:8000 (override with OTEL_EXPORTER_OTLP_TRACES_ENDPOINT), names the app after
your script (override with ORBIT_APP), and sends the last spans when the program exits.
Captures timing and metadata, never payloads.
"""
from __future__ import annotations

import atexit
import inspect
import os
import sys
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Iterator

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

_provider: TracerProvider | None = None
_closed = False
_TRACER = "orbit"


def initialize(app_id: str, environment: str = "local"):
    """Optional: set the app name or environment yourself. Safe to call once at startup."""
    global _provider
    if _provider is not None:
        return trace.get_tracer(_TRACER)
    endpoint = os.getenv(
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://127.0.0.1:8000/v1/traces"
    )
    _provider = TracerProvider(resource=Resource.create({
        "service.name": app_id,
        "orbit.agent.id": app_id,
        "deployment.environment.name": environment,
    }))
    _provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    trace.set_tracer_provider(_provider)
    return trace.get_tracer(_TRACER)


def shutdown():
    """Flush traces now. Optional: this already runs automatically when the program exits."""
    global _closed
    if _provider and not _closed:
        _closed = True
        _provider.force_flush(timeout_millis=7000)
        _provider.shutdown()


def _ensure_initialized():
    """First use sets everything up, unless the app already configured OpenTelemetry itself."""
    if _provider is not None:
        return
    if not isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):
        return  # the app has its own OTel setup: reuse it instead of replacing it
    name = Path(sys.argv[0]).stem if sys.argv and sys.argv[0] else ""
    initialize(os.getenv("ORBIT_APP") or (name if name and not name.startswith("-") else "python-app"))
    atexit.register(shutdown)


def _record_error(span: trace.Span, exc: BaseException) -> None:
    """Keep the failure reason visible in ORBIT: exception class plus a short message.

    The message is trimmed to 200 characters. Set ORBIT_CAPTURE_ERROR_MESSAGES=0 to
    record only the exception class (some libraries put request text in messages).
    """
    span.set_attribute("error.type", type(exc).__name__)
    if os.getenv("ORBIT_CAPTURE_ERROR_MESSAGES", "1") != "0":
        span.set_attribute("error.message", str(exc)[:200])


@contextmanager
def operation(name: str) -> Iterator[trace.Span]:
    """Block form, for steps that aren't a function:  with operation("step") as span: ..."""
    _ensure_initialized()
    with trace.get_tracer(_TRACER).start_as_current_span(name) as span:
        try:
            yield span
        except Exception as exc:
            _record_error(span, exc)
            raise


def usage(input_tokens: int | None = None, output_tokens: int | None = None) -> None:
    """Optional: call inside an @observe(model=...) function to record token counts."""
    span = trace.get_current_span()
    if input_tokens is not None:
        span.set_attribute("gen_ai.usage.input_tokens", int(input_tokens))
    if output_tokens is not None:
        span.set_attribute("gen_ai.usage.output_tokens", int(output_tokens))


def observe(fn=None, *, name: str | None = None, model: str | None = None,
            provider: str | None = None, mock: bool = False):
    """Decorator that records a function call as a step. Works on sync and async functions.

        @observe                        step named after the function
        @observe("rag.retrieve")        step with your own name
        @observe(model="llama3.1:8b")   a real model call (add provider="ollama" if you like)
        @observe(mock=True)             a stub: ORBIT labels it "mock", never an LLM

    Calls inside an observed function nest under it automatically. Don't use this on a
    generator function: observe the code that consumes the generator instead.
    """
    if isinstance(fn, str):
        name, fn = fn, None

    def decorator(f):
        if inspect.isgeneratorfunction(f) or inspect.isasyncgenfunction(f):
            raise TypeError("Instrument streamed generators inside their iteration body")
        span_name = name or ("model.chat" if model else f.__name__)

        def label(span):
            if model:
                span.set_attribute("gen_ai.operation.name", "chat")
                span.set_attribute("gen_ai.request.model", model)
                if provider:
                    span.set_attribute("gen_ai.provider.name", provider)
            if mock:
                span.set_attribute("demo.model", "deterministic-stub-not-an-llm")

        if inspect.iscoroutinefunction(f):
            @wraps(f)
            async def async_wrapper(*args, **kwargs):
                with operation(span_name) as span:
                    label(span)
                    return await f(*args, **kwargs)
            return async_wrapper

        @wraps(f)
        def wrapper(*args, **kwargs):
            with operation(span_name) as span:
                label(span)
                return f(*args, **kwargs)
        return wrapper

    return decorator(fn) if callable(fn) else decorator
