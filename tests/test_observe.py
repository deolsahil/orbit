"""The @observe keyword: every form, nesting, errors, async, and the things it must refuse."""
import asyncio
import sys
from pathlib import Path

import pytest
from opentelemetry.trace import StatusCode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'examples'))
import orbit_telemetry as orbit  # noqa: E402


def by_name(spans):
    return {s.name: s for s in spans.get_finished_spans()}


def test_bare_decorator_names_the_span_after_the_function(spans):
    @orbit.observe
    def retrieve(q):
        return [q]
    assert retrieve('x') == ['x'] and retrieve.__name__ == 'retrieve'
    assert [s.name for s in spans.get_finished_spans()] == ['retrieve']


def test_custom_name_positional_and_keyword(spans):
    @orbit.observe('rag.retrieve')
    def a(): ...

    @orbit.observe(name='rag.rerank')
    def b(): ...
    a(), b()
    assert set(by_name(spans)) == {'rag.retrieve', 'rag.rerank'}


def test_model_keyword_makes_an_llm_span(spans):
    @orbit.observe(model='llama3.1:8b', provider='ollama')
    def chat():
        orbit.usage(12, 34)
    chat()
    a = by_name(spans)['model.chat'].attributes
    assert a['gen_ai.request.model'] == 'llama3.1:8b' and a['gen_ai.provider.name'] == 'ollama'
    assert a['gen_ai.operation.name'] == 'chat'
    assert a['gen_ai.usage.input_tokens'] == 12 and a['gen_ai.usage.output_tokens'] == 34


def test_model_without_provider_and_usage_with_none(spans):
    @orbit.observe(model='m')
    def chat():
        orbit.usage(None, 5)
    chat()
    a = by_name(spans)['model.chat'].attributes
    assert 'gen_ai.provider.name' not in a and 'gen_ai.usage.input_tokens' not in a
    assert a['gen_ai.usage.output_tokens'] == 5


def test_mock_keyword_labels_a_stub(spans):
    @orbit.observe(mock=True)
    def fake():
        return 'x'
    fake()
    a = by_name(spans)['fake'].attributes
    assert a['demo.model'] == 'deterministic-stub-not-an-llm' and 'gen_ai.request.model' not in a


def test_calls_nest_automatically(spans):
    @orbit.observe
    def inner(): ...

    @orbit.observe
    def outer():
        inner()
        inner()
    outer()
    s = by_name(spans)
    kids = [x for x in spans.get_finished_spans() if x.name == 'inner']
    assert len(kids) == 2 and all(k.parent.span_id == s['outer'].context.span_id for k in kids)
    assert s['outer'].parent is None


def test_failure_is_recorded_and_reraised(spans, monkeypatch):
    monkeypatch.delenv('ORBIT_CAPTURE_ERROR_MESSAGES', raising=False)

    @orbit.observe(model='m')
    def boom():
        raise ConnectionError('refused ' + 'x' * 400)
    with pytest.raises(ConnectionError):
        boom()
    s = by_name(spans)['model.chat']
    assert s.status.status_code == StatusCode.ERROR
    assert s.attributes['error.type'] == 'ConnectionError' and len(s.attributes['error.message']) == 200


def test_error_message_capture_can_be_turned_off(spans, monkeypatch):
    monkeypatch.setenv('ORBIT_CAPTURE_ERROR_MESSAGES', '0')

    @orbit.observe
    def boom():
        raise ValueError('my private prompt')
    with pytest.raises(ValueError):
        boom()
    a = by_name(spans)['boom'].attributes
    assert a['error.type'] == 'ValueError' and 'error.message' not in a


def test_async_functions_are_observed_and_nest(spans):
    @orbit.observe
    async def child():
        return 1

    @orbit.observe(model='m')
    async def parent():
        return await child()
    assert asyncio.run(parent()) == 1
    s = by_name(spans)
    assert s['child'].parent.span_id == s['model.chat'].context.span_id


def test_async_failure_is_recorded(spans):
    @orbit.observe
    async def boom():
        raise KeyError('k')
    with pytest.raises(KeyError):
        asyncio.run(boom())
    assert by_name(spans)['boom'].attributes['error.type'] == 'KeyError'


def test_generators_are_refused_with_a_clear_message():
    with pytest.raises(TypeError, match='generators'):
        @orbit.observe
        def gen():
            yield 1


def test_arguments_and_return_values_are_untouched_and_not_recorded(spans):
    @orbit.observe
    def f(a, b=2, *, c=3):
        return (a, b, c)
    assert f(1, c=9) == (1, 2, 9)
    attrs = by_name(spans)['f'].attributes
    assert not any('1' == str(v) or '9' == str(v) for v in attrs.values())  # payloads are never captured


def test_operation_block_form_still_works(spans):
    with orbit.operation('step') as span:
        span.set_attribute('k', 'v')
    assert by_name(spans)['step'].attributes['k'] == 'v'
