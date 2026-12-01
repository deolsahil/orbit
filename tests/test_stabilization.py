"""QA-06 collector stabilization regression tests. No external APIs required."""
import gzip
import importlib.util
import json
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.common.v1.common_pb2 import AnyValue

SERVER = Path(__file__).resolve().parents[1] / 'platform/server.py'


def make_client(tmp_path, monkeypatch, days=0):
    monkeypatch.setenv('ORBIT_DB_PATH', str(tmp_path / 'qa.db'))
    monkeypatch.setenv('ORBIT_RETENTION_DAYS', str(days))
    name = 'orbit_test_server_' + str(time.time_ns())
    spec = importlib.util.spec_from_file_location(name, SERVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return TestClient(mod.app), mod


def make_payload(trace_num=1, end_ns=None):
    end_ns = end_ns if end_ns is not None else time.time_ns()
    begin_ns = end_ns - 2_000_000_000
    msg = ExportTraceServiceRequest()
    rs = msg.resource_spans.add()
    rs.resource.attributes.add(key='service.name', value=AnyValue(string_value='qa06-app'))
    scope = rs.scope_spans.add()
    span = scope.spans.add()
    span.trace_id = trace_num.to_bytes(16, 'big')
    span.span_id = (1).to_bytes(8,'big')
    span.name = 'model.chat'
    span.start_time_unix_nano = begin_ns
    span.end_time_unix_nano = end_ns
    span.attributes.add(key='gen_ai.request.model', value=AnyValue(string_value='test-model'))
    return msg.SerializeToString(), span.trace_id.hex()


def headers(encoding=None):
    h = {'Content-Type': 'application/x-protobuf'}
    if encoding:
        h['Content-Encoding'] = encoding
    return h


def test_gzip_identity_and_duplicate_ingest(tmp_path, monkeypatch):
    client, module = make_client(tmp_path, monkeypatch)
    body, ident = make_payload()
    assert client.post('/v1/traces', content=body, headers=headers()).status_code == 200
    assert client.post('/v1/traces', content=gzip.compress(body), headers=headers('gzip')).status_code == 200
    runs = client.get('/api/runs').json()
    assert len(runs) == 1 and runs[0]['step_count'] == 1
    detail = client.get('/api/runs/' + ident).json()
    assert detail['steps'][0]['attributes']['gen_ai.request.model'] == 'test-model'
    assert client.get('/api/health').json()['retention_days'] == 0


def test_bad_encoding_bad_gzip_and_oversize(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch)
    body, _ = make_payload()
    assert client.post('/v1/traces', content=body, headers=headers('br')).status_code == 415
    assert client.post('/v1/traces', content=b'junk', headers=headers('gzip')).status_code == 400
    assert client.post('/v1/traces', content=gzip.compress(b'X' * 2_000_001), headers=headers('gzip')).status_code == 413
    assert client.post('/v1/traces', content=b'X' * 2_000_001, headers=headers()).status_code == 413
    assert client.get('/api/runs').json() == []


def test_delete_trace_and_agent_cleanup(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch)
    body, ident = make_payload()
    client.post('/v1/traces', content=body, headers=headers())
    bad_id='invalid'
    assert client.delete('/api/runs/'+bad_id).status_code == 400
    d = client.delete('/api/runs/'+ident)
    assert d.status_code == 200
    assert d.json()['spans_deleted'] == 1
    assert client.delete('/api/runs/'+ident).status_code == 404
    assert client.get('/api/runs/'+ident).status_code == 404
    assert client.get('/api/runs').json() == []
    assert client.get('/api/agents').json() == []


def test_retention_opt_in_expires_whole_old_trace(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch, days=30)
    old, old_id = make_payload(1, end_ns=time.time_ns()-35*86_400*1_000_000_000)
    recent, new_id = make_payload(2)
    assert client.post('/v1/traces', content=old, headers=headers()).status_code == 200
    assert client.post('/v1/traces', content=recent, headers=headers()).status_code == 200
    assert client.get('/api/runs/'+old_id).status_code == 404
    assert client.get('/api/runs/'+new_id).status_code == 200
    assert client.get('/api/health').json()['retention_days'] == 30


def test_no_retention_unless_configured(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch, days=0)
    old, old_id = make_payload(4, end_ns=time.time_ns()-200*86_400*1_000_000_000)
    assert client.post('/v1/traces', content=old, headers=headers()).status_code == 200
    assert client.get('/api/runs/'+old_id).status_code == 200


def test_blocking_writes_use_thread_pool(tmp_path, monkeypatch):
    client, mod = make_client(tmp_path, monkeypatch)
    invoked=[]
    original=mod.run_in_threadpool
    async def observed_run_in_threadpool(func,*args,**kwargs):
        invoked.append(func.__name__)
        return await original(func,*args,**kwargs)
    monkeypatch.setattr(mod,'run_in_threadpool',observed_run_in_threadpool)
    body,_ = make_payload()
    assert client.post('/v1/traces',content=body,headers=headers()).status_code == 200
    assert invoked == ['persist_rows']
