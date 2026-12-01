"""Pure functions over stored spans: enrichment, run summaries, diagnostics, comparison, analytics.

No database or HTTP in here, so everything is unit-testable. Unknown stays unknown:
a missing token count, price or duration is None, never 0.
"""
import json
import logging
import math
import os
import time
from collections import defaultdict

from classify import classify, usage_of

log = logging.getLogger('orbit')
NS_PER_MS = 1_000_000


def load_pricing():
    """Explicit pricing only: ORBIT_PRICING_FILE = {"currency": "USD", "models": {"id": {"input_per_million": x, "output_per_million": y}}}.
    Returns (config, error). A broken file is reported, never silently ignored."""
    path = os.getenv('ORBIT_PRICING_FILE')
    if not path:
        return {'models': {}, 'currency': None}, None
    try:
        with open(path) as handle:
            data = json.load(handle)
        models = data['models']
        for name, price in models.items():
            float(price['input_per_million']), float(price['output_per_million'])
        return {'models': models, 'currency': data.get('currency', 'USD')}, None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        message = f'ORBIT_PRICING_FILE unusable: {type(exc).__name__}: {exc}'
        log.warning(message)
        return {'models': {}, 'currency': None}, message


def _cost(cls, model, usage, pricing):
    price = pricing['models'].get(model) if model else None
    if cls != 'llm' or not price or usage['input_tokens'] is None or usage['output_tokens'] is None:
        return None
    return (usage['input_tokens'] * float(price['input_per_million'])
            + usage['output_tokens'] * float(price['output_per_million'])) / 1_000_000


def _error_of(row, attrs, events):
    if row['status_code'] != 2:
        return None
    exc = next((e['attributes'] for e in events if e['name'] == 'exception'), {})
    return {
        'type': attrs.get('error.type') or exc.get('exception.type') or None,
        'message': attrs.get('error.message') or exc.get('exception.message') or row.get('status_message') or None,
    }


def enrich(rows, pricing):
    """Rows (dicts from SQL) -> span dicts with classification, usage, cost, hierarchy and self time."""
    ids = {r['span_id'] for r in rows}
    spans = {}
    for row in rows:
        attrs = json.loads(row['attrs_json'])
        events = json.loads(row.get('events_json') or '[]')
        start, end = row['start_ns'], row['end_ns']
        incomplete = start <= 0 or end <= 0 or end < start
        cls = classify(row['name'], attrs, row['parent_span_id'])
        usage = usage_of(attrs)
        spans[row['span_id']] = {
            **{k: row[k] for k in ('trace_id', 'span_id', 'parent_span_id', 'agent_id', 'name',
                                   'start_ns', 'end_ns', 'status_code')},
            'attributes': attrs, 'events': events, 'status_message': row.get('status_message'),
            'session_id': row.get('session_id'),
            'incomplete': incomplete,
            'duration_ms': 0.0 if incomplete else round((end - start) / NS_PER_MS, 4),
            'classification': cls, 'usage': usage,
            'cost': _cost(cls['cls'], cls['model'], usage, pricing),
            'error': _error_of(row, attrs, events),
            'parent_missing': bool(row['parent_span_id']) and row['parent_span_id'] not in ids,
        }
    children = defaultdict(list)
    roots = []
    for span in spans.values():
        parent = span['parent_span_id']
        if parent and parent in spans and parent != span['span_id']:
            children[parent].append(span)
        else:
            roots.append(span)
    key = lambda s: (s['start_ns'], -s['end_ns'], s['span_id'])
    order = 0
    seen = set()

    def walk(span, depth):
        nonlocal order
        if span['span_id'] in seen:
            return
        seen.add(span['span_id'])
        span['depth'], span['order'] = depth, order
        order += 1
        kids = sorted(children[span['span_id']], key=key)
        span['child_count'] = len(kids)
        covered = _covered_ms([k for k in kids if not k['incomplete']], span)
        span['self_ms'] = None if span['incomplete'] else round(max(0.0, span['duration_ms'] - covered), 4)
        for kid in kids:
            walk(kid, depth + 1)

    for root in sorted(roots, key=key):
        walk(root, 0)
    for span in spans.values():  # parent cycles are unreachable from any root
        if span['span_id'] not in seen:
            span['cycle'] = True
            walk(span, 0)
    return [spans[r['span_id']] for r in rows]


