# ORBIT RAG integration example (real OpenTelemetry, mock RAG)

This sample is **runnable without an LLM API key, database or ORBIT backend**. It uses genuine OpenTelemetry spans, with a deterministic retrieval/generation stub.

## Run

```bash
python -m pip install -r requirements.txt
python rag_agent.py
```

The program prints an answer and a set of JSON spans (`rag.request`, `rag.retrieve`, `rag.rerank`, `rag.generate`, and `rag.validate`). They share a trace ID; child spans have parent span IDs. That is the telemetry from which a real execution graph is reconstructed.

## Integrate with your own RAG system

1. Add `telemetry.py` to your existing app **or place its setup directly in your existing entry-point module**. A separate file is optional, not required.
2. Import `configure_telemetry()` once at app startup. Use `with tracer.start_as_current_span(...)` around the application boundary and any custom stages you want exposed.
3. Replace `retrieve_documents()` and `synthesize()` stubs with your current retriever and model functions. You do **not** create a new RAG application or change its returned result.
4. When a real ORBIT deployment exists, register the logical agent ID in the dashboard, obtain a workspace-scoped collector endpoint/credential, configure OTLP exporter routing, and verify the first incoming trace.
5. For LangChain/LlamaIndex, enable a matching OpenInference instrumentor to automatically capture supported framework internals. Custom business decisions still need explicit spans.

## Optional OTLP export

To export to an already-operating OpenTelemetry collector instead of the console:

```bash
export OTEL_EXPORTER_OTLP_TRACES_ENDPOINT='http://localhost:4318/v1/traces'
python rag_agent.py
```

**Important:** The HTML UI is a simulation, not a server. The OTLP endpoint in the example above must point at a real collector. ORBIT's server-side ingestion, provisioning and credential issuance have not been implemented. The custom `orbit.agent.id` attribute is a proposed naming convention, not a published OpenTelemetry semantic convention.

**Security:** Raw prompts, retrieved chunks and responses are not exported in this example. Review policy, redaction, authentication, TLS and data residency before collecting content in real workloads.
