"""Trace explorer, compare, analytics and history dialogs in a real browser against a real ORBIT process.

Seeded with synthetic OTLP (no model provider is called). The stage, mode switch and cards are not
touched by these features, so the existing UI tests keep covering them.
"""
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import httpx
import pytest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.common.v1.common_pb2 import AnyValue
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
T0 = int(time.time() * 1e9) - 60 * 10**9
LLM = {'gen_ai.operation.name': 'chat', 'gen_ai.provider.name': 'ollama'}


def tid(n):
    return f'{n:032x}'


def post(base, spans, agent='shop-bot'):
    msg = ExportTraceServiceRequest()
    rs = msg.resource_spans.add()
    rs.resource.attributes.add(key='service.name', value=AnyValue(string_value=agent))
    ss = rs.scope_spans.add()
    for d in spans:
        s = ss.spans.add()
        s.trace_id = d['trace'].to_bytes(16, 'big')
        s.span_id = d['span'].to_bytes(8, 'big')
        if d.get('parent'):
            s.parent_span_id = d['parent'].to_bytes(8, 'big')
        s.name = d['name']
        s.start_time_unix_nano = T0 + int(d.get('start', 0) * 1e6) + d['trace'] * 10**9
        s.end_time_unix_nano = s.start_time_unix_nano + int(d['dur'] * 1e6)
        s.status.code = d.get('status', 0)
        for k, v in d.get('attrs', {}).items():
            s.attributes.add(key=k, value=AnyValue(int_value=v) if isinstance(v, int) else AnyValue(string_value=v))
        for ev in d.get('events', []):
            e = s.events.add()
            e.name = ev['name']
            e.time_unix_nano = s.start_time_unix_nano + 1_000_000
            for k, v in ev['attrs'].items():
                e.attributes.add(key=k, value=AnyValue(string_value=v))
    assert httpx.post(base + '/v1/traces', content=msg.SerializeToString(),
                      headers={'Content-Type': 'application/x-protobuf'}).status_code == 200


def seed(url):
    # Run 1: healthy. Run 2: slower, different model, one extra step, one failure with an exception event.
    post(url, [
        {'trace': 1, 'span': 1, 'name': 'ask', 'dur': 100, 'attrs': {'session.id': 'chat-7'}},
        {'trace': 1, 'span': 2, 'parent': 1, 'name': 'rag.retrieve', 'start': 1, 'dur': 20},
        {'trace': 1, 'span': 3, 'parent': 1, 'name': 'model.chat', 'start': 22, 'dur': 60,
         'attrs': {**LLM, 'gen_ai.request.model': 'llama3.1:8b', 'gen_ai.usage.input_tokens': 120, 'gen_ai.usage.output_tokens': 40}},
        {'trace': 1, 'span': 4, 'parent': 1, 'name': 'rag.generate', 'start': 83, 'dur': 5,
         'attrs': {'demo.model': 'deterministic-stub-not-an-llm'}},
        {'trace': 1, 'span': 5, 'parent': 1, 'name': 'model.chat', 'start': 89, 'dur': 4},  # name only: must NOT be an LLM
    ])
    post(url, [
        {'trace': 2, 'span': 1, 'name': 'ask', 'dur': 180, 'status': 2, 'attrs': {'session.id': 'chat-7'}},
        {'trace': 2, 'span': 2, 'parent': 1, 'name': 'rag.retrieve', 'start': 1, 'dur': 10},
        {'trace': 2, 'span': 3, 'parent': 1, 'name': 'model.chat', 'start': 12, 'dur': 150, 'status': 2,
         'attrs': {**LLM, 'gen_ai.request.model': 'qwen3:8b'},
         'events': [{'name': 'exception', 'attrs': {'exception.type': 'TimeoutError', 'exception.message': 'model took too long'}}]},
        {'trace': 2, 'span': 4, 'parent': 1, 'name': 'validate', 'start': 163, 'dur': 8},
    ])


@pytest.fixture(scope='module')
def base(tmp_path_factory):
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
    price = tmp_path_factory.mktemp('p') / 'pricing.json'
    price.write_text('{"currency":"USD","models":{"llama3.1:8b":{"input_per_million":2,"output_per_million":10}}}')
    env = {**os.environ, 'ORBIT_DB_PATH': str(tmp_path_factory.mktemp('ui') / 'ui.db'), 'ORBIT_PRICING_FILE': str(price)}
    proc = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'server:app', '--host', '127.0.0.1', '--port', str(port)],
                            cwd=ROOT / 'platform', env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f'http://127.0.0.1:{port}'
    for _ in range(60):
        try:
            urllib.request.urlopen(url + '/api/health', timeout=1)
            break
        except OSError:
            time.sleep(0.25)
    else:
        proc.kill()
        pytest.fail('ORBIT did not start')
    seed(url)
    yield url
    proc.terminate()
    proc.wait(timeout=10)


@pytest.fixture
def page(base):
    with sync_playwright() as p:
        opts = {'executable_path': shutil.which('chromium')} if shutil.which('chromium') else {}
        browser = p.chromium.launch(headless=True, args=['--no-sandbox', '--disable-dev-shm-usage'], **opts)
        pg = browser.new_page(viewport={'width': 1440, 'height': 900})
        pg.errors = []
        pg.on('pageerror', lambda e: pg.errors.append(str(e)))
        pg.goto(f'{base}/?trace={tid(1)}')
        pg.wait_for_selector('.journey-card')
        yield pg
        assert not pg.errors, pg.errors
        browser.close()


