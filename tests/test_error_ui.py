import shutil
from pathlib import Path
from playwright.sync_api import sync_playwright

HTML = Path(__file__).resolve().parents[1] / 'platform/studio.html'
START = 1792146508229906000


def run_payload(error_attrs=None, status=2):
    root = '0000000000000001'
    return {'trace_id': 'e' * 32, 'agent_id': 'qa-error', 'steps': [
        {'span_id': root, 'parent_span_id': None, 'name': 'agent.request', 'attributes': {},
         'start_ns': START, 'end_ns': START + 900_000_000, 'status_code': status},
        {'span_id': '0000000000000002', 'parent_span_id': root, 'name': 'model.chat',
         'attributes': {'gen_ai.request.model': 'does-not-exist', 'gen_ai.provider.name': 'ollama', **(error_attrs or {})},
         'start_ns': START + 100_000_000, 'end_ns': START + 800_000_000, 'status_code': status}],
        'edges': [{'from': root, 'to': '0000000000000002'}]}


def open_page(p):
    opts = {'executable_path': shutil.which('chromium')} if shutil.which('chromium') else {}
    browser = p.chromium.launch(headless=True, args=['--no-sandbox', '--disable-dev-shm-usage'], **opts)
    page = browser.new_page(viewport={'width': 1440, 'height': 900})
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.set_content(HTML.read_text(), wait_until='load')
    return browser, page, errors


def test_failed_run_is_flagged_and_reason_is_visible():
    with sync_playwright() as p:
        browser, page, errors = open_page(p)
        page.evaluate('(v)=>setRun(adaptLive(v),v.trace_id,true)',
                      run_payload({'error.type': 'NotFoundError', 'error.message': 'model "does-not-exist" not found'}))
        assert page.locator('#modeBadge').inner_text() == 'ERRORS RECORDED · 2'
        assert 'err' in page.locator('#modeBadge').get_attribute('class')
        page.locator('.journey-card').nth(1).click()
        text = page.locator('body').inner_text()
        assert 'not found' in text
        assert not errors, errors
        browser.close()


def test_successful_run_is_not_flagged():
    with sync_playwright() as p:
        browser, page, errors = open_page(p)
        page.evaluate('(v)=>setRun(adaptLive(v),v.trace_id,true)', run_payload(status=0))
        assert page.locator('#modeBadge').inner_text() == 'OBSERVED TRACE'
        assert 'err' not in (page.locator('#modeBadge').get_attribute('class') or '')
        assert not errors, errors
        browser.close()
