"""A small RAG assistant for a fictional billing FAQ: retrieve, rerank, generate."""
import json
import os
import sys
import urllib.request

from orbit_telemetry import observe, usage

DOCS = [
    "Refunds are issued to the original payment method within 5 business days.",
    "Annual plans can be cancelled at any time; unused months are refunded pro rata.",
    "Invoices are emailed on the first day of each billing cycle.",
    "A failed payment is retried three times over seven days before the account is paused.",
    "Plan upgrades take effect immediately and are billed pro rata for the current cycle.",
    "Enterprise customers can pay by bank transfer with net-30 terms.",
]
MODEL = os.getenv("SAMPLE_MODEL", "llama3.1:8b")
OLLAMA = os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434")


@observe
def retrieve(question):
    words = {w.strip(".,?!").lower() for w in question.split() if len(w) > 3}
    scored = sorted(((sum(w in d.lower() for w in words), d) for d in DOCS), key=lambda x: -x[0])
    return [d for score, d in scored if score > 0][:3]


@observe
def rerank(docs):
    return sorted(docs, key=len)  # prefer the most specific (shortest) documents


@observe(mock=True)
def mock_generate(question, context):
    return "Based on our docs: " + " ".join(context) if context else "I could not find that in the docs."


@observe(model=MODEL, provider="ollama")
def chat_model(question, context):
    prompt = ("Answer using only this context. If it isn't there, say you don't know.\n\n"
              "Context:\n" + "\n".join(f"- {c}" for c in context) + f"\n\nQuestion: {question}")
    body = json.dumps({"model": MODEL, "stream": False,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request(f"{OLLAMA}/api/chat", body, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.load(resp)
    except OSError as exc:
        raise RuntimeError(f"Ollama is not reachable at {OLLAMA}. Start it, or run with SAMPLE_MOCK=1.") from exc
    usage(data.get("prompt_eval_count"), data.get("eval_count"))
    return data["message"]["content"].strip()


@observe
def ask(question):
    context = rerank(retrieve(question))
    if os.getenv("SAMPLE_MOCK") == "1":
        return mock_generate(question, context)
    return chat_model(question, context)


if __name__ == "__main__":
    print(ask(" ".join(sys.argv[1:]) or "How do refunds work?"))
