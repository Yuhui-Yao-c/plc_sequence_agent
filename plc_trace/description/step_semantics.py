"""Exit-scoped facts shared by the description packet and workbook.

Read only the finalized program and observation ledgers. Nothing here supplies
a duty, a timing boundary or a runtime order to the source analysis.
"""
from collections import defaultdict
import re

from plc_trace.analysis.atomic_boundaries import stable_id
from plc_trace.analysis.boundary_logic import FALSE, TRUE, combine, negate, substitute
from plc_trace.analysis.wait_conditions import factor, operands, required, without, wire_tree
from plc_trace.description.condition_language import render
from plc_trace.description.dispatch_annotations import annotated_description
from plc_trace.description.trace_description_report import action_text
from plc_trace.source.source_expressions import source_condition


def _pick(item, *keys):
    return {k: item[k] for k in keys if k in item}


def _switch_pair(effects, row, gate):
    """Recover a request made while incomplete, even when excluded at the step write."""
    by_target = defaultdict(list)
    for e in effects:
        if (e['kind'] in ('coil_set', 'coil_reset') and e['source']['scope'] == row['source']['scope']
                and e['source'].get('network') == row['source'].get('network')):
            by_target[e['target'].casefold()].append(e)
    matches = []
    for items in by_target.values():
        if len(items) != 2:
            continue
        by_kind = {i['kind']: i for i in items}
        on, off = by_kind.get('coil_set'), by_kind.get('coil_reset')
        if (not on or not off or on['role'] != 'actuator_command'
                or any(e.get('guard_complete') is False for e in (on, off))):
            continue
        # Require a confirmed reset on this arm and exact complements under the
        # same shared enable. Merely writing the same address is insufficient.
        if not any(w['source'] == off['source'] and w['operation'] == 'coil_reset' for w in row['writes']):
            continue
        a, b = [factor(substitute(source_condition(e['guard']), row['channel'], row['start'])) for e in (on, off)]
        common = set(required(a)) & set(required(b))
        start, stop = without(a, common), without(b, common)
        if (stop in (TRUE, FALSE) or not render(start) or not render(stop)
                or negate(start).key() != stop.key() or not set(required(b)) <= set(required(gate))
                or not set(required(stop)) or stop.kind == 'or'
                or not set(operands(stop)) <= set(operands(gate))):
            continue
        matches.append(dict(target=on['target'], start=start.text(), stop=stop.text(),
                            set_source=on['source'], reset_source=off['source']))
    return matches[0] if len(matches) == 1 else None


def _writer_sites(writers):
    """Several controller comparisons can index the same physical instruction."""
    sites = {}
    for i, w in enumerate(writers):
        loc, guard = w['source'], w.get('guard') or ''
        # IEC identifiers are case insensitive. Preserve quoted literal values.
        normalized = guard if "'" in guard or '"' in guard else guard.casefold()
        key = i
        if loc.get('source_line') and loc.get('node') and w.get('guard_complete') and guard:
            key = stable_id('WS', [loc, w['operation'], w.get('level'), w.get('value'), normalized])
        if key in sites:
            site = sites[key]
            other = (w['controller'], w['step'])
            if other != (site['controller'], site['step']) and other not in site.get('also', ()):
                site.setdefault('also', []).append(other)
        else:
            sites[key] = _pick(w, 'controller', 'step', 'operation', 'value', 'level',
                               'source', 'guard', 'guard_complete')
    return list(sites.values())


def _writers(row, program):
    """Look up resolved addresses, not unqualified guard spellings or comment names."""
    out = {}
    for c in row['conditions']:
        for tag in c['operands']:
            writers = program.get('signal_writers', {}).get(tag.casefold(), ())
            if not writers or tag in out:
                continue
            relevant = [w for w in writers if w['controller'].casefold() != row['channel'].casefold()
                        or w['step'] != row['start']]
            if not relevant:
                continue
            # Shared globals can have hundreds of writes. Keep counts, and never
            # present a partial list as a unique source.
            sites = _writer_sites(relevant)
            out[tag] = dict(count=len(sites), sites=sites[:8])
    return out


