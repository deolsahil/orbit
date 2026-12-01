"""ORBIT Local MVP — receives OTLP/HTTP protobuf traces, stores in SQLite, serves Studio.

This is a local development service, deliberately without authentication.
Bind to 127.0.0.1 only. Never expose publicly or ingest sensitive production traces.
"""
import gzip
import io
import json
import os
import sqlite3
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest, ExportTraceServiceResponse,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))  # sibling modules, however server.py is loaded
from analysis import align_runs, analytics, diagnostics, enrich, load_pricing, summarize
from classify import strip_payloads

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get('ORBIT_DB_PATH', str(ROOT / 'orbit.db')))
app = FastAPI(title='ORBIT Local Trace Service', version='0.2.0')
# Opt-in privacy switches. Defaults keep ORBIT's previous behaviour.
DROP_PAYLOADS = os.getenv('ORBIT_DROP_PAYLOADS', '0') == '1'      # strip prompt/response attributes at ingest
KEEP_STACKTRACES = os.getenv('ORBIT_CAPTURE_STACKTRACES', '0') == '1'
SESSION_KEYS = ('session.id', 'gen_ai.conversation.id', 'orbit.session.id')
BODY_LIMIT_BYTES = 2_000_000
# Disabled unless explicitly configured, to avoid unexpected data loss on upgrade.
RETENTION_DAYS = int(os.getenv('ORBIT_RETENTION_DAYS', '0'))
if RETENTION_DAYS < 0:
    raise ValueError('ORBIT_RETENTION_DAYS must be >= 0')



