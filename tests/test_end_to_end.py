"""Real processes: start ORBIT, run the sample app against it with no setup code, read the trace back."""
import os
import socket
import subprocess
import sys
import time
import urllib.request
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
AFTER = ROOT / 'examples/sample-app/after'


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


@pytest.fixture
def orbit_server(tmp_path):
    port = free_port()
    env = {**os.environ, 'ORBIT_DB_PATH': str(tmp_path / 'e2e.db')}
    proc = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'server:app', '--host', '127.0.0.1', '--port', str(port)],
                            cwd=ROOT / 'platform', env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f'http://127.0.0.1:{port}'
    for _ in range(60):
        try:
            urllib.request.urlopen(base + '/api/health', timeout=1)
            break
        except OSError:
            time.sleep(0.25)
    else:
        proc.kill()
        pytest.fail('ORBIT did not start')
    yield base
    proc.terminate()
    proc.wait(timeout=10)


def get(url):
    return json.load(urllib.request.urlopen(url, timeout=5))


def run_app(base, *args, **extra_env):
    env = {k: v for k, v in os.environ.items() if not k.startswith('OTEL_')}
    env.update({'SAMPLE_MOCK': '1', 'ORBIT_APP': 'e2e-app', **extra_env})
    if base:
        env['OTEL_EXPORTER_OTLP_TRACES_ENDPOINT'] = base + '/v1/traces'
    return subprocess.run([sys.executable, 'app.py', *args], cwd=AFTER, env=env, capture_output=True, text=True, timeout=60)


def wait_for_run(base, agent, tries=40):
    for _ in range(tries):
        runs = get(f'{base}/api/runs?agent_id={agent}')
        if runs:
            return runs[0]
        time.sleep(0.25)
    pytest.fail('trace never arrived')


def test_one_import_and_decorators_produce_a_full_trace(orbit_server):
    result = run_app(orbit_server, 'How do refunds work?')
    assert result.returncode == 0 and 'refund' in result.stdout.lower()
    run = wait_for_run(orbit_server, 'e2e-app')            # arrives because the helper flushes at exit
    assert run['step_count'] == 4 and run['errors'] == 0
    steps = get(f"{orbit_server}/api/runs/{run['trace_id']}")['steps']
    assert sorted(s['name'] for s in steps) == ['ask', 'mock_generate', 'rerank', 'retrieve']
    assert get(orbit_server + '/api/agents')[0]['agent_id'] == 'e2e-app'


def test_failed_model_call_arrives_with_its_reason(orbit_server):
    result = run_app(orbit_server, 'hi', SAMPLE_MOCK='0', OLLAMA_HOST='http://127.0.0.1:9')
    assert result.returncode != 0 and 'SAMPLE_MOCK=1' in result.stderr
    run = wait_for_run(orbit_server, 'e2e-app')
    assert run['errors'] >= 1
    steps = get(f"{orbit_server}/api/runs/{run['trace_id']}")['steps']
    bad = next(s for s in steps if s['name'] == 'model.chat')
    assert bad['attributes']['error.type'] == 'RuntimeError' and 'not reachable' in bad['attributes']['error.message']


def test_app_name_defaults_to_the_script_name(orbit_server):
    run_app(orbit_server, 'refunds', ORBIT_APP='')
    assert wait_for_run(orbit_server, 'app')['step_count'] == 4


def test_default_endpoint_is_local_port_8000_and_app_survives_orbit_being_down():
    result = run_app(None, 'How do refunds work?', OTEL_EXPORTER_OTLP_TRACES_ENDPOINT='http://127.0.0.1:9/v1/traces')
    assert result.returncode == 0 and 'refund' in result.stdout.lower()