def project(cached, ident):
    program = cached.get('program_analysis') or {}
    row = program.get('exits', {}).get(ident)
    if not row:
        return
    process = cached.get('process_facts', {}).get(f"{row['channel']}={row['start']}", {})
    bound = process.get('guards', {}).get(ident)
    if not bound:
        return
    gate = factor(source_condition(bound))
    checks = [c['expression'] for c in row['conditions'] if c['required'] and c['role'] == 'entry_check']
    # The complete predicate is retained alongside the focus used for wording.
    focus = without(gate, {source_condition(c).key() for c in checks})
    proof = row.get('duty_evidence') or {}
    if proof.get('producers'):
        terms = [source_condition(p['condition']) for p in proof['producers']]
        # Mention just the synchronization terms only if each one is mandatory.
        # If there is an alternative, retain the whole expression.
        if all(t.key() in required(gate) for t in terms):
            focus = combine('and', *terms)
    data = _pick(row, 'channel', 'start', 'end', 'source', 'complete', 'duty', 'phases', 'review',
                 'conditions', 'timed_inputs', 'completion_contracts', 'inspect_signals')
    data.update(schema='plc-step-semantics/v1', outlet=ident, guard=bound, condition=focus.text(),
                tree=wire_tree(focus), entry_checks=checks, writers=_writers(row, program),
                commands=[_pick(c, 'instance', 'target', 'feedback', 'enable', 'required_at_write',
                                'source_line', 'when_incomplete') for c in row['commands']],
                writes=[dict(w, write_ref=stable_id('WR', [ident, w])) if w['operation'] in ('coil_set','coil_reset')
                        else w for w in row['writes']], producers=proof.get('producers', []),
                competing=[_pick(r, 'id', 'end', 'complete', 'guard', 'same_destination') for r in (row.get('write_competition') or {}).get('rivals', ())],
                unresolved_calls=row.get('unresolved_calls', []))
    if row['complete'] and (latch := _switch_pair(process.get('effects', ()), row, gate)):
        data['latch'] = latch
        focus = gate if not set(operands(source_condition(latch['stop']))) <= set(operands(focus)) else focus
        data.update(condition=focus.text(), tree=wire_tree(focus))
    if row['complete'] and focus not in (TRUE, FALSE) and (phrase := render(focus)):
        data['release_ref'] = stable_id('RL', [ident, bound, focus.text(), data.get('latch')])
        data['source_phrase'] = '核对' + phrase
    return data


_EMPTY = re.compile(r'^(?:(?:检测)?预留|备用|保留|待定|空步|无|spare|reserved|[-?？.。]+)$', re.I)
_WAIT = re.compile(r'^\s*等(?:待|候)\s*')


def placeholder(title):
    return bool(_EMPTY.fullmatch(title.strip()))


def review_reason(info, frame):
    """Select risky wording *after* branch binding. Do not reclassify from text."""
    if info.get('outlet_reading') or info.get('source_issues') or not info.get('description'):
        return ''
    title = action_text(annotated_description(info), '=' + str(frame['start'])).strip()
    duty = frame['duty']
    if placeholder(title):
        return '原注未说明本步操作'
    if frame.get('latch'):
        return '同一机构指令有互补的置位与复位支路'
    if frame['producers']:
        return '核对独立信号来源与放行组合'
    if duty['level'] == '待核' and _WAIT.match(title):
        return '原注称等待，源码尚未证实等待职责'
    if duty['kind'] == '其它' and _WAIT.match(title):
        return '原注称等待，源码已确定为逻辑处理'
    if info.get('repeated_annotation') and not info.get('dispatch_annotation'):
        return '多个出口原注相同，核对分支差异'
    return ''


def neutral_title(text):
    """Retain a useful subject, without copying an unconfirmed wait assertion."""
    title = _WAIT.sub('', text, count=1).strip()
    return '核对' + title if title and title != text else text


def _writer_text(name, w):
    where = f"{w['controller']}={w['step']}"
    operation = {True: '置位', False: '复位', None: '写入'}.get(w.get('level'), '写入')
    loc = w['source']
    condition = w.get('guard', '') if w.get('guard_complete') else '写入条件未完全解析'
    if w.get('also'):
        selectors = [where, *(f'{key}={step}' for key, step in w['also'])]
        where = '同一写点涉及 ' + '、'.join(selectors) + '，'
    return f"{where} {operation} {name}〔XML行{loc.get('source_line', '?')}〕，条件 {condition}"


def evidence_lines(frame, phase=None):
    if not frame:
        return []
    lines = []
    action = phase in (None, '动作')
    if action:
        for c in frame['commands']:
            if c.get('feedback'):
                scope = '本步指令' if c.get('required_at_write') else '条件指令'
                lines.append(f"{scope} {c.get('instance') or c['target']}，反馈 {c['feedback']}〔XML行{c['source_line']}〕")
        if frame.get('review_reason') or frame['duty']['level'] == '待核':
            for w in frame['writes'][:6]:
                op = {'coil_set':'置位', 'coil_reset':'复位'}.get(w['operation'], '写入')
                lines.append(f"本步按条件{op} {w['target']}〔XML行{w['source']['source_line']}〕，条件 {w['guard']}")
            if len(frame['writes']) > 6:
                lines.append(f"本步共 {len(frame['writes'])} 项写入，完整记录见 program_analysis.json")
        if latch := frame.get('latch'):
            for op, condition, loc in [('置位', 'start', 'set_source'), ('复位', 'stop', 'reset_source')]:
                lines.append(f"同一步内 {latch[condition]} 时{op} {latch['target']}〔XML行{latch[loc]['source_line']}〕")
    if phase != '动作':
        for name, group in frame['writers'].items():
            for w in group['sites']:
                lines.append('关联写点 ' + _writer_text(name, w))
            if group['count'] > len(group['sites']):
                lines.append(f"{name} 共 {group['count']} 个关联写点，完整记录见 program_analysis.json")
    if phase is None and frame.get('review_reason'):
        lines.append('描述复核 ' + frame['review_reason'] + '。原注「' + frame['original'] + '」')
    if frame['competing']:
        lines.append('竞争写点 ' + '、'.join(c['id'] for c in frame['competing']) + '，静态条件不能确定本次写入顺序')
    return lines