def _covered_ms(kids, parent):
    intervals = sorted((max(k['start_ns'], parent['start_ns']), min(k['end_ns'], parent['end_ns'])) for k in kids)
    total, cursor = 0, None
    for lo, hi in intervals:
        if hi <= lo:
            continue
        lo = lo if cursor is None else max(lo, cursor)
        if hi > lo:
            total += hi - lo
            cursor = hi
    return total / NS_PER_MS


def run_bounds(spans):
    """(start_ns, end_ns) over complete spans only; (None, None) when nothing is complete."""
    done = [s for s in spans if not s['incomplete']]
    if not done:
        return None, None
    return min(s['start_ns'] for s in done), max(s['end_ns'] for s in done)


def summarize(spans, pricing_currency=None):
    start, end = run_bounds(spans)
    llm = [s for s in spans if s['classification']['cls'] == 'llm']
    counted = [s for s in spans if s['usage']['input_tokens'] is not None or s['usage']['output_tokens'] is not None]
    priced = [s['cost'] for s in llm if s['cost'] is not None]

    def total(field):
        known = [s['usage'][field] for s in spans if s['usage'][field] is not None]
        return sum(known) if known else None

    roots = [s for s in spans if s.get('depth') == 0]
    return {
        'trace_id': spans[0]['trace_id'], 'agent_id': spans[0]['agent_id'],
        'root_name': (min(roots, key=lambda s: (s['start_ns'], s['span_id'])) if roots else spans[0])['name'],
        'session_id': next((s['session_id'] for s in spans if s['session_id']), None),
        'started_ns': start, 'finished_ns': end,
        'duration_ms': None if start is None else round((end - start) / NS_PER_MS, 4),
        'step_count': len(spans),
        'errors': sum(1 for s in spans if s['status_code'] == 2),
        'status': 'error' if any(s['status_code'] == 2 for s in spans) else 'ok',
        'models': sorted({s['classification']['model'] for s in llm if s['classification']['model']}),
        'classes': sorted({s['classification']['cls'] for s in spans}),
        'input_tokens': total('input_tokens'), 'output_tokens': total('output_tokens'),
        'llm_calls': len(llm), 'llm_calls_with_usage': sum(1 for s in llm if s in counted),
        'cost': sum(priced) if priced else None,
        'cost_currency': pricing_currency if priced else None,
        'llm_calls_priced': len(priced),
    }


def diagnostics(spans, summary):
    """Findings that each cite the spans that support them. Nothing here is a guess about cause."""
    out = []
    for s in spans:
        if s['status_code'] == 2:
            err = s['error'] or {}
            out.append({'kind': 'error', 'severity': 'error', 'span_id': s['span_id'],
                        'text': f"'{s['name']}' reported an error"
                                + (f" ({err['type']})" if err.get('type') else '')
                                + (f": {err['message']}" if err.get('message') else ' (no message recorded)')})
        for e in s['events']:
            if e['name'] == 'exception' and s['status_code'] != 2:
                out.append({'kind': 'exception_event', 'severity': 'warning', 'span_id': s['span_id'],
                            'text': f"'{s['name']}' recorded an exception event but its status is not error: "
                                    f"{e['attributes'].get('exception.type') or 'unknown type'}"})
        if s['classification']['cls'] == 'generation_unverified':
            out.append({'kind': 'unverified_generation', 'severity': 'info', 'span_id': s['span_id'],
                        'text': f"'{s['name']}' looks like generation but records no model attributes; ORBIT cannot confirm an LLM call."})
        if s['incomplete']:
            out.append({'kind': 'incomplete_span', 'severity': 'warning', 'span_id': s['span_id'],
                        'text': f"'{s['name']}' has no valid end time (never ended, or timestamps are invalid)."})
        if s['parent_missing']:
            out.append({'kind': 'missing_parent', 'severity': 'warning', 'span_id': s['span_id'],
                        'text': f"'{s['name']}' points to a parent span that was not received."})
    total = summary['duration_ms']
    timed = [s for s in spans if s['self_ms'] is not None]
    if total and timed:
        top = max(timed, key=lambda s: s['self_ms'])
        share = top['self_ms'] / total * 100
        if share >= 30:
            out.append({'kind': 'bottleneck', 'severity': 'info', 'span_id': top['span_id'],
                        'text': f"'{top['name']}' spent {top['self_ms']:.1f} ms in its own time (excluding child spans), "
                                f"{share:.0f}% of the {total:.1f} ms run."})
    roots = [s for s in spans if s.get('depth') == 0]
    if len(roots) > 1:
        out.append({'kind': 'multiple_roots', 'severity': 'info', 'span_id': None,
                    'text': f'{len(roots)} spans have no parent in this trace; parts of the hierarchy may be missing.'})
    return out


