"""Evidence-based span classification.

A span is called an LLM call only when its attributes say so. A span *name* never
establishes that. Names may suggest non-LLM kinds (retrieval, tool, ...), and those
are flagged `from_name` so the UI can show them as inferred, not recorded.
"""
import re

STUB_MODEL = 'deterministic-stub-not-an-llm'
PAYLOAD_KEYS = {
    'gen_ai.input.messages', 'gen_ai.output.messages', 'gen_ai.system_instructions',
    'input.value', 'output.value', 'orbit.user.query',
}

_OPS = {  # gen_ai.operation.name -> class
    'chat': 'llm', 'text_completion': 'llm', 'generate_content': 'llm', 'completion': 'llm',
    'embeddings': 'embedding', 'embedding': 'embedding',
    'execute_tool': 'tool', 'invoke_agent': 'agent', 'create_agent': 'agent',
}
_HINTS = {  # orbit.operation.type / openinference.span.kind -> class
    'llm': 'llm', 'model': 'llm', 'generation': 'llm', 'embedding': 'embedding', 'tool': 'tool',
    'retriever': 'retriever', 'reranker': 'reranker', 'guardrail': 'guardrail',
    'agent': 'agent', 'chain': 'step', 'router': 'router',
}
_NAME_RULES = [  # (regex, class); never produces llm
    (r'web[_ .-]?search|internet|ddgs|browse', 'search'),
    (r'keyword|bm25', 'search'),
    (r'vector|retriev|similarity|chroma|embedd', 'retriever'),
    (r'rerank|rank|context|assembl|fusi', 'reranker'),
    (r'valid|guard|policy|check', 'guardrail'),
    (r'route|decision|classif', 'router'),
    (r'tool|function', 'tool'),
    (r'response|final.output|agent.output', 'response'),
]
_GENERATE_NAME = re.compile(r'(?:^|[._ -])(generat(?:e|ion|or)?|model|llm|chat|inference|completion)(?:$|[._ -])', re.I)
_MODEL_KEYS = ('gen_ai.request.model', 'gen_ai.response.model', 'llm.model_name')


def _text(attrs, *keys):
    for k in keys:
        v = attrs.get(k)
        if v is not None and str(v).strip():
            return str(v)
    return None


def _number(attrs, *keys):
    for k in keys:
        v = attrs.get(k)
        if isinstance(v, bool):
            continue
        if isinstance(v, (int, float)) and v >= 0:
            return v
    return None


def usage_of(attrs):
    """Token counts exactly as recorded. A missing count stays None, never 0."""
    return {
        'input_tokens': _number(attrs, 'gen_ai.usage.input_tokens', 'gen_ai.usage.prompt_tokens', 'llm.token_count.prompt'),
        'output_tokens': _number(attrs, 'gen_ai.usage.output_tokens', 'gen_ai.usage.completion_tokens', 'llm.token_count.completion'),
    }


def classify(name, attrs, parent_span_id=None):
    """Return {cls, evidence, from_name, model, provider, is_mock, llm_verified}."""
    attrs = attrs or {}
    model = _text(attrs, *_MODEL_KEYS)
    provider = _text(attrs, 'gen_ai.provider.name', 'gen_ai.system', 'llm.provider')
    out = {'cls': 'span', 'evidence': 'no classifying attributes', 'from_name': False,
           'model': model, 'provider': provider, 'is_mock': False, 'llm_verified': False}

    def done(cls, evidence, from_name=False):
        out.update(cls=cls, evidence=evidence, from_name=from_name, llm_verified=(cls == 'llm'))
        return out

    if attrs.get('demo.model') == STUB_MODEL or attrs.get('orbit.model.is_stub') is True:
        out['is_mock'] = True
        return done('mock', 'demo.model / orbit.model.is_stub marks a deterministic stub')
    op = (_text(attrs, 'gen_ai.operation.name') or '').lower()
    if op in _OPS:
        return done(_OPS[op], f'gen_ai.operation.name={op}')
    hint_key = next((k for k in ('orbit.operation.type', 'openinference.span.kind', 'gen_ai.span.kind') if _text(attrs, k)), None)
    hint = (_text(attrs, hint_key) or '').lower() if hint_key else ''
    if hint in _HINTS:
        return done(_HINTS[hint], f'{hint_key}={hint}')
    if _text(attrs, 'gen_ai.tool.name', 'gen_ai.tool.call.id'):
        return done('tool', 'gen_ai.tool.* attribute present')
    if model:
        return done('llm', 'gen_ai model attribute present')
    if provider:
        return done('llm', 'gen_ai provider attribute present')
    lowered = str(name or '').lower()
    if _GENERATE_NAME.search(lowered):
        # Looks like generation but nothing proves a model ran: say so.
        return done('generation_unverified', 'name suggests generation; no model attributes recorded', True)
    for pattern, cls in _NAME_RULES:
        if re.search(pattern, lowered):
            return done(cls, 'inferred from span name', True)
    if not parent_span_id or 'request' in lowered:
        return done('request', 'root span' if not parent_span_id else 'inferred from span name', bool(parent_span_id))
    return out


def strip_payloads(attrs):
    """Used when ORBIT_DROP_PAYLOADS=1: remove prompt/response style attributes at ingest."""
    return {k: v for k, v in attrs.items()
            if k not in PAYLOAD_KEYS and not k.startswith(('gen_ai.prompt', 'gen_ai.completion'))}
