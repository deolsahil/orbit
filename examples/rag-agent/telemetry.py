"""OpenTelemetry setup, independent of any ORBIT-specific SDK.

Default: console spans, so the demo can be tested without a server.
Production-style: set OTEL_EXPORTER_OTLP_TRACES_ENDPOINT and credentials
through a securely managed exporter/collector configuration.
"""
import os
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
)
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter


def configure_telemetry():
    resource = Resource.create({
        "service.name": "rag-knowledge-assistant",
        "orbit.agent.id": "rag-knowledge-assistant",
        "deployment.environment.name": "local",
    })
    provider = TracerProvider(resource=resource)
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
    if endpoint:
        # Supply auth headers/TLS through your collector's approved configuration.
        provider.add_span_processor(BatchSpanProcessor(
            OTLPSpanExporter(endpoint=endpoint, timeout=5)
        ))
    else:
        provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
    trace.set_tracer_provider(provider)
    return trace.get_tracer("rag-knowledge-assistant"), provider
