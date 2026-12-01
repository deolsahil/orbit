"""Tracing correctness, explorer data, comparison, analytics and filters.

Everything is synthetic OTLP sent to an in-process server. No model provider is called.
"""
import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.common.v1.common_pb2 import AnyValue

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'platform'))
from classify import classify  # noqa: E402

PB = {'Content-Type': 'application/x-protobuf'}
T0 = 1_800_000_000_000_000_000  # fixed epoch so durations are exact


def load(tmp_path, monkeypatch, **env):
    monkeypatch.setenv('ORBIT_DB_PATH', str(tmp_path / 'o.db'))
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    spec = importlib.util.spec_from_file_location('orbit_obs_' + str(time.time_ns()), ROOT / 'platform/server.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return TestClient(mod.app)


@pytest.fixture
def client(tmp_path, monkeypatch):
    return load(tmp_path, monkeypatch)


def anyv(v):
    if isinstance(v, bool):
        return AnyValue(bool_value=v)
    if isinstance(v, int):
        return AnyValue(int_value=v)
    return AnyValue(string_value=str(v))


def send(client, spans, agent='app'):
    """spans: dicts with trace, span, parent, name, start, end (ms offsets from T0), status, msg, attrs, events."""
    msg = ExportTraceServiceRequest()
    rs = msg.resource_spans.add()
    rs.resource.attributes.add(key='service.name', value=AnyValue(string_value=agent))
    ss = rs.scope_spans.add()
    for d in spans:
        s = ss.spans.add()
        s.trace_id = int(d.get('trace', 1)).to_bytes(16, 'big')
        s.span_id = int(d['span']).to_bytes(8, 'big')
        if d.get('parent'):
            s.parent_span_id = int(d['parent']).to_bytes(8, 'big')
        s.name = d.get('name', 'step')
        s.start_time_unix_nano = T0 + int(d.get('start', 0) * 1e6) + d.get('day', 0) * 86_400 * 10**9
        s.end_time_unix_nano = 0 if d.get('open') else T0 + int(d.get('end', 10) * 1e6) + d.get('day', 0) * 86_400 * 10**9
        s.status.code = d.get('status', 0)
        s.status.message = d.get('msg', '')
        for k, v in (d.get('attrs') or {}).items():
            s.attributes.add(key=k, value=anyv(v))
        for ev in d.get('events', []):
            e = s.events.add()
            e.name = ev['name']
            e.time_unix_nano = T0 + 1
            for k, v in ev.get('attrs', {}).items():
                e.attributes.add(key=k, value=anyv(v))
    r = client.post('/v1/traces', content=msg.SerializeToString(), headers=PB)
    assert r.status_code == 200, r.text


def tid(n):
    return int(n).to_bytes(16, 'big').hex()


LLM = {'gen_ai.operation.name': 'chat', 'gen_ai.request.model': 'm1', 'gen_ai.provider.name': 'p'}


# ---------- classification: evidence, not names ----------

@pytest.mark.parametrize('name,attrs,cls,verified', [
    ('model.chat', LLM, 'llm', True),
    ('rag.generate', {'demo.model': 'deterministic-stub-not-an-llm'}, 'mock', False),
    ('model.chat', {'demo.model': 'deterministic-stub-not-an-llm', **LLM}, 'mock', False),  # stub flag outranks model attrs
    ('rag.generate', {}, 'generation_unverified', False),
    ('model.chat', {}, 'generation_unverified', False),          # name alone never proves an LLM
    ('llm.call', {}, 'generation_unverified', False),
    ('anything', {'gen_ai.request.model': 'x'}, 'llm', True),
    ('anything', {'openinference.span.kind': 'LLM'}, 'llm', True),
    ('anything', {'gen_ai.operation.name': 'execute_tool'}, 'tool', False),
    ('embed', {'gen_ai.operation.name': 'embeddings'}, 'embedding', False),
    ('lookup', {'gen_ai.tool.name': 'calc'}, 'tool', False),
    ('rag.retrieve', {}, 'retriever', False),
    ('rerank', {}, 'reranker', False),
    ('zzz', {}, 'span', False),                                   # unknown stays unknown
])
def test_classification_is_evidence_based(name, attrs, cls, verified):
    c = classify(name, attrs, parent_span_id='ab')
    assert (c['cls'], c['llm_verified']) == (cls, verified)


def test_name_inferred_classes_are_flagged_and_never_llm():
    c = classify('rag.retrieve', {}, 'ab')
    assert c['from_name'] is True and c['cls'] != 'llm'
    assert classify('x', {'gen_ai.request.model': 'm'}, 'ab')['from_name'] is False


def test_root_without_other_evidence_is_request():
    assert classify('handle', {}, None)['cls'] == 'request'


def test_api_exposes_classification_and_never_invents_tokens(client):
    send(client, [{'span': 1, 'name': 'root', 'end': 50},
                  {'span': 2, 'parent': 1, 'name': 'model.chat', 'attrs': LLM, 'start': 5, 'end': 40},
                  {'span': 3, 'parent': 1, 'name': 'rag.generate', 'attrs': {'demo.model': 'deterministic-stub-not-an-llm'}, 'start': 41, 'end': 45}])
    d = client.get(f'/api/runs/{tid(1)}').json()
    by = {s['name']: s for s in d['steps']}
    assert by['model.chat']['classification']['cls'] == 'llm'
    assert by['model.chat']['usage'] == {'input_tokens': None, 'output_tokens': None}  # absent, not zero
    assert by['model.chat']['cost'] is None
    assert by['rag.generate']['classification']['cls'] == 'mock'
    assert d['summary']['input_tokens'] is None and d['summary']['cost'] is None
    assert d['summary']['models'] == ['m1']


# ---------- structure: hierarchy, parallel, out-of-order, orphans ----------

def test_nested_and_parallel_spans_have_depth_and_self_time(client):
    send(client, [{'span': 1, 'name': 'root', 'end': 100},
                  {'span': 2, 'parent': 1, 'name': 'a', 'start': 10, 'end': 60},
                  {'span': 3, 'parent': 1, 'name': 'b', 'start': 20, 'end': 70},   # parallel with a
                  {'span': 4, 'parent': 2, 'name': 'a1', 'start': 15, 'end': 30}])
    s = {x['name']: x for x in client.get(f'/api/runs/{tid(1)}').json()['steps']}
    assert [s[n]['depth'] for n in ('root', 'a', 'b', 'a1')] == [0, 1, 1, 2]
    assert s['root']['self_ms'] == pytest.approx(40.0)   # 100 minus union(10..70)=60: parallel overlap counted once
    assert s['a']['self_ms'] == pytest.approx(35.0)


def test_children_arriving_before_parent_in_separate_batches(client):
    send(client, [{'span': 2, 'parent': 1, 'name': 'child', 'start': 5, 'end': 20}])
    assert client.get(f'/api/runs/{tid(1)}').json()['diagnostics'][0]['kind'] == 'missing_parent'
    send(client, [{'span': 1, 'name': 'root', 'end': 30}])
    d = client.get(f'/api/runs/{tid(1)}').json()
    assert not [x for x in d['diagnostics'] if x['kind'] == 'missing_parent']
    assert {s['name']: s['depth'] for s in d['steps']} == {'root': 0, 'child': 1}
    assert d['edges'] == [{'from': '0000000000000001', 'to': '0000000000000002', 'relationship': 'parent'}]


def test_missing_parent_is_reported_and_has_no_edge(client):
    send(client, [{'span': 2, 'parent': 99, 'name': 'orphan', 'end': 5}])
    d = client.get(f'/api/runs/{tid(1)}').json()
    assert d['edges'] == [] and d['steps'][0]['parent_missing'] is True
    assert any(x['kind'] == 'missing_parent' for x in d['diagnostics'])


def test_parent_cycle_does_not_hang_or_crash(client):
    send(client, [{'span': 1, 'parent': 2, 'name': 'a'}, {'span': 2, 'parent': 1, 'name': 'b'}])
    assert client.get(f'/api/runs/{tid(1)}').status_code == 200


# ---------- timing: incomplete and negative ----------

def test_unfinished_span_is_flagged_and_does_not_distort_run_duration(client):
    send(client, [{'span': 1, 'name': 'root', 'end': 50}, {'span': 2, 'parent': 1, 'name': 'stuck', 'start': 10, 'open': True}])
    d = client.get(f'/api/runs/{tid(1)}').json()
    stuck = next(s for s in d['steps'] if s['name'] == 'stuck')
    assert stuck['incomplete'] is True and stuck['duration_ms'] == 0.0 and stuck['self_ms'] is None
    assert d['duration_ms'] == pytest.approx(50.0)
    assert any(x['kind'] == 'incomplete_span' for x in d['diagnostics'])


def test_end_before_start_is_incomplete_not_negative(client):
    send(client, [{'span': 1, 'start': 50, 'end': 10}])
    s = client.get(f'/api/runs/{tid(1)}').json()['steps'][0]
    assert s['incomplete'] and s['duration_ms'] == 0.0


def test_all_spans_incomplete_gives_unknown_duration_not_zero(client):
    send(client, [{'span': 1, 'open': True}])
    run = client.get('/api/runs').json()[0]
    assert run['duration_ms'] is None


# ---------- errors and exception events ----------

def test_exception_event_and_status_message_are_preserved(client):
    send(client, [{'span': 1, 'name': 'call', 'status': 2, 'msg': 'boom',
                   'events': [{'name': 'exception', 'attrs': {'exception.type': 'ValueError', 'exception.message': 'bad input',
                                                              'exception.stacktrace': 'Traceback SECRET'}}]}])
    s = client.get(f'/api/runs/{tid(1)}').json()['steps'][0]
    assert s['error'] == {'type': 'ValueError', 'message': 'bad input'}
    assert s['events'][0]['attributes'] == {'exception.type': 'ValueError', 'exception.message': 'bad input'}  # no stacktrace by default
    assert s['status_message'] == 'boom'
    diag = client.get(f'/api/runs/{tid(1)}').json()['diagnostics']
    assert diag[0]['kind'] == 'error' and 'bad input' in diag[0]['text']


def test_stacktrace_only_with_explicit_opt_in(tmp_path, monkeypatch):
    c = load(tmp_path, monkeypatch, ORBIT_CAPTURE_STACKTRACES='1')
    send(c, [{'span': 1, 'status': 2, 'events': [{'name': 'exception', 'attrs': {'exception.stacktrace': 'tb'}}]}])
    assert c.get(f'/api/runs/{tid(1)}').json()['steps'][0]['events'][0]['attributes']['exception.stacktrace'] == 'tb'


def test_message_events_never_store_prompt_text(client):
    send(client, [{'span': 1, 'events': [{'name': 'gen_ai.user.message', 'attrs': {'content': 'my secret prompt'}}]}])
    raw = json.dumps(client.get(f'/api/runs/{tid(1)}').json())
    assert 'my secret prompt' not in raw
    assert client.get(f'/api/runs/{tid(1)}').json()['steps'][0]['events'][0]['attributes'] == {'attribute_keys': ['content']}


def test_exception_event_on_ok_span_is_a_warning_not_an_error(client):
    send(client, [{'span': 1, 'events': [{'name': 'exception', 'attrs': {'exception.type': 'Retry'}}]}])
    d = client.get(f'/api/runs/{tid(1)}').json()
    assert d['summary']['status'] == 'ok' and d['diagnostics'][0]['kind'] == 'exception_event'


def test_drop_payloads_switch_strips_prompt_attributes(tmp_path, monkeypatch):
    c = load(tmp_path, monkeypatch, ORBIT_DROP_PAYLOADS='1')
    send(c, [{'span': 1, 'attrs': {'input.value': 'secret', 'gen_ai.input.messages': 'secret', 'keep': 'ok'}}])
    assert c.get(f'/api/runs/{tid(1)}').json()['steps'][0]['attributes'] == {'keep': 'ok'}


# ---------- diagnostics cite evidence ----------

def test_bottleneck_cites_the_span_and_its_share(client):
    send(client, [{'span': 1, 'name': 'root', 'end': 100}, {'span': 2, 'parent': 1, 'name': 'slow', 'start': 5, 'end': 90},
                  {'span': 3, 'parent': 1, 'name': 'fast', 'start': 91, 'end': 95}])
    d = [x for x in client.get(f'/api/runs/{tid(1)}').json()['diagnostics'] if x['kind'] == 'bottleneck'][0]
    assert d['span_id'] == '0000000000000002' and '85.0 ms' in d['text'] and '85%' in d['text']


def test_unverified_generation_is_called_out(client):
    send(client, [{'span': 1, 'name': 'rag.generate'}])
    assert client.get(f'/api/runs/{tid(1)}').json()['diagnostics'][0]['kind'] == 'unverified_generation'


# ---------- tokens and cost ----------

def test_cost_requires_pricing_config_and_known_tokens(tmp_path, monkeypatch):
    price = tmp_path / 'p.json'
    price.write_text(json.dumps({'currency': 'USD', 'models': {'m1': {'input_per_million': 2, 'output_per_million': 10}}}))
    c = load(tmp_path, monkeypatch, ORBIT_PRICING_FILE=str(price))
    send(c, [{'trace': 1, 'span': 1, 'name': 'model.chat', 'attrs': {**LLM, 'gen_ai.usage.input_tokens': 1000, 'gen_ai.usage.output_tokens': 500}},
             {'trace': 2, 'span': 1, 'name': 'model.chat', 'attrs': {**LLM, 'gen_ai.usage.input_tokens': 1000}},   # output unknown
             {'trace': 3, 'span': 1, 'name': 'model.chat', 'attrs': {**LLM, 'gen_ai.request.model': 'unpriced', 'gen_ai.usage.input_tokens': 5, 'gen_ai.usage.output_tokens': 5}}])
    cost = {n: c.get(f'/api/runs/{tid(n)}').json()['summary']['cost'] for n in (1, 2, 3)}
    assert cost[1] == pytest.approx(0.007) and cost[2] is None and cost[3] is None


def test_no_pricing_file_means_cost_is_null_everywhere(client):
    send(client, [{'span': 1, 'attrs': {**LLM, 'gen_ai.usage.input_tokens': 10, 'gen_ai.usage.output_tokens': 10}}])
    assert client.get(f'/api/runs/{tid(1)}').json()['summary']['cost'] is None
    assert client.get('/api/analytics').json()['by_model'][0]['cost'] is None


def test_broken_pricing_file_is_reported_not_swallowed(tmp_path, monkeypatch):
    bad = tmp_path / 'bad.json'
    bad.write_text('{not json')
    c = load(tmp_path, monkeypatch, ORBIT_PRICING_FILE=str(bad))
    assert 'ORBIT_PRICING_FILE unusable' in c.get('/api/health').json()['pricing_error']


# ---------- filters, sessions ----------

def test_run_filters(client):
    send(client, [{'trace': 1, 'span': 1, 'name': 'ok-root', 'attrs': {'session.id': 's1', **LLM}}], agent='a')
    send(client, [{'trace': 2, 'span': 1, 'name': 'bad-root', 'status': 2, 'attrs': {'session.id': 's1'}}], agent='b')
    send(client, [{'trace': 3, 'span': 1, 'name': 'old', 'day': -10}], agent='a')
    ids = lambda **q: sorted(r['trace_id'] for r in client.get('/api/runs', params=q).json())
    assert ids(status='error') == [tid(2)]
    assert ids(status='ok') == [tid(1), tid(3)]
    assert ids(session_id='s1') == [tid(1), tid(2)]
    assert ids(agent_id='a') == [tid(1), tid(3)]
    assert ids(model='m1') == [tid(1)]
    assert ids(kind='llm') == [tid(1)]
    assert ids(q=tid(2)[-4:]) == [tid(2)]
    assert ids(q='bad-root') == [tid(2)]
    assert ids(since_ms=(T0 // 10**6) - 1000) == [tid(1), tid(2)]
    assert ids(until_ms=(T0 // 10**6) - 86_400_000) == [tid(3)]
    assert client.get('/api/runs', params={'status': 'weird'}).status_code == 400
    assert client.get('/api/runs', params={'limit': 0}).status_code == 422


def test_filter_text_is_parameterised(client):
    send(client, [{'span': 1}])
    assert client.get('/api/runs', params={'q': "x' OR '1'='1"}).json() == []


def test_sessions_group_runs(client):
    send(client, [{'trace': 1, 'span': 1, 'attrs': {'session.id': 'chat-1'}}, {'trace': 2, 'span': 1, 'attrs': {'gen_ai.conversation.id': 'chat-1'}}])
    send(client, [{'trace': 3, 'span': 1}])
    sessions = client.get('/api/sessions').json()
    assert len(sessions) == 1 and sessions[0]['session_id'] == 'chat-1' and sessions[0]['runs'] == 2


def test_pagination(client):
    send(client, [{'trace': n, 'span': 1, 'start': n} for n in range(1, 6)])
    page = client.get('/api/runs', params={'limit': 2, 'offset': 2}).json()
    assert [r['trace_id'] for r in page] == [tid(3), tid(2)]


# ---------- migration ----------

def test_old_database_is_migrated_and_session_backfilled(tmp_path, monkeypatch):
    import sqlite3
    db = tmp_path / 'o.db'
    con = sqlite3.connect(db)
    con.executescript('''CREATE TABLE agents(agent_id TEXT PRIMARY KEY, service TEXT, environment TEXT, first_seen_ns INTEGER, last_seen_ns INTEGER);
      CREATE TABLE spans(trace_id TEXT NOT NULL, span_id TEXT NOT NULL, parent_span_id TEXT, agent_id TEXT NOT NULL, name TEXT NOT NULL,
        start_ns INTEGER NOT NULL, end_ns INTEGER NOT NULL, status_code INTEGER NOT NULL, attrs_json TEXT NOT NULL, PRIMARY KEY(trace_id, span_id));''')
    con.execute("INSERT INTO spans VALUES(?,?,?,?,?,?,?,?,?)", (tid(1), '0000000000000001', None, 'old', 'x', T0, T0 + 10**7, 0, '{"session.id":"s9"}'))
    con.execute("INSERT INTO agents VALUES('old','old','local',?,?)", (T0, T0 + 10**7))
    con.commit()
    con.close()
    c = load(tmp_path, monkeypatch)
    assert c.get(f'/api/runs/{tid(1)}').status_code == 200
    assert c.get('/api/runs', params={'session_id': 's9'}).json()[0]['trace_id'] == tid(1)


# ---------- compare ----------

def _run(client, trace, shape, agent='app'):
    send(client, [{'trace': trace, **s} for s in shape], agent=agent)


def test_compare_aligns_spans_and_reports_differences(client):
    _run(client, 1, [{'span': 1, 'name': 'ask', 'end': 100},
                     {'span': 2, 'parent': 1, 'name': 'retrieve', 'start': 1, 'end': 21},
                     {'span': 3, 'parent': 1, 'name': 'model.chat', 'attrs': {**LLM, 'gen_ai.usage.input_tokens': 10, 'gen_ai.usage.output_tokens': 5}, 'start': 22, 'end': 90},
                     {'span': 4, 'parent': 1, 'name': 'cache', 'start': 91, 'end': 95}])
    _run(client, 2, [{'span': 1, 'name': 'ask', 'end': 160, 'status': 2},
                     {'span': 2, 'parent': 1, 'name': 'retrieve', 'start': 1, 'end': 11},
                     {'span': 3, 'parent': 1, 'name': 'model.chat', 'attrs': {**LLM, 'gen_ai.request.model': 'm2', 'gen_ai.usage.input_tokens': 10, 'gen_ai.usage.output_tokens': 50}, 'start': 12, 'end': 150, 'status': 2},
                     {'span': 5, 'parent': 1, 'name': 'validate', 'start': 151, 'end': 158}])
    d = client.get('/api/compare', params={'a': tid(1), 'b': tid(2)}).json()
    rows = {r['name']: r for r in d['rows']}
    assert d['totals'] == {'duration_delta_ms': pytest.approx(60.0), 'error_delta': 2, 'matched': 3, 'only_a': 1, 'only_b': 1, 'changed': 2}
    assert rows['retrieve']['delta_ms'] == pytest.approx(-10.0) and rows['retrieve']['delta_pct'] == -50.0
    assert rows['cache']['match'] == 'only_a' and rows['validate']['match'] == 'only_b'
    assert 'model m1 -> m2' in rows['model.chat']['changes'] and 'status ok -> error' in rows['model.chat']['changes']
    assert 'output tokens 5 -> 50' in rows['model.chat']['changes']
    assert rows['cache']['delta_ms'] is None   # unmatched spans get no fabricated delta


def test_compare_repeated_siblings_align_by_occurrence(client):
    both = lambda t, d: _run(client, t, [{'span': 1, 'name': 'root', 'end': 100}] +
                             [{'span': 2 + i, 'parent': 1, 'name': 'tool', 'start': 10 * (i + 1), 'end': 10 * (i + 1) + d} for i in range(3)])
    both(1, 5)
    both(2, 8)
    d = client.get('/api/compare', params={'a': tid(1), 'b': tid(2)}).json()
    tools = [r for r in d['rows'] if r['name'] == 'tool']
    assert len(tools) == 3 and all(r['match'] == 'both' and r['delta_ms'] == pytest.approx(3.0) for r in tools)


def test_compare_same_run_and_errors(client):
    _run(client, 1, [{'span': 1}])
    d = client.get('/api/compare', params={'a': tid(1), 'b': tid(1)}).json()
    assert d['totals']['changed'] == 0 and d['totals']['duration_delta_ms'] == 0
    assert client.get('/api/compare', params={'a': tid(1), 'b': tid(9)}).status_code == 404
    assert client.get('/api/compare', params={'a': 'zz', 'b': tid(1)}).status_code == 400
    assert client.get('/api/compare', params={'a': tid(1)}).status_code == 422


# ---------- analytics ----------

def test_analytics_percentiles_rates_models_and_unknowns(client):
    for n, (dur, status) in enumerate([(10, 0), (20, 0), (30, 0), (100, 2)], start=1):
        _run(client, n, [{'span': 1, 'name': 'root', 'end': dur, 'status': status},
                         {'span': 2, 'parent': 1, 'name': 'model.chat', 'start': 1, 'end': dur - 1,
                          'attrs': {**LLM, **({'gen_ai.usage.input_tokens': 100, 'gen_ai.usage.output_tokens': 20} if n <= 2 else {})}}])
    a = client.get('/api/analytics').json()
    assert a['totals'] == {'runs': 4, 'failed': 1, 'success_rate': 0.75}
    assert a['latency']['n'] == 4 and a['latency']['p50_ms'] == 20 and a['latency']['p95_ms'] == 100
    m = a['by_model'][0]
    assert (m['calls'], m['calls_with_usage'], m['input_tokens'], m['output_tokens']) == (4, 2, 200, 40)
    assert m['cost'] is None and a['coverage'] == {'llm_calls': 4, 'llm_calls_with_usage': 2, 'pricing_configured': False, 'currency': None, 'pricing_error': None}
    assert a['by_agent'][0]['runs'] == 4 and len(a['trend']) == 1


def test_analytics_empty_database_is_all_unknown(client):
    a = client.get('/api/analytics').json()
    assert a['totals'] == {'runs': 0, 'failed': 0, 'success_rate': None}
    assert a['latency']['p50_ms'] is None and a['by_model'] == [] and a['trend'] == []


def test_analytics_respects_time_window(client):
    _run(client, 1, [{'span': 1, 'day': -10}])
    _run(client, 2, [{'span': 1}])
    since = (T0 // 10**6) - 86_400_000
    assert client.get('/api/analytics', params={'since_ms': since}).json()['totals']['runs'] == 1
    assert client.get('/api/analytics').json()['totals']['runs'] == 2


# ---------- compatibility ----------

def test_legacy_fields_still_present(client):
    send(client, [{'span': 1, 'name': 'root', 'end': 10}])
    d = client.get(f'/api/runs/{tid(1)}').json()
    for key in ('trace_id', 'run_id', 'agent_id', 'started_ns', 'duration_ms', 'steps', 'edges', 'notice'):
        assert key in d
    for key in ('span_id', 'parent_span_id', 'start_ns', 'end_ns', 'status_code', 'attributes', 'duration_ms'):
        assert key in d['steps'][0]
    run = client.get('/api/runs').json()[0]
    for key in ('trace_id', 'agent_id', 'started_ns', 'finished_ns', 'step_count', 'errors', 'duration_ms'):
        assert key in run
