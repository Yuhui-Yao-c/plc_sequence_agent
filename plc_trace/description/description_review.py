"""Choose the wording path only after exit selection, timing and duties have been resolved."""
from collections import Counter

from plc_trace.analysis.atomic_boundaries import stable_id
from plc_trace.analysis.boundary_logic import substitute
from plc_trace.analysis.wait_conditions import operands
from plc_trace.description.dispatch_annotations import annotated_description
from plc_trace.description.named_wording import name_description
from plc_trace.description.step_semantics import neutral_title, placeholder, project, review_reason
from plc_trace.description.trace_description_report import action_text
from plc_trace.source.source_expressions import source_condition


def _packet(source, info, frame, step_only):
    state = frame['channel'], frame['start']
    direct = info.get('direct', []) or info.get('start_state_writes', [])
    return source.context.packet(
        state, None if step_only else (state[0], frame['end']),
        'start_step' if step_only else 'direct', [] if step_only else direct, [],
        info.get('linked_commands', []), info.get('start_notes', []), info.get('source_issues', []),
        writes=direct if step_only else (),
        branch=None if step_only else dict(id=frame['outlet'], status='源码出口'),
        semantic=info.get('branch_semantic'))


def _bind(info, frame, duty, trace):
    packet = info.get('description_context')
    if not packet:
        return
    # A separate copy keeps a shared STEP and all observations on their own basis.
    packet = dict(packet)
    if duty:
        packet['source_duty'] = duty
    if frame:
        packet['step_semantics'] = frame
        if frame.get('review_reason'):
            packet['required_release'] = frame['release_ref']
    route = info.get('source_fallback', {}).get('reading', {})
    if route.get('rule') == 'source_routes' and route.get('symbols'):
        # Share only the operands needed to name the decision. A sampled
        # endpoint must never select an individual arm of an unknown dispatch.
        packet['routing'] = dict(route_ref=stable_id('RT', route['routes']),
                                 symbols=route['symbols'], selectors=route['selectors'],
                                 destinations=sorted({v['to'] for v in route['routes'].values()}))
    packet['observations'] = trace
    packet['basis'] = stable_id('TB4', [packet['basis'], frame, duty, trace, packet.get('routing')])
    info.update(description_context=packet, basis=packet['basis'])


def _shared_destination(info, source, duty, start):
    """Several complete writes to one value yield a choice of guards, not a winning arm."""
    writes = info.get('start_state_writes', ())
    if (len(writes) < 2 or info.get('source_issues') or not all(w.get('guard_complete') and w.get('source_id') for w in writes)
            or len({(w['scope'], w['from'], w['to']) for w in writes}) != 1):
        return
    channel, _, _ = start.rpartition('=')
    refs = {w['source_id']:dict(to=w['to'], guard=w['guard'], source=w) for w in writes}
    tags = set()
    for w in writes:
        guard = substitute(source_condition(w['guard']), w.get('selector') or channel, w['from'])
        tags.update(operands(guard))
    if not tags or len(refs) != len(writes):
        return
    target = writes[0]['to']
    reading = dict(rule='source_routes', kind=duty.get('kind'), source=writes[0], routes=refs,
                   symbols=sorted(tags), selectors=[], basis='同一起始步多个源码写点指向相同步号，具体路径待核',
                   text=f'核对步{target}的候选放行条件')
    packet = source.context.packet((channel.casefold(), writes[0]['from']), None, 'start_step', [], [], [], [])
    info.update(description='', description_refs=[], description_source='', description_context=packet,
                wording_review=dict(original=info['description'], reason=reading['basis']),
                source_fallback=dict(reading=reading, refs=list(refs)))
    info.pop('dispatch_annotation', None)


def _prepare(info, frame, source, duty, start, step_only, trace):
    if frame:
        frame = dict(frame)
        info['step_semantics'] = frame
    description = annotated_description(info)
    title = action_text(description, start).strip()
    reason = review_reason(info, frame) if frame else ''
    if step_only and frame is None and placeholder(title):
        _shared_destination(info, source, duty, start)
    elif reason and frame.get('release_ref'):
        # The original remains auditable, but cannot bypass the review or be
        # supplied as proof of the opposite polarity by a free comment clause.
        original = action_text(info['description'], start).strip()
        frame.update(review_reason=reason, original=original)
        packet = _packet(source, info, frame, step_only)
        info.update(description='', description_source='', description_refs=[], description_context=packet)
        info.pop('dispatch_annotation', None)
        if not packet['required_actions'] and not frame.get('latch'):
            info['source_fallback'] = dict(refs=[frame['outlet']], reading=dict(
                rule='release_condition', kind=duty.get('kind'), text=frame['source_phrase'],
                basis='未确认工艺用词，按本写点的源码条件列出核对项', source=frame['source']))
    elif title and duty.get('level') == '待核' and info.get('outlet_reading'):
        # A known contact polarity is reportable even when its producer cannot
        # be proved. Keep the source reading and its original evidentiary basis.
        if info['outlet_reading'].get('rule') in ('pending_peer_level', 'retained_release'):
            info['description'] = neutral_title(title)
    elif title and duty.get('level') == '待核':
        # No individual outlet can be attributed, or a guard is incomplete.
        # Retain only the common subject, never a private branch as the observed cause.
        neutral = neutral_title(title)
        if neutral != title:
            info.update(description=neutral, description_source='A档(注释与分支条件)',
                        wording_review=dict(original=title, reason='起始步职责待核，原注只用于命名'))
            info.pop('dispatch_annotation', None)
    _bind(info, frame, duty, trace)


def prepare_descriptions(cached, source, index, evidence, starts, observations, rows, measurements):
    """Attach the same process evidence to A, B and split rows, without changing keys."""
    if not cached.get('program_analysis'):
        return
    traces = {}
    for row in (*rows, *measurements):
        key = row.get('描述ID') or row['分支ID']
        traces.setdefault(key, []).append({k:row.get(k) for k in (
            '开始标签', '结束标签', '本次状态', '发生次数', '有效计时次数', '中位数时长ms', '分支判定') if row.get(k) != ''})
    entries = {**evidence, **starts, **observations}
    names = getattr(getattr(source, 'context', None), 'names', None)
    repeated = Counter()
    for ident, info in evidence.items():
        edge = index.writes[ident]
        repeated[edge.body, edge.start, annotated_description(info)] += 1
    for key, info in entries.items():
        step_only = key in starts
        ident = key
        if step_only:
            label = key.removeprefix('STEP:')
            step = cached['step_kinds'].get(label, {})
            ids = step.get('exits', ())
            duty = step.get('duty', {})
            ident = ids[0] if len(ids) == 1 and not info.get('source_issues') and len(
                info.get('start_state_writes', ())) == 1 else None
        elif key in observations:
            candidates = info.get('semantic_candidates', ())
            ident = candidates[0] if len(candidates) == 1 else None
            duty = (info.get('description_context') or {}).get('source_duty', {})
        else:
            duty = {}
            edge = index.writes[key]
            if (repeated[edge.body, edge.start, annotated_description(info)] > 1 and
                    info.get('branch_semantic', {}).get('guard_differs')):
                info['repeated_annotation'] = True
        frame = project(cached, ident) if ident else None
        if frame:
            duty = duty or frame['duty']
        trace = traces.get(key, [])
        start = trace[0]['开始标签'] if trace else ''
        _prepare(info, frame, source, duty, start, step_only, trace)
        name_description(info, names, frame)
    for row in rows:
        row['动作描述'] = annotated_description(evidence[row['分支ID']])
