"""UI integration tests — needs playwright and Chromium. Run with pytest -q tests."""
import json
import os
import shutil
from pathlib import Path
from playwright.sync_api import sync_playwright

from conftest import served

HTML = Path(__file__).resolve().parents[1] / 'platform/studio.html'


def payload(names, attrs=None):
    trace='0'*31+'1'
    t=1792146508229906000
    st=[]
    duration=0
    for idx, name in enumerate(names):
        begin=t + idx*300_000_000
        end=begin + (500_000_000 if idx!=1 else 2_000_000_000)
        st.append({'span_id':f'{idx+1:016x}','name':name,'parent_span_id':None if idx==0 else f'{1:016x}', 'start_ns':begin,'end_ns':end,'status_code':0, 'attributes': (attrs or {}).get(name,{})})
    return {'trace_id':trace,'agent_id':'app-under-test','run_id':'run-live','steps':st,'edges':[{'from':st[0]['span_id'],'to':s['span_id']} for s in st[1:]]}


def set_data(page,p):
    page.evaluate('payload => setRun(adaptLive(payload),payload.trace_id,true)',served(p))


def test_real_traces_only():
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True, args=['--no-sandbox','--disable-dev-shm-usage'], **({'executable_path':shutil.which('chromium')} if shutil.which('chromium') else {}))
        page=browser.new_page(viewport={'width':1440,'height':900})
        errors=[]
        page.on('pageerror',lambda err: errors.append(str(err)))
        page.set_content(HTML.read_text(),wait_until='load')
        assert page.locator('#demoSwitch').count()==0
        assert page.locator('.journey-card').count()==0
        assert 'Waiting for telemetry' in page.locator('#journeyAside').inner_text()
        assert page.locator('#cinemaBtn').get_attribute('data-unavailable')=='true'
        assert page.locator('#journeyMain').get_by_text('See what your agent actually did.').is_visible()
        set_data(page,payload(['agent.request','model.chat','agent.response'], {'model.chat':{'gen_ai.request.model':'llama3.1:8b','gen_ai.provider.name':'ollama','gen_ai.usage.output_tokens':75}}))
        assert page.locator('.journey-card').count()==3
        all_text=page.locator('#journeyMain').inner_text().lower()
        assert 'llm inference' in all_text
        assert 'keyword search' not in all_text
        assert 'vector search' not in all_text
        assert 'web search' not in all_text
        page.locator('.journey-card').nth(1).click()
        assert '75' in page.locator('.journey-detail').inner_text()
        set_data(page,payload(['agent.request','rag.vector_search','rag.keyword_search','rag.rerank','model.chat','agent.response'],{'rag.vector_search':{'rag.store':'Chroma','rag.retrieved_count':5}, 'rag.keyword_search':{'orbit.search.corpus':'Indexed PDF chunks','orbit.search.query':'test keyword'}}))
        assert page.locator('.journey-card').count()==6
        titles=page.locator('.journey-card-title').all_inner_texts()
        assert any('Vector search' in x or 'Document retrieval' in x for x in titles)
        assert any('Keyword search' in x for x in titles)
        assert not any('Web search' in x for x in titles)
        page.locator('.journey-card').nth(2).click()
        assert 'Indexed PDF chunks' in page.locator('.journey-detail').inner_text()
        set_data(page,payload(['agent.request','tool.web_search','model.chat','agent.response'],{'tool.web_search':{'orbit.search.query':'latest news','orbit.search.provider':'ddgs'}}))
        titles=page.locator('.journey-card-title').all_inner_texts()
        assert any('Web search' in x for x in titles),titles
        assert not any('Keyword search' in x for x in titles)
        page.locator('#exploreBtn').click()
        assert page.locator('.graph-node').count()==4
        page.locator('#journeyBtn').click()
        page.locator('#cinemaBtn').click()
        assert page.locator('#stage').evaluate('(x)=>x.classList.contains("cinema")')
        page.locator('#journeyBtn').click()
        assert page.locator('#stage').evaluate('(x)=>x.classList.contains("journey-active")')
        assert not errors,errors
        browser.close()
"""Network-free collector regression tests: python -m pytest -q tests/test_smoke.py"""

import importlib.util
from pathlib import Path

from fastapi.testclient import TestClient
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.common.v1.common_pb2 import AnyValue


def test_collector_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("ORBIT_DB_PATH", str(tmp_path / "qa_only.db"))
    module_path = Path(__file__).resolve().parents[1] / "platform/server.py"
    spec = importlib.util.spec_from_file_location("orbit_qa_server", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    client = TestClient(module.app)

    assert client.get("/api/health").json()["status"] == "ok"
    assert client.get("/").status_code == 200
    assert client.get("/api/runs").json() == []
    assert client.post("/v1/traces", content=b"invalid", headers={"Content-Type": "application/x-protobuf"}).status_code == 400
    assert client.post("/v1/traces", content=b"invalid").status_code == 415

    trace_id = bytes(range(16))
    parent_id = b"abcdefg1"
    msg = ExportTraceServiceRequest()
    resource_spans = msg.resource_spans.add()
    resource_spans.resource.attributes.add(key="service.name", value=AnyValue(string_value="qa-local-agent"))
    resource_spans.resource.attributes.add(key="orbit.agent.id", value=AnyValue(string_value="qa-local-agent"))

    root = resource_spans.scope_spans.add().spans.add()
    root.trace_id = trace_id
    root.span_id = parent_id
    root.name = "application.request"
    root.start_time_unix_nano = 1_000_000_000
    root.end_time_unix_nano = 2_000_000_000

    child = resource_spans.scope_spans[0].spans.add()
    child.trace_id = trace_id
    child.span_id = b"abcdefg2"
    child.parent_span_id = parent_id
    child.name = "model.chat"
    child.start_time_unix_nano = 1_300_000_000
    child.end_time_unix_nano = 1_600_000_000
    child.attributes.add(key="gen_ai.request.model", value=AnyValue(string_value="smoke-model"))

    payload = msg.SerializeToString()
    for _ in range(2):
        result = client.post("/v1/traces", content=payload, headers={"Content-Type": "application/x-protobuf"})
        assert result.status_code == 200

    runs = client.get("/api/runs").json()
    assert len(runs) == 1 and runs[0]["step_count"] == 2
    agents = client.get("/api/agents").json()
    assert len(agents) == 1 and agents[0]["runs"] == 1
    details = client.get("/api/runs/" + trace_id.hex()).json()
    assert len(details["steps"]) == 2 and len(details["edges"]) == 1
    assert details["steps"][1]["attributes"]["gen_ai.request.model"] == "smoke-model"
    assert details["duration_ms"] == 1000
    assert client.get("/api/runs/wrong-id").status_code == 400
    assert client.get("/api/runs/" + "ff" * 16).status_code == 404
