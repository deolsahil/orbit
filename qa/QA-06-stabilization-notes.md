# ORBIT QA-06 Stabilization — Local Collector

This is a narrow defect patch, not a new SDK or a production service.

## Fixes

1. **Verified vs. mock generation:** `demo.model=deterministic-stub-not-an-llm` appears as a **mock generator**, never a real LLM call. Generic `rag.generate` without GenAI attributes appears as **model unverified**, while instrumented `model.chat` remains an LLM stage.
2. **Git ignore:** add `*.db-wal` and `*.db-shm` in `orbit/.gitignore`, plus `.env`, `.venv`, `__pycache__` and SQLite variants.
3. **Git safety:** instructions below; this archive contains no `.git` modifications or Git commands.
4. **Trace deletion:** `DELETE /api/runs/{trace_id}` removes a whole trace and cleans up agent listings when no traces remain. Returns 404 for an unknown trace.
5. **Retention:** Optional `ORBIT_RETENTION_DAYS=30` removes traces whose last span ended more than 30 days ago on subsequent ingestion. **Default is 0 (disabled)** to protect existing QA history. Nothing is purged simply by installing this patch. Backup your database before enabling retention.
6. **Gzip OTLP:** Support `Content-Encoding: gzip` as well as absent/`identity`. Both compressed and decompressed payloads are bounded to 2 MB; invalid gzip returns HTTP 400, unknown content encoding returns 415, oversize returns 413.
7. **Nonblocking endpoint:** offloads SQLite writes into a worker thread; SQLite still serializes writes and this is not a high-throughput production collector.
8. **Imports and onboarding:** removed duplicate JSON imports, and documented the required OTLP endpoint. No published `orbit-sdk` is implied.

## Safe installation on Mac

**Do not commit from `~/Documents/Github-Personal` while Dify deletions are staged.** These are independent problems; the patch cannot fix the parent's Git history.

1. Stop `uvicorn` to get a clean database backup.
2. In Terminal:

```bash
cd ~/Documents/Github-Personal/orbit
BACKUP="$HOME/Documents/orbit-backups/qa06-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$BACKUP"
cp platform/server.py platform/studio.html "$BACKUP/"
python3 - <<'PYBACKUP'
import sqlite3
from pathlib import Path
p=Path('platform/orbit.db')
if p.exists():
    with sqlite3.connect(p) as src, sqlite3.connect(Path.home()/'Documents/orbit-pre-qa06.db') as dst:
        src.backup(dst)
    print('Database backup: ~/Documents/orbit-pre-qa06.db')
PYBACKUP

tar -tzf "$HOME/Downloads/ORBIT_QA_06_Stabilization.tar.gz"
tar -xzf "$HOME/Downloads/ORBIT_QA_06_Stabilization.tar.gz"
```

3. Run local tests:

```bash
source platform/.venv/bin/activate
python -m pip install -r platform/requirements.txt
python -m pip install pytest httpx playwright
python -m playwright install chromium
python -m pytest -q tests/test_stabilization.py tests/test_stub_ui.py
```

4. Start platform:

```bash
cd platform
python -m uvicorn server:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000`. Do not expose the unauthenticated local collector to a network.

## Delete a trace

Use the real trace ID returned from `/api/runs`:

```bash
curl -sS http://127.0.0.1:8000/api/runs | python3 -m json.tool
curl -X DELETE http://127.0.0.1:8000/api/runs/PUT_REAL_32_CHARACTER_TRACE_ID_HERE
```

Deletion is permanent in the active database; it doesn't immediately shrink the SQLite file on disk. Use SQLite's backup APIs before deleting important traces.

## Opt-in retention

```bash
export ORBIT_RETENTION_DAYS=30
python -m uvicorn server:app --host 127.0.0.1 --port 8000
```

`ORBIT_RETENTION_DAYS=0` (default) disables automatic expiry. Expiry occurs when new traces arrive, not through a background scheduler. For a populated QA database, backup first.

## Instrumentation environment

For any Python application using the QA OTLP exporter:

```bash
export OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://127.0.0.1:8000/v1/traces
# Only for the patched RAG application:
export ORBIT_TRACING_ENABLED=1
```

Run the application and check `/api/runs` on the ORBIT service. The current ORBIT example helper already defaults to localhost:8000; other instrumentation setups may print spans to the console or not export anything without explicit configuration.

## Parent Git repository — stop before committing

Your reported `git rev-parse --show-toplevel` resolves to `~/Documents/Github-Personal`, which has staged deletions from Dify and unrelated additions. None of those should be included in an ORBIT commit.

**Inspect and preserve the index before changing it:**

```bash
cd ~/Documents/Github-Personal
git rev-parse --show-toplevel
git status --short
git diff --cached --name-status
git diff --cached --binary > "$HOME/Documents/github-personal-staged-before-orbit.patch"
```

If you want to **unstage** everything after reviewing this backup (working files will remain unchanged):

```bash
git restore --staged -- :/
```

This does **not** restore Dify files that may actually be missing from the working tree, and it does not create independent repos. Do not `git clean`, `git reset --hard`, or commit the parent repo. Review the parent status afterward and decide whether Dify should be restored from Git or the parent repository should be reorganized. ORBIT can later become an independent Git repository (`git init` inside `orbit`) after that decision; do not treat a nested `.gitignore` as a fix for unrelated staged deletions.

## Validation

Run `python -m pytest -q tests/test_stabilization.py tests/test_stub_ui.py tests/test_dynamic.py`. These tests do not call OpenAI, Anthropic, NVIDIA, or Ollama. Nine tests passed in the packaging environment (including browser tests with representative traces). Actual Mac installation remains to be tested.
