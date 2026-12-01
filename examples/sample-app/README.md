# Sample: add ORBIT to an existing project

`before/app.py` is a small RAG assistant (a billing-FAQ bot) with no tracing. `after/app.py` is the same app with ORBIT added. The whole difference is **7 lines**, listed in [`CHANGES.diff`](CHANGES.diff), and the answers are identical.

```python
from orbit_telemetry import observe, usage     # 1. the import

@observe                                        # 2. one keyword per step you want to see
def retrieve(question): ...

@observe(model=MODEL, provider="ollama")        # a real model call
def chat_model(question, context):
    ...
    usage(data.get("prompt_eval_count"), data.get("eval_count"))   # optional: token counts
```

There is no setup code: no `initialize()`, no `shutdown()`, no environment variable. The helper connects to ORBIT on `http://127.0.0.1:8000`, names the app after the script, and sends the last spans when the program exits.

The sample uses a local [Ollama](https://ollama.com) model (`SAMPLE_MODEL`, default `llama3.1:8b`). Set `SAMPLE_MOCK=1` to run without one.

## Try it

```bash
# terminal 1: start ORBIT
cd platform && source .venv/bin/activate
python -m uvicorn server:app --host 127.0.0.1 --port 8000

# terminal 2: run the sample with ORBIT added
pip install opentelemetry-api opentelemetry-sdk opentelemetry-exporter-otlp-proto-http
cd examples/sample-app/after
SAMPLE_MOCK=1 python3 app.py "How do refunds work?"      # drop SAMPLE_MOCK=1 if Ollama is running
```

Open <http://127.0.0.1:8000>, pick the run under **Recorded traces**, and you'll see:

`Request → Document retrieval → Rerank → Generation → …`

With Ollama running, the generation step is an **LLM inference** with provider, model and token counts. With `SAMPLE_MOCK=1` it is labeled **Mock generation (not an LLM)**. If Ollama isn't running, the run shows a red **ERRORS RECORDED** badge with the reason.

## Add it to your own project

1. Copy `examples/orbit_telemetry.py` next to your code, and `pip install` the three OpenTelemetry packages above. (There's no ORBIT package yet.)
2. `from orbit_telemetry import observe`
3. Put `@observe` above each function you want to see. Calls inside an observed function nest under it automatically, so decorate the top-level one (like `ask`) as well.
4. Put `@observe(model="your-model")` above the function that calls the model. Add `provider="..."` if you like, and call `usage(input_tokens, output_tokens)` inside it for token counts.
5. Run your app. Start ORBIT first.

## Keywords

| Write | You get |
| --- | --- |
| `@observe` | A step named after the function |
| `@observe("rag.retrieve")` | A step with your own name |
| `@observe(model="llama3.1:8b")` | A real model call, shown as LLM inference |
| `@observe(mock=True)` | A stub, labeled "mock" and never shown as an LLM |

Works on `def` and `async def`. Not for generator functions (observe the code that consumes the generator).

## Good to know

- **Name a real model call with `model=`.** ORBIT only shows an LLM stage when it knows it's a model call. Don't use `model=` on a stub.
- **Only decorated functions appear.** Decorate retrieval, tools and routing too, or they won't show up.
- **Failures are recorded.** If an observed function raises, the run gets an error badge and the stage shows the exception type and a short message. Set `ORBIT_CAPTURE_ERROR_MESSAGES=0` to keep only the type.
- **Prompts and arguments are never recorded.** Only names, timing, and the attributes above.
- **Different app name or port?** `ORBIT_APP=my-app` sets the name; `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://127.0.0.1:PORT/v1/traces` points at another port.
- **ORBIT being down never breaks your app.** Spans are dropped and the exporter logs a few "Connection refused" lines.
- **Already using OpenTelemetry?** `@observe` reuses your setup instead of replacing it.
