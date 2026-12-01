import shutil
from pathlib import Path
from playwright.sync_api import sync_playwright

from conftest import served

HTML=Path(__file__).resolve().parents[1]/'platform/studio.html'

def make_payload(name,attrs):
    start=1792146508229906000
    root='0000000000000001'
    return {'trace_id':'f'*32,'agent_id':'qa-stub','steps':[
        {'span_id':root,'parent_span_id':None,'name':'agent.request','attributes':{},'start_ns':start,'end_ns':start+1_000_000_000,'status_code':0},
        {'span_id':'0000000000000002','parent_span_id':root,'name':name,'attributes':attrs,'start_ns':start+200_000_000,'end_ns':start+900_000_000,'status_code':0}],
        'edges':[{'from':root,'to':'0000000000000002'}]}

def test_stub_is_not_llm_and_real_model_is():
    with sync_playwright() as p:
        opts = {'executable_path':shutil.which('chromium')} if shutil.which('chromium') else {}
        browser=p.chromium.launch(headless=True,args=['--no-sandbox','--disable-dev-shm-usage'],**opts)
        page=browser.new_page(viewport={'width':1440,'height':900})
        errors=[]
        page.on('pageerror',lambda e: errors.append(str(e)))
        page.set_content(HTML.read_text(),wait_until='load')
        page.evaluate('(v)=>setRun(adaptLive(v),v.trace_id,true)',served(make_payload('rag.generate',{'demo.model':'deterministic-stub-not-an-llm','gen_ai.operation.name':'generate_content'})))
        text=page.locator('#journeyMain').inner_text().lower()
        assert 'mock generation (not an llm)' in text, text
        assert 'LLM inference' not in page.locator('.journey-card-title').all_inner_texts()
        page.evaluate('(v)=>setRun(adaptLive(v),v.trace_id,true)',served(make_payload('rag.generate',{})))
        text=page.locator('#journeyMain').inner_text().lower()
        assert 'generation step (model unverified)' in text, text
        assert 'LLM inference' not in page.locator('.journey-card-title').all_inner_texts()
        page.evaluate('(v)=>setRun(adaptLive(v),v.trace_id,true)',served(make_payload('model.chat',{'gen_ai.request.model':'llama3.1:8b','gen_ai.provider.name':'ollama'})))
        assert 'LLM inference' in page.locator('#journeyMain').inner_text()
        assert not errors, errors
        browser.close()