def explore(page, trace=1):
    page.evaluate(f'openLive("{tid(trace)}")')
    page.wait_for_function(f'state.key==="{tid(trace)}"')
    page.locator('#evidenceBtn').click()
    page.wait_for_selector('.ex-row')


def test_stage_and_mode_switch_are_unchanged(page):
    assert page.locator('.stage-top .switch button').all_inner_texts() == ['Journey', 'Map', '▶ Cinema']
    assert page.locator('.journey-card').count() == 5


def test_journey_labels_follow_evidence_not_names(page):
    titles = ' | '.join(page.locator('.journey-card-title').all_inner_texts())
    assert titles.count('LLM inference') == 1                       # only the span with model attributes
    assert titles.count('Mock generation (not an LLM)') == 1
    assert titles.count('Generation step (model unverified)') == 1  # the name-only model.chat


def test_explorer_hierarchy_and_honest_labels(page):
    explore(page)
    assert page.locator('.ex-row').count() == 5
    rows = page.locator('.ex-row').all_inner_texts()
    assert len([r for r in rows if 'LLM call' in r]) == 1
    assert sum('Mock (not an LLM)' in r for r in rows) == 1
    assert sum('Generation (unverified)' in r for r in rows) == 1
    assert any('Retrieval ~' in r for r in rows)                    # name-inferred types are marked
    assert page.locator('.ex-diag').filter(has_text='records no model attributes').count() == 1
    chips = page.locator('.chips').first.inner_text().replace('\n', ' ')
    assert 'Tokens 120 in' in chips and 'Cost 0.00' in chips        # priced from the pricing file


def test_explorer_collapse_filter_and_navigation(page):
    explore(page)
    page.locator('.ex-row').first.locator('[data-caret]').click()
    assert page.locator('.ex-row').count() == 1
    page.locator('#exAll').click()
    assert page.locator('.ex-row').count() == 5
    page.locator('#exQ').fill('retrieve')
    assert page.locator('.ex-row').count() == 1
    page.locator('#exQ').fill('')
    page.locator('.ex-row').filter(has_text='rag.retrieve').click()
    page.locator('#exSide button', has_text='Parent: ask').click()
    assert 'ask' in page.locator('#exSide h3').inner_text()
    assert 'Nothing captured' in page.locator('#exSide').inner_text()


def test_explorer_error_run_shows_reason_and_events(page):
    explore(page, 2)
    side = page.locator('#exSide').inner_text()
    assert 'model took too long' in side and 'TimeoutError' in side   # auto-selects the span that holds the reason
    page.locator('#exErr').check()
    assert page.locator('.ex-row').count() == 2
    page.locator('.ex-diag.error').first.click()
    assert 'ask' in page.locator('#exSide h3').inner_text()


def test_history_filters(page):
    page.locator('#historyBtn').click()
    page.wait_for_selector('.hist-row')
    assert page.locator('.hist-row').count() == 2
    page.select_option('#hSt', 'error')
    page.wait_for_function('document.querySelectorAll(".hist-row").length===1')
    assert tid(2)[:8] in page.locator('.hist-row').inner_text()
    page.select_option('#hSt', '')
    page.fill('#hS', 'nope')
    page.wait_for_function('document.querySelectorAll(".hist-row").length===0')
    page.fill('#hS', 'chat-7')
    page.wait_for_function('document.querySelectorAll(".hist-row").length===2')


def test_compare_two_real_runs(page):
    page.locator('#historyBtn').click()
    page.locator('#histTabs [data-tab=compare]').click()
    page.select_option('#cmpA', tid(1))
    page.select_option('#cmpB', tid(2))
    page.locator('#cmpGo').click()
    page.wait_for_selector('.tbl tbody tr')
    text = page.locator('.pn-scroll').inner_text()
    assert 'Only in A' in text and 'Only in B' in text
    assert 'model llama3.1:8b -> qwen3:8b' in text and 'status ok -> error' in text
    assert page.locator('tr.only-a').count() >= 1 and page.locator('tr.only-b').count() == 1


def test_compare_shortcut_from_run_list(page):
    page.locator('#historyBtn').click()
    page.wait_for_selector('.hist-row')
    page.locator('[data-cmp]').first.click()
    page.wait_for_selector('#cmpA')


def test_analytics_unknown_stays_unknown_and_cost_from_pricing(page):
    page.locator('#historyBtn').click()
    page.locator('#histTabs [data-tab=analytics]').click()
    page.wait_for_selector('.cards')
    text = page.locator('.pn-scroll').inner_text().lower()
    assert 'runs\n2' in text and 'failed\n1' in text and 'success rate\n50' in text
    assert 'llama3.1:8b' in text and 'qwen3:8b' in text
    assert '1 of 2 llm calls reported token counts' in text
    assert 'uses your orbit_pricing_file' in text
    assert 'unknown' in text                                          # qwen3 has no price and no tokens