@contextmanager
def db():
    connection = sqlite3.connect(DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
        connection.commit()
    finally:
        connection.close()


def session_of(attrs):
    for key in SESSION_KEYS:
        value = attrs.get(key)
        if value is not None and str(value).strip():
            return str(value)[:200]
    return None


def init_database():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with db() as c:
        c.executescript('''
          PRAGMA journal_mode=WAL;
          CREATE TABLE IF NOT EXISTS agents (
            agent_id TEXT PRIMARY KEY, service TEXT, environment TEXT,
            first_seen_ns INTEGER, last_seen_ns INTEGER
          );
          CREATE TABLE IF NOT EXISTS spans (
            trace_id TEXT NOT NULL,
            span_id TEXT NOT NULL,
            parent_span_id TEXT,
            agent_id TEXT NOT NULL,
            name TEXT NOT NULL,
            start_ns INTEGER NOT NULL,
            end_ns INTEGER NOT NULL,
            status_code INTEGER NOT NULL,
            attrs_json TEXT NOT NULL,
            PRIMARY KEY (trace_id, span_id)
          );
          CREATE INDEX IF NOT EXISTS spans_by_agent ON spans(agent_id, start_ns DESC);
          CREATE INDEX IF NOT EXISTS spans_by_trace ON spans(trace_id, start_ns);
        ''')
        # Additive migration: older databases lack these columns.
        have = {r[1] for r in c.execute('PRAGMA table_info(spans)')}
        for column in ('events_json TEXT', 'status_message TEXT', 'session_id TEXT'):
            if column.split()[0] not in have:
                c.execute(f'ALTER TABLE spans ADD COLUMN {column}')
        c.execute('CREATE INDEX IF NOT EXISTS spans_by_session ON spans(session_id)')
        for row in c.execute('SELECT trace_id, span_id, attrs_json FROM spans WHERE session_id IS NULL').fetchall():
            sid = session_of(json.loads(row['attrs_json']))
            if sid:
                c.execute('UPDATE spans SET session_id=? WHERE trace_id=? AND span_id=?', (sid, row['trace_id'], row['span_id']))


init_database()


def otel_value(a):
    which = a.WhichOneof('value')
    if which == 'string_value':
        return a.string_value
    if which == 'bool_value':
        return a.bool_value
    if which == 'int_value':
        return a.int_value
    if which == 'double_value':
        return a.double_value
    if which == 'array_value':
        return [otel_value(x) for x in a.array_value.values]
    if which == 'kvlist_value':
        return {x.key: otel_value(x.value) for x in a.kvlist_value.values}
    if which == 'bytes_value':
        return '[binary omitted]'
    return None


def attributes(items):
    return {item.key: otel_value(item.value) for item in items}


def span_events(s):
    """Keep exception details. Other events keep name, time and attribute *names* only,
    because GenAI message events carry prompt text that ORBIT must not store by default."""
    events = []
    for e in s.events:
        a = attributes(e.attributes)
        if e.name == 'exception':
            kept = {'exception.type': str(a.get('exception.type', ''))[:200],
                    'exception.message': str(a.get('exception.message', ''))[:500]}
            if KEEP_STACKTRACES and a.get('exception.stacktrace'):
                kept['exception.stacktrace'] = str(a['exception.stacktrace'])[:4000]
        else:
            kept = {'attribute_keys': sorted(a)}
        events.append({'name': e.name, 'time_ns': int(e.time_unix_nano), 'attributes': kept})
    return events[:50]


def normalized(s, resource):
    ra = attributes(resource.attributes)
    agent = str(ra.get('orbit.agent.id') or ra.get('service.name') or 'unknown-agent')
    attrs = attributes(s.attributes)
    session = session_of(attrs)
    if DROP_PAYLOADS:
        attrs = strip_payloads(attrs)
    return (
        s.trace_id.hex(), s.span_id.hex(), s.parent_span_id.hex() or None,
        agent, s.name, int(s.start_time_unix_nano),
        int(s.end_time_unix_nano), int(s.status.code),
        json.dumps(attrs, separators=(',', ':')),
        str(ra.get('service.name', agent)),
        str(ra.get('deployment.environment.name', 'unknown')),
        json.dumps(span_events(s), separators=(',', ':')) if s.events else None,
        (s.status.message or None) and s.status.message[:300],
        session,
    )


def reconcile_agents(c):
    # Remove empty agents and recompute timestamps after deletion/retention.
    c.execute('DELETE FROM agents WHERE agent_id NOT IN (SELECT DISTINCT agent_id FROM spans)')
    c.execute('''UPDATE agents SET
        first_seen_ns=(SELECT MIN(start_ns) FROM spans WHERE spans.agent_id=agents.agent_id),
        last_seen_ns=(SELECT MAX(end_ns) FROM spans WHERE spans.agent_id=agents.agent_id)''')


def expire_old_traces(c, now_ns=None):
    # Delete entire traces older than the configured retention cutoff.
    if not RETENTION_DAYS:
        return 0
    cutoff = (time.time_ns() if now_ns is None else now_ns) - RETENTION_DAYS * 86_400 * 1_000_000_000
    # Retain a trace until its newest span ends before cutoff, not on its first span.
    trace_ids = [r[0] for r in c.execute('''SELECT trace_id FROM spans GROUP BY trace_id
                              HAVING MAX(end_ns) < ?''', (cutoff,))]
    if trace_ids:
        c.executemany('DELETE FROM spans WHERE trace_id=?', ((trace_id,) for trace_id in trace_ids))
        reconcile_agents(c)
    return len(trace_ids)


def persist_rows(rows):
    # Blocking SQLite I/O lives in a worker thread, not the async event loop.
    with db() as c:
        for r in rows:
            trace_id, span_id, parent_id, agent_id, name, start, end, status, attrs, service, env = r[:11]
            c.execute('''
                INSERT INTO agents(agent_id, service, environment, first_seen_ns, last_seen_ns)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(agent_id) DO UPDATE SET
                  service=excluded.service,
                  environment=excluded.environment,
                  first_seen_ns=MIN(agents.first_seen_ns,excluded.first_seen_ns),
                  last_seen_ns=MAX(agents.last_seen_ns,excluded.last_seen_ns)
            ''', (agent_id, service, env, start, end))
            c.execute('''
                INSERT INTO spans(trace_id,span_id,parent_span_id,agent_id,name,start_ns,end_ns,status_code,attrs_json,
                                  events_json,status_message,session_id)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(trace_id,span_id) DO UPDATE SET
                  parent_span_id=excluded.parent_span_id,
                  name=excluded.name, start_ns=excluded.start_ns, end_ns=excluded.end_ns,
                  status_code=excluded.status_code, attrs_json=excluded.attrs_json,
                  events_json=excluded.events_json, status_message=excluded.status_message,
                  session_id=excluded.session_id
            ''', r[:9] + r[11:14])
        expire_old_traces(c)


def decode_payload(data, encoding):
    if encoding in ('', 'identity'):
        return bytes(data)
    if encoding != 'gzip':
        raise HTTPException(415, 'Unsupported Content-Encoding (supported: identity, gzip)')
    try:
        # read only the maximum decompressed length + 1 to prevent gzip bombs.
        with gzip.GzipFile(fileobj=io.BytesIO(data), mode='rb') as stream:
            result = stream.read(BODY_LIMIT_BYTES + 1)
        if len(result) > BODY_LIMIT_BYTES:
            raise HTTPException(413, 'Decompressed OTLP payload exceeds 2 MB')
        return result
    except (EOFError, OSError) as exc:
        raise HTTPException(400, 'Invalid gzip OTLP payload') from exc


@app.post('/v1/traces')
async def ingest(request: Request):
    content_type = request.headers.get('content-type', '').split(';')[0].strip().lower()
    if content_type != 'application/x-protobuf':
        raise HTTPException(415, 'Expected OTLP/HTTP protobuf (application/x-protobuf)')
    encoding = request.headers.get('content-encoding', '').strip().lower()
    if encoding not in ('', 'identity', 'gzip'):
        raise HTTPException(415, 'Unsupported Content-Encoding (supported: identity, gzip)')
    compressed = bytearray()
    async for chunk in request.stream():
        compressed.extend(chunk)
        if len(compressed) > BODY_LIMIT_BYTES:
            raise HTTPException(413, 'Local collector has a 2 MB request-body limit')
    body = decode_payload(compressed, encoding)
    message = ExportTraceServiceRequest()
    try:
        message.ParseFromString(body)
    except Exception as exc:
        raise HTTPException(400, 'Invalid OTLP trace payload') from exc
    rows = []
    for rs in message.resource_spans:
        for ss in rs.scope_spans:
            for span in ss.spans:
                if len(span.trace_id) != 16 or len(span.span_id) != 8:
                    raise HTTPException(400, 'Invalid trace or span identifier')
                rows.append(normalized(span, rs.resource))
    if rows:
        await run_in_threadpool(persist_rows, rows)
    return Response(content=ExportTraceServiceResponse().SerializeToString(), media_type='application/x-protobuf')


@app.get('/api/health')
def health():
    _, pricing_error = load_pricing()
    return {'status': 'ok', 'mode': 'local-only', 'storage': 'sqlite', 'retention_days': RETENTION_DAYS,
            'drop_payloads': DROP_PAYLOADS, 'pricing_error': pricing_error}


@app.get('/api/agents')
def list_agents():
    with db() as c:
        return [dict(r) for r in c.execute('''
          SELECT a.*, count(DISTINCT s.trace_id) AS runs
          FROM agents a LEFT JOIN spans s USING (agent_id)
          GROUP BY a.agent_id ORDER BY a.last_seen_ns DESC
        ''')]


def trace_spans(c, trace_ids, pricing):
    """{trace_id: enriched spans} for the given traces, in one query."""
    if not trace_ids:
        return {}
    marks = ','.join('?' * len(trace_ids))
    rows = [dict(r) for r in c.execute(
        f'SELECT * FROM spans WHERE trace_id IN ({marks}) ORDER BY start_ns, end_ns DESC, span_id', trace_ids)]
    grouped = {}
    for row in rows:
        grouped.setdefault(row['trace_id'], []).append(row)
    return {tid: enrich(group, pricing) for tid, group in grouped.items()}


def candidate_traces(c, agent_id=None, session_id=None, since_ms=None, until_ms=None, status=None, q=None, limit=2000):
    """Trace IDs matching the SQL-expressible filters, newest first. One execution is one trace ID."""
    where, args = [], []
    if agent_id:
        where.append('agent_id=?'); args.append(agent_id)
    if session_id:
        where.append('session_id=?'); args.append(session_id)
    if q:
        like = '%' + q.replace('%', '').replace('_', '') + '%'
        where.append('(trace_id LIKE ? OR name LIKE ?)'); args += [like, like]
    having, hargs = [], []
    if since_ms is not None:
        having.append('MIN(start_ns) >= ?'); hargs.append(since_ms * 1_000_000)
    if until_ms is not None:
        having.append('MIN(start_ns) <= ?'); hargs.append(until_ms * 1_000_000)
    if status == 'error':
        having.append('SUM(status_code=2) > 0')
    elif status == 'ok':
        having.append('SUM(status_code=2) = 0')
    elif status:
        raise HTTPException(400, "status must be 'ok' or 'error'")
    sql = ('SELECT trace_id FROM spans' + (' WHERE ' + ' AND '.join(where) if where else '')
           + ' GROUP BY trace_id' + (' HAVING ' + ' AND '.join(having) if having else '')
           + ' ORDER BY MIN(start_ns) DESC LIMIT ?')
    return [r[0] for r in c.execute(sql, args + hargs + [limit])]


def summaries(c, trace_ids, pricing, agent_id=None):
    """One run per (trace ID, agent): the same trace ID from two applications stays two runs."""
    grouped = trace_spans(c, trace_ids, pricing)
    runs = []
    for tid in trace_ids:
        by_agent = {}
        for s in grouped.get(tid, []):
            by_agent.setdefault(s['agent_id'], []).append(s)
        runs += [summarize(group, pricing['currency']) for agent, group in by_agent.items()
                 if not agent_id or agent == agent_id]
    return runs, grouped


@app.get('/api/runs')
def list_runs(agent_id: str | None = None, status: str | None = None, q: str | None = None,
              session_id: str | None = None, model: str | None = None, kind: str | None = None,
              since_ms: int | None = None, until_ms: int | None = None,
              limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    # An execution is identified by trace ID. model/kind filters need span attributes, so they run
    # in Python over the newest 2000 matching traces. ponytail: fine for a local DB, index if it grows.
    pricing, _ = load_pricing()
    with db() as c:
        ids = candidate_traces(c, agent_id, session_id, since_ms, until_ms, status, q)
        runs, _ = summaries(c, ids, pricing, agent_id)
    if model:
        runs = [r for r in runs if model in r['models']]
    if kind:
        runs = [r for r in runs if kind in r['classes']]
    return [{**r, 'started_ns': r['started_ns'] or 0, 'finished_ns': r['finished_ns'] or 0}
            for r in runs[offset:offset + limit]]


@app.get('/api/sessions')
def list_sessions():
    with db() as c:
        return [dict(r) for r in c.execute('''
          SELECT session_id, COUNT(DISTINCT trace_id) AS runs, MIN(start_ns) AS started_ns, MAX(end_ns) AS finished_ns,
                 GROUP_CONCAT(DISTINCT agent_id) AS agents, SUM(status_code=2) AS error_spans
          FROM spans WHERE session_id IS NOT NULL GROUP BY session_id ORDER BY started_ns DESC LIMIT 100
        ''')]


@app.get('/api/analytics')
def get_analytics(agent_id: str | None = None, since_ms: int | None = None, until_ms: int | None = None):
    pricing, pricing_error = load_pricing()
    with db() as c:
        ids = candidate_traces(c, agent_id, None, since_ms, until_ms, None, None)
        runs, grouped = summaries(c, ids, pricing, agent_id)
    result = analytics(runs, grouped, pricing)
    result['coverage']['pricing_error'] = pricing_error
    return result


@app.get('/api/compare')
def compare_runs(a: str, b: str):
    a, b = validated_trace_id(a), validated_trace_id(b)
    pricing, _ = load_pricing()
    with db() as c:
        grouped = trace_spans(c, [a, b] if a != b else [a], pricing)
    for tid in (a, b):
        if tid not in grouped:
            raise HTTPException(404, f'Trace not found: {tid}')
    sa, sb = grouped[a], grouped[b]
    return align_runs(sa, sb, summarize(sa, pricing['currency']), summarize(sb, pricing['currency']))


def validated_trace_id(value: str) -> str:
    if len(value) != 32 or any(ch not in '0123456789abcdef' for ch in value.lower()):
        raise HTTPException(400, 'Invalid trace ID')
    return value.lower()


@app.delete('/api/runs/{trace_id}')
def delete_run(trace_id: str):
    # Delete all spans for one trace. Local-only MVP; no remote auth available.
    trace_id = validated_trace_id(trace_id)
    with db() as c:
        count = c.execute('SELECT COUNT(*) FROM spans WHERE trace_id=?', (trace_id,)).fetchone()[0]
        if not count:
            raise HTTPException(404, 'Trace not found')
        c.execute('DELETE FROM spans WHERE trace_id=?', (trace_id,))
        reconcile_agents(c)
    return {'deleted': True, 'trace_id': trace_id, 'spans_deleted': count}


@app.get('/api/runs/{trace_id}')
def run_detail(trace_id: str):
    trace_id = validated_trace_id(trace_id)
    pricing, _ = load_pricing()
    with db() as c:
        items = trace_spans(c, [trace_id], pricing).get(trace_id)
    if not items:
        raise HTTPException(404, 'Trace not found')
    summary = summarize(items, pricing['currency'])
    run_id = next((s['attributes'].get('orbit.run.id') for s in items if s['attributes'].get('orbit.run.id')), trace_id[:12])
    start = summary['started_ns'] if summary['started_ns'] is not None else min(s['start_ns'] for s in items)
    return {
        'trace_id': trace_id, 'run_id': run_id, 'agent_id': items[0]['agent_id'],
        'started_ns': start, 'duration_ms': summary['duration_ms'] if summary['duration_ms'] is not None else 0,
        'summary': summary,
        'diagnostics': diagnostics(items, summary),
        'steps': items,
        'edges': [{'from': s['parent_span_id'], 'to': s['span_id'], 'relationship': 'parent'}
                  for s in items if s['parent_span_id'] and not s['parent_missing']],
        'notice': 'Recorded span hierarchy only. Sibling timing does not establish causality. Raw prompts and responses are not captured.',
    }


@app.get('/')
def studio():
    return FileResponse(ROOT / 'studio.html', media_type='text/html')
