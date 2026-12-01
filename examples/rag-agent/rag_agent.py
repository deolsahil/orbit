"""Runnable, provider-free RAG skeleton with real OpenTelemetry spans.

Swap retrieve_documents() with your Chroma/Pinecone retriever and
synthesize() with your actual model call. No new agent is created.
"""
import uuid
from telemetry import configure_telemetry

tracer, provider = configure_telemetry()

DOCS = [
    "Catalog access is controlled by the BigLake catalog identity.",
    "The underlying Cloud Storage bucket needs the appropriate IAM roles.",
    "Retrieval provides evidence; unsupported claims require qualification.",
]


def retrieve_documents(question):
    terms = {w.strip('.,?!').lower() for w in question.split() if len(w) > 3}
    results = [d for d in DOCS if any(t in d.lower() for t in terms)]
    return results or DOCS[:1]  # deterministic placeholder; replace with vector DB


def synthesize(question, documents):
    # Stand-in for your LLM, deliberately has no model API dependency.
    return f"Evidence available for: {question}\n" + '\n'.join(f"- {d}" for d in documents)


def ask(question):
    """Existing public API: same input and output, with spans around stages."""
    run_id = uuid.uuid4().hex[:12]
    with tracer.start_as_current_span("rag.request") as root:
        root.set_attribute("orbit.agent.id", "rag-knowledge-assistant")
        root.set_attribute("orbit.run.id", run_id)
        root.set_attribute("rag.query.characters", len(question))
        # Don't record raw question, retrieved text or answer by default.
        with tracer.start_as_current_span("rag.retrieve") as span:
            docs = retrieve_documents(question)
            span.set_attribute("rag.retrieved_count", len(docs))
            span.set_attribute("rag.store", "demo-in-memory")
        with tracer.start_as_current_span("rag.rerank") as span:
            ranked = sorted(docs, key=len, reverse=True)
            span.set_attribute("rag.selected_count", len(ranked))
        with tracer.start_as_current_span("rag.generate") as span:
            answer = synthesize(question, ranked)
            span.set_attribute("gen_ai.operation.name", "generate_content")
            span.set_attribute("demo.model", "deterministic-stub-not-an-llm")
        with tracer.start_as_current_span("rag.validate") as span:
            accepted = bool(ranked) and bool(answer)
            span.set_attribute("rag.evidence_present", bool(ranked))
            span.set_attribute("rag.answer_accepted", accepted)
            if not accepted:
                answer = "Insufficient retrieved evidence."
        root.set_attribute("rag.answer.characters", len(answer))
        return answer


if __name__ == "__main__":
    print(ask("How does catalog access depend on storage permissions?"))
    provider.force_flush(timeout_millis=3000)
