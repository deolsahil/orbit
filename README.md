# ORBIT

**Every answer has a story.**

ORBIT is a local trace studio for AI applications. It records what your app actually did (each search, rerank, tool call and model call) and plays it back as a simple, ordered story with real timings.

> **Early preview.** ORBIT is a local development tool. It is not a production service, and there is no published SDK yet (see [Status](#status)).

## Why

An AI app gives you a confident answer. Did it search your documents? Did it call a real model or a stub? Which step made it slow? Usually you can't see any of that.

ORBIT answers those questions from recorded telemetry, and nothing else:

- **Only recorded steps appear.** If a step wasn't instrumented, it isn't shown, and nothing is inferred.
- **Mock is labeled mock.** A deterministic stub shows as *Mock generation (not an LLM)*. A generation step without GenAI attributes shows as *model unverified*. Only instrumented model calls (e.g. `model.chat`) show as LLM stages.
- **Real model calls show their facts:** provider, model, token counts and duration.
- **Local only.** Traces are stored in a SQLite file on your machine. Prompt and response text is not captured.

ORBIT speaks standard OpenTelemetry (OTLP/HTTP protobuf), so any instrumented app can send traces to it.

## Quickstart

Requires Python 3.10+.

```bash
cd orbit/platform
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m uvicorn server:app --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000>. New here? Follow the step-by-step [ONBOARDING.md](ONBOARDING.md).

## Send traces from your app

There is no ORBIT package yet. Copy `examples/orbit_telemetry.py` into your project and put `@observe` on the functions you want to see:

```bash
pip install opentelemetry-api opentelemetry-sdk opentelemetry-exporter-otlp-proto-http
```

```python
from orbit_telemetry import observe

@observe                         # any step: retrieval, a tool, a whole request
def retrieve(question): ...

@observe(model="llama3.1:8b")    # a real model call, shown as LLM inference
def generate(question, docs): ...
```

That's all. Start ORBIT first, then run your app. There's no setup code: the helper connects to ORBIT on port 8000, names the app after your script, and sends the last spans when the program exits. Calls inside an observed function nest under it automatically. See [`examples/sample-app/`](examples/sample-app/README.md) for a full before/after.

Only decorated functions appear, so decorate retrieval, tools and routing too.

Runnable examples:

- `examples/sample-app/`: an existing app shown before and after adding ORBIT, with the exact diff.
- `examples/model_call.py`: one real model call (Ollama, OpenAI, Anthropic, NVIDIA or any compatible endpoint).
- `examples/rag-agent/`: a RAG agent with real OpenTelemetry spans and a mock generator (no API key needed).

## API

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/v1/traces` | OTLP/HTTP protobuf ingest (identity or gzip, max 2 MB) |
| `GET` | `/api/health` | Status and retention setting |
| `GET` | `/api/agents` | Agents seen so far |
| `GET` | `/api/runs` | Recent runs (`?agent_id=` to filter) |
| `GET` | `/api/runs/{trace_id}` | Spans and parent/child edges for one run |
| `DELETE` | `/api/runs/{trace_id}` | Permanently delete one trace |

```bash
curl -sS http://127.0.0.1:8000/api/runs | python3 -m json.tool
curl -X DELETE http://127.0.0.1:8000/api/runs/<32-character-trace-id>
```

Deleting removes rows but does not shrink the SQLite file.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `ORBIT_DB_PATH` | `platform/orbit.db` | SQLite file location |
| `ORBIT_RETENTION_DAYS` | `0` (off) | Delete traces older than N days; runs when new traces arrive, not on a timer |
| `ORBIT_PRICING_FILE` | unset | JSON file of per-model prices (see `platform/pricing.json`). Without it, cost is shown as unknown. Local Ollama models are listed at 0 because they have no per-token charge |
| `ORBIT_DROP_PAYLOADS` | `0` | `1` strips prompt/response attributes (`input.value`, `gen_ai.input.messages`, ...) when traces arrive |
| `ORBIT_CAPTURE_STACKTRACES` | `0` | `1` keeps exception stack traces; off by default |

Back up the database before enabling retention.

## Security and privacy

- **No authentication.** Anyone who can reach the port can read, write and delete traces. Always bind to `127.0.0.1`. Never expose ORBIT to a network or the internet.
- **Data is stored in plaintext** in SQLite. ORBIT does not capture prompt or response bodies, but any custom span attributes you add are stored as you set them. Don't put secrets in attributes.
- Don't send sensitive production traces to it.

## Tests

```bash
source platform/.venv/bin/activate
pip install pytest httpx playwright
python -m playwright install chromium
python -m pytest -q tests
```

Tests don't call any model provider.

## Status

- **Early preview.** Verified with demo apps only: one real Ollama model call and a mock RAG agent.
- **No published SDK.** A Python SDK is planned, and the dashboard's "Future ORBIT SDK" tab is a preview of that. Today you use the copy-in helper above.
- Single user, single machine. Not built for high-throughput ingest.

## License

[MIT](LICENSE) © 2026 Sahil Deol
