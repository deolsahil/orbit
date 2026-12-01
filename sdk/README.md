# orbit-sdk

Trace your Python AI app into ORBIT with one import and one decorator. *(Early preview.)*

ORBIT is a local trace studio that shows what your AI app actually did: each search, tool call and model call, in order, with real timings. This package is the client. It sends traces to an ORBIT server running on your machine.

```bash
pip install orbit-sdk
```

```python
from orbit_sdk import observe

@observe                          # any step: retrieval, a tool, a whole request
def retrieve(question): ...

@observe(model="llama3.1:8b")     # a real model call, shown as LLM inference
def generate(question, docs): ...
```

That's all. Start ORBIT, then run your app. There's no setup code: the SDK connects to `http://127.0.0.1:8000`, names the app after your script, and sends the last spans when the program exits.

| Write | You get |
| --- | --- |
| `@observe` | A step named after the function |
| `@observe("rag.retrieve")` | A step with your own name |
| `@observe(model="llama3.1:8b")` | A real model call (add `provider="ollama"` if you like) |
| `@observe(mock=True)` | A stub, labeled "mock", never shown as an LLM |
| `usage(input_tokens, output_tokens)` | Token counts, called inside a `model=` function |
| `with operation("name") as span:` | The same, for a block that isn't a function |

Works on `def` and `async def`. Calls inside an observed function nest automatically. If a function raises, the run is flagged and shows the exception type and a short message (`ORBIT_CAPTURE_ERROR_MESSAGES=0` keeps only the type).

**Settings (all optional):** `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` (default `http://127.0.0.1:8000/v1/traces`), `ORBIT_APP` (app name, default the script name).

**Privacy:** only names, timings and the attributes above are recorded. Arguments, prompts and responses never are. ORBIT has no authentication: run it on `127.0.0.1` only.

MIT licensed.
