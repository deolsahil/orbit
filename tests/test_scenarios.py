"""Scenario tests: unusual-but-realistic inputs the collector, API and helper must survive.

No external services or model providers are used.
"""
import gzip
import importlib.util
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, ArrayValue, KeyValue, KeyValueList

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / 'platform/server.py'
PB = {'Content-Type': 'application/x-protobuf'}


def make_client(tmp_path, monkeypatch, days=0):
    monkeypatch.setenv('ORBIT_DB_PATH', str(tmp_path / 'scenario.db'))
    monkeypatch.setenv('ORBIT_RETENTION_DAYS', str(days))
    spec = importlib.util.spec_from_file_location('orbit_scn_' + str(time.time_ns()), SERVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return TestClient(mod.app)


@pytest.fixture
def client(tmp_path, monkeypatch):
    return make_client(tmp_path, monkeypatch)


def payload(spans, resource=None):
    """spans: list of dicts(trace, span, parent, name, start, end, status, attrs)."""
    msg = ExportTraceServiceRequest()
    rs = msg.resource_spans.add()
    for k, v in (resource or {}).items():
        rs.resource.attributes.add(key=k, value=AnyValue(string_value=v))
    ss = rs.scope_spans.add()
    now = time.time_ns()
    for d in spans:
        s = ss.spans.add()
        s.trace_id = int(d.get('trace', 1)).to_bytes(16, 'big')
        s.span_id = int(d.get('span', 1)).to_bytes(8, 'big')
        if d.get('parent'):
            s.parent_span_id = int(d['parent']).to_bytes(8, 'big')
        s.name = d.get('name', 'step')
        s.start_time_unix_nano = d.get('start', now - 1_000_000)
        s.end_time_unix_nano = d.get('end', now)
        s.status.code = d.get('status', 0)
        for k, v in (d.get('attrs') or {}).items():
            s.attributes.add(key=k, value=v if isinstance(v, AnyValue) else AnyValue(string_value=str(v)))
    return msg.SerializeToString()


def tid(n):
    return int(n).to_bytes(16, 'big').hex()


# ---------- ingest: malformed and hostile input ----------

def test_empty_but_valid_payload_is_accepted(client):
    assert client.post('/v1/traces', content=ExportTraceServiceRequest().SerializeToString(), headers=PB).status_code == 200
    assert client.get('/api/runs').json() == []


@pytest.mark.parametrize('headers', [{}, {'Content-Type': 'application/json'}, {'Content-Type': 'text/plain'}])
def test_wrong_or_missing_content_type_is_415(client, headers):
    assert client.post('/v1/traces', content=b'x', headers=headers).status_code == 415


def test_garbage_body_is_400(client):
    assert client.post('/v1/traces', content=b'\x00\x01not-protobuf\xff', headers=PB).status_code == 400


def test_oversize_body_is_413(client):
    assert client.post('/v1/traces', content=b'0' * 2_100_000, headers=PB).status_code == 413


def test_gzip_bomb_is_413(client):
    bomb = gzip.compress(b'0' * 6_000_000)
    assert len(bomb) < 2_000_000
    assert client.post('/v1/traces', content=bomb, headers={**PB, 'Content-Encoding': 'gzip'}).status_code == 413


def test_bad_gzip_is_400_and_unknown_encoding_is_415(client):
    assert client.post('/v1/traces', content=b'nope', headers={**PB, 'Content-Encoding': 'gzip'}).status_code == 400
    assert client.post('/v1/traces', content=b'x', headers={**PB, 'Content-Encoding': 'br'}).status_code == 415


def test_bad_ids_are_rejected_and_nothing_is_stored(client):
    msg = ExportTraceServiceRequest()
    s = msg.resource_spans.add().scope_spans.add().spans.add()
    s.trace_id = b'\x01' * 5
    s.span_id = b'\x01' * 8
    assert client.post('/v1/traces', content=msg.SerializeToString(), headers=PB).status_code == 400
    assert client.get('/api/runs').json() == []


# ---------- ingest: data shapes ----------

def test_all_attribute_types_unicode_and_large_values_round_trip(client):
    arr = AnyValue(array_value=ArrayValue(values=[AnyValue(string_value='a'), AnyValue(int_value=2)]))
    kv = AnyValue(kvlist_value=KeyValueList(values=[KeyValue(key='k', value=AnyValue(bool_value=True))]))
    attrs = {
        's': AnyValue(string_value='héllo 🌍 日本語'), 'i': AnyValue(int_value=-7), 'f': AnyValue(double_value=2.5),
        'b': AnyValue(bool_value=False), 'arr': arr, 'kv': kv, 'bytes': AnyValue(bytes_value=b'\x00\x01'),
        'big': AnyValue(string_value='x' * 100_000),
    }
    assert client.post('/v1/traces', content=payload([{'attrs': attrs}], {'service.name': 'shapes'}), headers=PB).status_code == 200
    a = client.get('/api/runs/' + tid(1)).json()['steps'][0]['attributes']
    assert a['s'] == 'héllo 🌍 日本語' and a['i'] == -7 and a['f'] == 2.5 and a['b'] is False
    assert a['arr'] == ['a', 2] and a['kv'] == {'k': True}
    assert a['bytes'] == '[binary omitted]' and len(a['big']) == 100_000


def test_agent_identity_rules(client):
    client.post('/v1/traces', content=payload([{'trace': 1}], {}), headers=PB)
    client.post('/v1/traces', content=payload([{'trace': 2}], {'service.name': 'svc'}), headers=PB)
    client.post('/v1/traces', content=payload([{'trace': 3}], {'service.name': 'svc2', 'orbit.agent.id': 'explicit'}), headers=PB)
    ids = {a['agent_id'] for a in client.get('/api/agents').json()}
    assert ids == {'unknown-agent', 'svc', 'explicit'}


def test_error_status_counts_and_negative_duration_is_safe(client):
    now = time.time_ns()
    body = payload([
        {'span': 1, 'name': 'root', 'start': now - 5_000_000, 'end': now, 'status': 0},
        {'span': 2, 'parent': 1, 'name': 'boom', 'start': now - 4_000_000, 'end': now - 3_000_000, 'status': 2},
        {'span': 3, 'parent': 1, 'name': 'clock-skew', 'start': now, 'end': now - 1_000_000},
    ])
    client.post('/v1/traces', content=body, headers=PB)
    run = client.get('/api/runs').json()[0]
    assert run['errors'] == 1 and run['step_count'] == 3
    detail = client.get('/api/runs/' + tid(1)).json()
    assert all(s['duration_ms'] >= 0 for s in detail['steps'])


def test_orphan_parent_has_no_edge_and_known_parent_does(client):
    client.post('/v1/traces', content=payload([
        {'span': 1, 'name': 'root'}, {'span': 2, 'parent': 1, 'name': 'child'}, {'span': 3, 'parent': 99, 'name': 'orphan'},
    ]), headers=PB)
    edges = client.get('/api/runs/' + tid(1)).json()['edges']
    assert [(e['from'], e['to']) for e in edges] == [(f'{1:016x}', f'{2:016x}')]


def test_big_trace_and_run_list_cap(client):
    client.post('/v1/traces', content=payload([{'span': i + 1, 'name': f's{i}'} for i in range(500)]), headers=PB)
    assert client.get('/api/runs').json()[0]['step_count'] == 500
    for n in range(2, 72):
        client.post('/v1/traces', content=payload([{'trace': n}]), headers=PB)
    assert len(client.get('/api/runs').json()) == 50


def test_same_trace_from_two_agents_stays_separate_runs(client):
    client.post('/v1/traces', content=payload([{'trace': 5, 'span': 1}], {'service.name': 'a'}), headers=PB)
    client.post('/v1/traces', content=payload([{'trace': 5, 'span': 2}], {'service.name': 'b'}), headers=PB)
    assert len(client.get('/api/runs').json()) == 2


def test_repeat_ingest_is_idempotent(client):
    body = payload([{'span': 1}, {'span': 2, 'parent': 1}])
    for _ in range(3):
        client.post('/v1/traces', content=body, headers=PB)
    assert client.get('/api/runs').json()[0]['step_count'] == 2


def test_concurrent_ingest_loses_nothing(client):
    results = []

    def send(n):
        results.append(client.post('/v1/traces', content=payload([{'trace': n}], {'service.name': 'c'}), headers=PB).status_code)

    threads = [threading.Thread(target=send, args=(n,)) for n in range(1, 31)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count(200) == 30
    assert len(client.get('/api/runs').json()) == 30


# ---------- API behaviour ----------

def test_run_lookup_validation(client):
    client.post('/v1/traces', content=payload([{'trace': 255}]), headers=PB)
    assert client.get('/api/runs/' + tid(255).upper()).status_code == 200      # case-insensitive
    assert client.get('/api/runs/zz').status_code == 400
    assert client.get('/api/runs/' + 'g' * 32).status_code == 400
    assert client.get('/api/runs/' + tid(999)).status_code == 404


def test_filter_and_injection_attempt(client):
    client.post('/v1/traces', content=payload([{'trace': 1}], {'service.name': 'one'}), headers=PB)
    client.post('/v1/traces', content=payload([{'trace': 2}], {'service.name': 'two'}), headers=PB)
    assert [r['agent_id'] for r in client.get('/api/runs', params={'agent_id': 'one'}).json()] == ['one']
    assert client.get('/api/runs', params={'agent_id': "' OR 1=1 --"}).json() == []
    assert len(client.get('/api/runs').json()) == 2


def test_delete_lifecycle_removes_empty_agent(client):
    client.post('/v1/traces', content=payload([{'trace': 7}], {'service.name': 'gone'}), headers=PB)
    assert client.delete('/api/runs/' + tid(7)).status_code == 200
    assert client.delete('/api/runs/' + tid(7)).status_code == 404
    assert client.delete('/api/runs/bad').status_code == 400
    assert client.get('/api/agents').json() == []


def test_retention_purges_old_runs_only_when_enabled(tmp_path, monkeypatch):
    old = time.time_ns() - 40 * 86_400 * 1_000_000_000
    results = {}
    for name, days in (('off', 0), ('on', 30)):
        (tmp_path / name).mkdir()
        c = make_client(tmp_path / name, monkeypatch, days=days)
        c.post('/v1/traces', content=payload([{'trace': 1, 'start': old - 1000, 'end': old}]), headers=PB)
        c.post('/v1/traces', content=payload([{'trace': 2}]), headers=PB)
        results[name] = {r['trace_id'] for r in c.get('/api/runs').json()}
    assert results['off'] == {tid(1), tid(2)}
    assert results['on'] == {tid(2)}


def test_health_and_static_page(client):
    h = client.get('/api/health').json()
    assert h['status'] == 'ok' and h['mode'] == 'local-only'
    page = client.get('/')
    assert page.status_code == 200 and 'Github-Personal' not in page.text


# ---------- helper: failure reasons are recorded ----------

@pytest.fixture
def helper():
    sys.path.insert(0, str(ROOT / 'examples'))
    import orbit_telemetry
    return orbit_telemetry


class FakeSpan:
    def __init__(self):
        self.attrs = {}

    def set_attribute(self, k, v):
        self.attrs[k] = v


def test_helper_records_error_type_and_trimmed_message(helper, monkeypatch):
    monkeypatch.delenv('ORBIT_CAPTURE_ERROR_MESSAGES', raising=False)
    span = FakeSpan()
    helper._record_error(span, ValueError('x' * 500))
    assert span.attrs['error.type'] == 'ValueError' and len(span.attrs['error.message']) == 200


def test_helper_message_capture_can_be_disabled(helper, monkeypatch):
    monkeypatch.setenv('ORBIT_CAPTURE_ERROR_MESSAGES', '0')
    span = FakeSpan()
    helper._record_error(span, RuntimeError('secret prompt text'))
    assert span.attrs == {'error.type': 'RuntimeError'}


def test_helper_operation_reraises_and_observe_wraps(helper):
    with pytest.raises(KeyError):
        with helper.operation('x'):
            raise KeyError('k')

    @helper.observe('f')
    def f(a):
        return a + 1
    assert f(1) == 2