def percentile(values, q):
    """Nearest-rank percentile. None for an empty list."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q / 100 * len(ordered)) - 1)]


def _signatures(spans):
    """Stable key per span: path of names from the root plus the n-th occurrence among same-named siblings."""
    by_id = {s['span_id']: s for s in spans}
    kids = defaultdict(list)
    for s in sorted(spans, key=lambda s: (s['start_ns'], -s['end_ns'], s['span_id'])):
        kids[s['parent_span_id'] if s['parent_span_id'] in by_id else None].append(s)
    sigs = {}

    def walk(parent_id, prefix):
        seen = defaultdict(int)
        for s in kids[parent_id]:
            if s['span_id'] in sigs:
                continue
            n = seen[s['name']]
            seen[s['name']] += 1
            sigs[s['span_id']] = f"{prefix}/{s['name']}#{n}"
            walk(s['span_id'], sigs[s['span_id']])

    walk(None, '')
    return sigs


def _side(s):
    if s is None:
        return None
    c = s['classification']
    return {'span_id': s['span_id'], 'duration_ms': None if s['incomplete'] else s['duration_ms'],
            'status': 'error' if s['status_code'] == 2 else 'ok', 'cls': c['cls'], 'model': c['model'],
            'input_tokens': s['usage']['input_tokens'], 'output_tokens': s['usage']['output_tokens'],
            'cost': s['cost'], 'error': s['error']}


def _delta(a, b):
    return None if a is None or b is None else round(b - a, 4)


def align_runs(spans_a, spans_b, sum_a, sum_b):
    """Align two runs by hierarchical signature. Unmatched spans are reported, not forced into a pair."""
    sa, sb = _signatures(spans_a), _signatures(spans_b)
    ia = {sa[s['span_id']]: s for s in spans_a}
    ib = {sb[s['span_id']]: s for s in spans_b}
    order = sorted(spans_a, key=lambda s: s.get('order', 0))
    keys = [sa[s['span_id']] for s in order] + [sb[s['span_id']] for s in sorted(spans_b, key=lambda s: s.get('order', 0))
                                                if sb[s['span_id']] not in ia]
    rows = []
    for key in keys:
        a, b = _side(ia.get(key)), _side(ib.get(key))
        changes = []
        if a and b:
            if a['status'] != b['status']:
                changes.append(f"status {a['status']} -> {b['status']}")
            if a['model'] != b['model']:
                changes.append(f"model {a['model'] or 'none'} -> {b['model'] or 'none'}")
            if a['cls'] != b['cls']:
                changes.append(f"type {a['cls']} -> {b['cls']}")
            for f in ('input_tokens', 'output_tokens'):
                if a[f] != b[f] and (a[f] is not None or b[f] is not None):
                    changes.append(f"{f.replace('_', ' ')} {a[f] if a[f] is not None else 'unknown'} -> {b[f] if b[f] is not None else 'unknown'}")
        d = _delta(a and a['duration_ms'], b and b['duration_ms'])
        pct = None if d is None or not a['duration_ms'] else round(d / a['duration_ms'] * 100, 1)
        rows.append({'path': key, 'name': (ia.get(key) or ib.get(key))['name'],
                     'depth': (ia.get(key) or ib.get(key)).get('depth', 0),
                     'match': 'both' if a and b else ('only_a' if a else 'only_b'),
                     'a': a, 'b': b, 'delta_ms': d, 'delta_pct': pct, 'changes': changes})
    both = [r for r in rows if r['match'] == 'both']
    return {
        'a': sum_a, 'b': sum_b,
        'totals': {
            'duration_delta_ms': _delta(sum_a['duration_ms'], sum_b['duration_ms']),
            'error_delta': sum_b['errors'] - sum_a['errors'],
            'matched': len(both), 'only_a': sum(r['match'] == 'only_a' for r in rows),
            'only_b': sum(r['match'] == 'only_b' for r in rows),
            'changed': sum(1 for r in both if r['changes']),
        },
        'rows': rows,
    }


def day_bucket(ns):
    return time.strftime('%Y-%m-%d', time.gmtime(ns / 1e9))


def analytics(runs, spans_by_trace, pricing):
    """runs: list of summaries. Aggregates only what was recorded."""
    done = [r for r in runs if r['duration_ms'] is not None]
    durations = [r['duration_ms'] for r in done]

    def lat(values):
        return {'n': len(values), 'p50_ms': percentile(values, 50), 'p95_ms': percentile(values, 95),
                'min_ms': min(values) if values else None, 'max_ms': max(values) if values else None}

    def rate(rs):
        return round(1 - sum(r['status'] == 'error' for r in rs) / len(rs), 4) if rs else None

    agents = defaultdict(list)
    days = defaultdict(list)
    for r in runs:
        agents[r['agent_id']].append(r)
        if r['started_ns']:
            days[day_bucket(r['started_ns'])].append(r)
    models = {}
    llm_calls = with_tokens = 0
    for runs_spans in spans_by_trace.values():
        for s in runs_spans:
            c = s['classification']
            if c['cls'] != 'llm':
                continue
            llm_calls += 1
            m = models.setdefault((c['provider'], c['model']), {
                'provider': c['provider'], 'model': c['model'], 'calls': 0, 'errors': 0, 'calls_with_usage': 0,
                'input_tokens': None, 'output_tokens': None, 'cost': None, 'calls_priced': 0, 'durations': []})
            m['calls'] += 1
            m['errors'] += s['status_code'] == 2
            if not s['incomplete']:
                m['durations'].append(s['duration_ms'])
            if s['usage']['input_tokens'] is not None and s['usage']['output_tokens'] is not None:
                m['calls_with_usage'] += 1
                with_tokens += 1
            for f in ('input_tokens', 'output_tokens'):
                if s['usage'][f] is not None:
                    m[f] = (m[f] or 0) + s['usage'][f]
            if s['cost'] is not None:
                m['cost'] = (m['cost'] or 0) + s['cost']
                m['calls_priced'] += 1
    by_model = []
    for m in models.values():
        d = m.pop('durations')
        m.update(p50_ms=percentile(d, 50), p95_ms=percentile(d, 95))
        by_model.append(m)
    return {
        'totals': {'runs': len(runs), 'failed': sum(r['status'] == 'error' for r in runs), 'success_rate': rate(runs)},
        'latency': lat(durations),
        'by_agent': [{'agent_id': a, 'runs': len(rs), 'failed': sum(r['status'] == 'error' for r in rs),
                      'success_rate': rate(rs), **lat([r['duration_ms'] for r in rs if r['duration_ms'] is not None])}
                     for a, rs in sorted(agents.items())],
        'by_model': sorted(by_model, key=lambda m: -m['calls']),
        'trend': [{'day': d, 'runs': len(rs), 'failed': sum(r['status'] == 'error' for r in rs),
                   'p50_ms': percentile([r['duration_ms'] for r in rs if r['duration_ms'] is not None], 50)}
                  for d, rs in sorted(days.items())],
        'coverage': {'llm_calls': llm_calls, 'llm_calls_with_usage': with_tokens,
                     'pricing_configured': bool(pricing['models']), 'currency': pricing['currency']},
    }
