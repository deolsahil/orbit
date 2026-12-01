# Getting started with ORBIT

About 10 minutes, no API keys needed. By the end you'll have ORBIT running, a trace on screen, and a clear path to adding it to your own project.

ORBIT is an early-preview, local-only tool. See the [README](README.md) for what it is and its limits.

## 1. What you need

- Python 3.10 or newer
- (Optional) [Ollama](https://ollama.com) with a model such as `llama3.1:8b`, if you want to see a real model call. Everything else works without it.

## 2. Start ORBIT

```bash
cd orbit/platform
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m uvicorn server:app --host 127.0.0.1 --port 8000
```

Leave this terminal running. In another terminal, check it:

```bash
curl -s http://127.0.0.1:8000/api/health
# {"status":"ok","mode":"local-only","storage":"sqlite","retention_days":0}
```

Open <http://127.0.0.1:8000>. It shows "Ready for your first execution" and "Recorded traces (0)". That's expected.

## 3. See your first trace (no code to write)

The sample app in `examples/sample-app/` is a small billing-FAQ assistant that already has ORBIT added. In a second terminal:

```bash
pip install opentelemetry-api opentelemetry-sdk opentelemetry-exporter-otlp-proto-http
cd examples/sample-app/after
SAMPLE_MOCK=1 python3 app.py "How do refunds work?"
```

Back in the dashboard, click the refresh button next to **Recorded traces** and choose the run (the app is named after the script, so it's called `app`). You'll see the stages: Request, Document retrieval, Rerank, Generation, each with a real duration.

With `SAMPLE_MOCK=1` the generation stage says **Mock generation (not an LLM)**. That's ORBIT being honest. Start [Ollama](https://ollama.com), drop `SAMPLE_MOCK=1`, and run it again: the stage becomes **LLM inference** with the provider, model and token counts.

## 4. Read the dashboard

| You see | It means |
| --- | --- |
| **Journey** | Recorded stages in order, with real durations. Click a stage for its recorded attributes. |
| **Map** | How operations nest (parent and child spans). Nesting shows containment, not proof of cause. |
| **Cinema** | Replay of the recorded timing. |
| **LLM inference** | An instrumented model call (`model.chat`). Shows provider, model, tokens. |
| **Mock generation (not an LLM)** | A stub that declared itself a stub. |
| **Generation step (model unverified)** | A generation step with no model attributes. ORBIT won't claim it's an LLM. |
| **ERRORS RECORDED** (red badge) | At least one step failed. Open the failed stage to see the exception type and message. |
| **Prompt content was not recorded** | By design. ORBIT never captures prompt or response text. |

**History** lists past runs. **Export JSON** saves the selected run.

## 5. Add ORBIT to your own project

Follow [`examples/sample-app/`](examples/sample-app/README.md). The whole change is 7 lines. In short:

1. Copy `examples/orbit_telemetry.py` into your project and `pip install` the three OpenTelemetry packages.
2. `from orbit_telemetry import observe`
3. Put `@observe` above each function you want to see.
4. Put `@observe(model="your-model")` above the function that calls the model.
5. Start ORBIT, then run your app.

No setup code, no `shutdown()`, and no environment variable (unless ORBIT isn't on port 8000).

## 6. Try a real model call

```bash
cd examples
python3 model_call.py --provider ollama "Explain distributed tracing in two sentences."
OLLAMA_MODEL=mistral:latest python3 model_call.py --provider ollama "Write a function that merges two sorted lists."
```

Other providers (`openai`, `anthropic`, `nvidia`, `compatible`) need their own API keys in the environment. If a call fails (wrong key, unknown model), the run appears with a red badge and the reason in the stage details.

## 7. Manage your data

```bash
curl -sS http://127.0.0.1:8000/api/runs | python3 -m json.tool          # list runs
curl -X DELETE http://127.0.0.1:8000/api/runs/<32-character-trace-id>    # delete one
```

- Traces live in `platform/orbit.db` (change with `ORBIT_DB_PATH`).
- To start fresh: stop the server and delete `platform/orbit.db*`.
- To auto-expire old traces: start the server with `ORBIT_RETENTION_DAYS=30`. Back up first.

## 8. Troubleshooting

| Problem | Likely cause and fix |
| --- | --- |
| Dashboard shows "No local collector connected" | The server isn't running, or you opened a different port. Start it and reload. |
| My app runs but nothing appears | ORBIT isn't running on port 8000 (set `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://127.0.0.1:PORT/v1/traces` if it's elsewhere), or no function has `@observe`. Refresh the dashboard after the app finishes. |
| App prints "Transient error ... Connection refused" | ORBIT isn't running. Your app still works; start ORBIT to record traces. |
| Only one stage appears | Only decorated functions are recorded. Add `@observe` to retrieval, tools and routing too. |
| Error 413 / 415 / 400 from `/v1/traces` | Body over 2 MB / not `application/x-protobuf` / not a valid OTLP payload. Use a standard OTLP/HTTP exporter. |
| `Address already in use` on startup | Something else owns port 8000. Use `--port 8001` and update the endpoint variable. |
| 401 or "unauthorized" from a model provider | Not an ORBIT problem: the provider key is missing, a placeholder, or the account isn't signed in. The failed run in ORBIT shows the reason. |

## 9. Stay safe

ORBIT has no authentication. Keep it bound to `127.0.0.1`, don't expose it to a network, and don't put secrets or prompt text in span attributes. Details are in the [README](README.md#security-and-privacy).
