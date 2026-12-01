"""Provider-independent model-call demo that sends real spans to ORBIT.

CLI:
  python examples/model_call.py --provider ollama "Explain tracing briefly"
  python examples/model_call.py --provider openai "Explain tracing briefly"
  python examples/model_call.py --provider anthropic "Explain tracing briefly"
  python examples/model_call.py --provider nvidia "Explain tracing briefly"
  python examples/model_call.py --provider compatible "Explain tracing briefly"

Requires API keys and reachable endpoints where applicable. No payload bodies
or API keys are exported as span attributes by this demo.

Collector setup (start platform/server.py first):
    export OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://127.0.0.1:8000/v1/traces
Without a configured collector in other instrumentation setups, spans may
only reach the console or may be dropped; verify /api/runs in ORBIT.
"""
from __future__ import annotations

import argparse
import os
from uuid import uuid4

from orbit_telemetry import initialize, operation, shutdown


def choose_settings(provider: str) -> tuple[str, str, str, str]:
    # model, base_url, api_key, provider_name
    if provider == "ollama":
        return (os.getenv("OLLAMA_MODEL", "llama3.1:8b"),
                os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1"),
                "ollama", "ollama")
    if provider == "openai":
        return (os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
                "https://api.openai.com/v1", os.environ["OPENAI_API_KEY"], "openai")
    if provider == "nvidia":
        return (os.environ["NVIDIA_MODEL"],
                os.getenv("NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1"),
                os.environ["NVIDIA_API_KEY"], "nvidia")
    if provider == "compatible":
        return (os.environ["MODEL_NAME"], os.environ["MODEL_BASE_URL"],
                os.getenv("MODEL_API_KEY", "local"), "custom")
    if provider == "anthropic":
        return (os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-5"),
                "https://api.anthropic.com", os.environ["ANTHROPIC_API_KEY"], "anthropic")
    raise ValueError(f"Unknown provider: {provider}")


def chat(provider: str, model: str, base_url: str, api_key: str, question: str):
    if provider == "anthropic":
        from anthropic import Anthropic
        # Anthropic uses its own native messages interface.
        response = Anthropic(api_key=api_key).messages.create(
            model=model, max_tokens=320,
            messages=[{"role": "user", "content": question}],
        )
        text = "".join(getattr(b, "text", "") for b in response.content)
        counts = (getattr(response.usage, "input_tokens", None),
                  getattr(response.usage, "output_tokens", None))
        return text, counts

    # Works for OpenAI, NVIDIA's compatible endpoint, Ollama /v1, and custom
    # OpenAI-compatible servers. Compatibility depends on supported operations.
    from openai import OpenAI
    client = OpenAI(api_key=api_key, base_url=base_url)
    result = client.chat.completions.create(
        model=model, messages=[{"role": "user", "content": question}],
    )
    text = result.choices[0].message.content or ""
    usage = result.usage
    counts = (getattr(usage, "prompt_tokens", None),
              getattr(usage, "completion_tokens", None)) if usage else (None, None)
    return text, counts


def main():
    parser = argparse.ArgumentParser(description="Observe a model call in ORBIT")
    parser.add_argument("--provider", choices=["ollama", "openai", "anthropic", "nvidia", "compatible"], required=True)
    parser.add_argument("question", nargs="*", help="Question to ask")
    args = parser.parse_args()
    question = " ".join(args.question).strip() or "Explain distributed tracing in two sentences."
    model, base_url, key, system = choose_settings(args.provider)
    initialize(app_id=f"demo-{args.provider}-chat")
    try:
        with operation("agent.request") as root:
            root.set_attribute("orbit.run.id", uuid4().hex[:12])
            root.set_attribute("orbit.input.characters", len(question))
            with operation("model.chat") as model_span:
                model_span.set_attribute("gen_ai.provider.name", system)
                model_span.set_attribute("gen_ai.operation.name", "chat")
                model_span.set_attribute("gen_ai.request.model", model)
                answer, (tokens_in, tokens_out) = chat(
                    args.provider, model, base_url, key, question
                )
                if tokens_in is not None:
                    model_span.set_attribute("gen_ai.usage.input_tokens", int(tokens_in))
                if tokens_out is not None:
                    model_span.set_attribute("gen_ai.usage.output_tokens", int(tokens_out))
            with operation("agent.response") as response_span:
                response_span.set_attribute("orbit.output.characters", len(answer))
        print(f"\n[{args.provider} / {model}]\n{answer}\n")
        print("Trace exported to ORBIT. Prompt and answer bodies not exported.")
    finally:
        shutdown()


if __name__ == "__main__":
    main()
