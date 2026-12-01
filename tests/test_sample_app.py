"""The sample app behaves identically with and without ORBIT, and the diff stays tiny."""
import importlib.util
import sys
from pathlib import Path

import pytest

SAMPLE = Path(__file__).resolve().parents[1] / 'examples/sample-app'
QUESTIONS = ['How do refunds work?', 'Can I cancel my annual plan?', 'When are invoices sent?', 'zzz qqq', '']


def load(variant):
    d = SAMPLE / variant
    sys.path.insert(0, str(d))
    try:
        sys.modules.pop('orbit_telemetry', None)
        spec = importlib.util.spec_from_file_location(f'sample_{variant}', d / 'app.py')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path.remove(str(d))


@pytest.fixture(autouse=True)
def mock_mode(monkeypatch):
    monkeypatch.setenv('SAMPLE_MOCK', '1')


def test_answers_are_identical_with_and_without_orbit():
    before, after = load('before'), load('after')
    for q in QUESTIONS:
        assert before.ask(q) == after.ask(q), q


def test_observed_run_has_the_expected_steps(spans):
    load('after').ask('How do refunds work?')
    names = [s.name for s in spans.get_finished_spans()]
    assert sorted(names) == ['ask', 'mock_generate', 'rerank', 'retrieve']
    mock = next(s for s in spans.get_finished_spans() if s.name == 'mock_generate')
    assert mock.attributes['demo.model'] == 'deterministic-stub-not-an-llm'


def test_unreachable_ollama_is_a_clear_recorded_error(monkeypatch, spans):
    monkeypatch.delenv('SAMPLE_MOCK')
    monkeypatch.setenv('OLLAMA_HOST', 'http://127.0.0.1:9')
    for variant in ('before', 'after'):
        with pytest.raises(RuntimeError, match='SAMPLE_MOCK=1'):
            load(variant).ask('How do refunds work?')
    failed = next(s for s in spans.get_finished_spans() if s.name == 'model.chat')
    assert failed.attributes['error.type'] == 'RuntimeError'


def test_integration_stays_small():
    """The point of the sample: adding ORBIT is a handful of lines."""
    before = (SAMPLE / 'before/app.py').read_text().splitlines()
    after = (SAMPLE / 'after/app.py').read_text().splitlines()
    added = [l for l in after if l not in before]
    assert len(added) <= 8, added
    assert [l for l in before if l not in after] == []   # nothing of the original was changed


def test_sample_copy_of_helper_matches_the_original():
    original = (SAMPLE.parent / 'orbit_telemetry.py').read_text()
    assert (SAMPLE / 'after/orbit_telemetry.py').read_text() == original
