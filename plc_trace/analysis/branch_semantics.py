"""Source-only comparison of sibling writes, command enables and release conditions."""
from collections import defaultdict
import re

from plc_trace.analysis.boundary_logic import Expr, TRUE, combine, compatible, substitute
from plc_trace.analysis.feedback_successor import implies_at
from plc_trace.analysis.wait_conditions import bool_test, factor, leaves, operands, required
from plc_trace.analysis.step_phases import without
from plc_trace.source.source_expressions import source_condition


def source_location(site):
    return {k: site[k] for k in ('scope', 'program', 'network', 'source_line', 'node', 'st_line', 'offset', 'binding') if k in site}


def position(site):
    return (int(site.get('source_line') or 0), int(site.get('offset', -1)))


def same_block(a, b):
    if not all((a.get(k) or '') == (b.get(k) or '') for k in ('scope', 'program', 'network', 'binding')):
        return False
    # PLCopen LD records use -1 for the absent ST offset.
    a_st, b_st = (position(site)[1] >= 0 for site in (a, b))
    if a_st or b_st:
        return (a_st and b_st and a['source_line'] == b['source_line']
                and (not a.get('body') or not b.get('body') or a['body'] == b['body']))
    return bool(a.get('network') or a.get('node'))


def symbol_reading(index, name, site):
    """Use a unique declaration of the exact member. A parent comment cannot name an array cell."""
    program = site.get('program') or site['scope'].partition('::')[0]
    prefix = program + '.'
    local = name[len(prefix):] if name.casefold().startswith(prefix.casefold()) else name
    sites = [v for v in index.scan.channel_declarations(name)
             if v.get('path','').casefold() == name.casefold() and v.get('text','').strip()]
    elements = [v for v in sites if v['kind'] == 'element']
    sites = elements or ([v for v in sites if v['kind'] == 'declaration'] if '[' not in local.split('.')[-1] else [])
    docs = {v['text'].strip() for v in sites if v.get('text', '').strip()}
    label = next(iter(docs)) if len(docs) == 1 else ''
    if label in ('', '完成', '使能', '反馈', '到位', '报警', 'Done', 'Finish') or len(label) > 34 or '\n' in label or not any(c.isalpha() for c in label):
        return {'text': local, 'symbol': name}
    return {'text': label, 'symbol': name, 'declaration_line': next(v['line'] for v in sites if v.get('text','').strip() == label)}


ENUM_ENTRY = re.compile(r'(?<![.0-9A-Za-z_])([+-]?\d+)\s*[=＝]\s*')


def comparison_text(expr, reading):
    name, value = expr.args
    label = reading['text']
    expression = expr.text()
    entries = list(ENUM_ENTRY.finditer(label))
    if not entries:
        return expression.replace(name, label, 1)
    # A variable comment can contain a complete numeric legend. Keep the
    # addressed variable and quote only an unambiguous entry for this value.
    strip_chars = '　 ,，:：;；、'
    subject = label[:entries[0].start()].strip(strip_chars) or name
    result = expression.replace(name, subject, 1)
    labels = {label[m.end():n].strip(strip_chars) for m,n in zip(entries, [m.start() for m in entries[1:]] + [len(label)])
              if m[1] == str(value)}
    if expr.kind in ('eq', 'ne', 'veq', 'vne') and len(labels) == 1:
        meaning = labels.pop()
        if 0 < len(meaning) <= 20:
            result += '（' + meaning + '）'
    return result


def condition_text(expr, readings):
    """Compact PLC predicates with parentheses preserved across nested AND/OR."""
    if expr.kind in ('and', 'or'):
        parts = []
        for arg in expr.args:
            text = condition_text(arg, readings)
            if not text:
                return ''
            parts.append('（' + text + '）' if arg.kind in ('and', 'or') and arg.kind != expr.kind else text)
        return ('且' if expr.kind == 'and' else '或').join(parts)
    if test := bool_test(expr):
        name, positive = test
        if name not in readings:
            return ''
        label = readings[name]['text']
        if ENUM_ENTRY.search(label):
            return comparison_text(Expr('eq', (name, int(positive))), readings[name])
        return label if positive else label + '未置位'
    if expr.kind in ('eq', 'ne', 'lt', 'le', 'gt', 'ge', 'veq', 'vne'):
        actual = expr.args[0]
        return comparison_text(expr, readings[actual])
    return ''


def display_condition(index, edge, expression):
    atoms = list(leaves(expression))
    if not 1 <= len(atoms) <= 5 or any(a.kind in ('opaque_cmp', 'xor') for a in atoms):
        return '', {}
    names = {n: symbol_reading(index, n, edge.site) for n in operands(expression)}
    labels = [v['text'] for v in names.values()]
    for name, reading in names.items():
        if labels.count(reading['text']) > 1:
            reading['text'] = name
    text = condition_text(expression, names)
    return (text, names) if len(text) <= 100 else ('', {})


def condition_summary(index, state, exit_, residual, siblings):
    display, names = display_condition(index, exit_.write, residual)
    if display:
        return display, names, False
    # For a long condition, quote a necessary literal only if it demonstrably
    # excludes a sibling. The complete expression remains available for replay.
    candidates = []
    for atom in required(residual).values():
        text, symbols = display_condition(index, exit_.write, atom)
        if not text:
            continue
        excluded = sum(not compatible(combine('and', other.condition, atom), *state, check_remaining=True)
                       for other in siblings if other is not exit_)
        if excluded:
            candidates.append((excluded, text, symbols))
    if candidates:
        _, text, symbols = min(candidates, key=lambda c: (-c[0], len(c[1]), c[1]))
        return text, symbols, True
    return '', {}, False


def _command_relations(index, state, edges):
    """Compare controls at a local program point. Preserve indeterminate participation."""
    channel, step = state
    effects = index.effects[state]
    bound_calls = {(c['source']['scope'], c['call'].casefold(), position(c['source'])) for e in edges
                   for c in e.report.get('phase_plan', {}).get('commands', ())}
    result = defaultdict(list)
    for site, control, effect in effects:
        if effect['role'] != 'actuator_command' and (site['scope'], site['kind'].casefold(), position(site)) not in bound_calls:
            continue
        enable = factor(substitute(control, index.channels[channel], step))
        enable_names = {n.casefold() for n in operands(enable)}
        for e in edges:
            writer = e.write.site
            if not same_block(site, writer):
                continue
            relation = 'unknown'
            # A variable can change between two program points, including through an
            # intervening call. Do not identify an earlier action using its later value.
            low, high = sorted((position(site), position(writer)))
            def may_change_enable(other, data):
                if data['role'] in ('actuator_command', 'source_call'):
                    return True
                targets = [other['target'], *index.contracts.possible_writes(other)]
                return any(_overlaps(index.address(target, other).casefold(), name)
                           for target in targets for name in enable_names)

            changed = any(same_block(other, site) and low < position(other) < high and may_change_enable(other, data)
                          for other, _, data in effects if other is not site)
            if (e.report['guard_complete'] and site.get('guard_complete') and not changed
                    and position(site) < position(writer) and not any(a.kind == 'opaque_cmp' for a in leaves(enable))):
                if not compatible(combine('and', e.condition, enable), channel, step, check_remaining=True):
                    relation = 'bypassed'
                else:
                    relation = 'enabled' if implies_at(e.condition, enable, channel, step) else 'conditional'
            result[e.write.id].append(dict(instruction=site['kind'], target=site['target'],
                                            source=source_location(site), enable=enable.text(), relation=relation,
                                            instance=site.get('phase_output','').rpartition('.')[0],
                                            position=site.get('phase_target', '')))
    return result


def _overlaps(a, b):
    return a == b or any(x.startswith(y + sep) for x, y in ((a,b),(b,a)) for sep in ('.','['))


def compare_exits(index, state, step):
    """Return a proof record per concrete write, including siblings outside the Trace."""
    groups = defaultdict(list)
    for e in step.exits:
        groups[e.write.body].append(e)
    result = {}
    for edges in groups.values():
        if len(edges) < 2:
            continue
        commands = _command_relations(index, state, edges)
        valid = [e for e in edges if (e.report['guard_complete'] or e.write.site.get('phase_timer_guard'))
                 and compatible(e.condition, *state, check_remaining=True)]
        if len(valid) < 2:
            continue
        shared = set.intersection(*(set(required(e.condition)) for e in valid))
        for e in valid:
            gate, edge = e.condition, e.write
            residual = without(factor(gate), shared)
            display, names, partial = condition_summary(index, state, e, residual, valid)
            timers = []
            for atom in leaves(gate):
                test = bool_test(atom)
                if not test or not test[1]:
                    continue
                found = index.releases.timers.get(test[0].casefold(), ())
                if len(found) == 1 and found[0]['input']:
                    timers.append((atom, found[0]))
            timer_required = bool(timers) and implies_at(gate, combine('or', *(a for a, _ in timers)), *state)
            plan = e.report.get('phase_plan', {})
            done = plan.get('done', '')
            if not done or not implies_at(gate, source_condition(done), *state):
                done = ''
            result[edge.id] = dict(channel=edge.channel, step=edge.start, to=edge.end, source=source_location(edge.site),
                guard=gate.text(), difference=residual.text(), display=display, partial_display=partial, symbols=names,
                commands=commands[edge.id], completion=done, timers=[t for _, t in timers] if timer_required else [],
                competing=bool(edge.site.get('write_conflict')))
        # Distinguish a timer release only when another concrete outlet releases differently.
        known = [result[e.write.id] for e in valid]
        by_preset = defaultdict(list)
        for e, profile in zip(valid, known):
            if len(profile['timers']) == 1:
                timer, = profile['timers']
                by_preset[e.write.end, timer['preset']].append((e, profile, timer))
        for group in by_preset.values():
            if len(group) < 2:
                continue
            inputs = [factor(source_condition(t['input'] or 'TRUE')) for _, _, t in group]
            common_input = set.intersection(*(set(required(g)) for g in inputs))
            for (e, profile, timer), g in zip(group, inputs):
                distinct = without(g, common_input)
                text, _ = display_condition(index, e.write, distinct) if distinct != TRUE else ('', {})
                profile['timer_qualifier'] = text or timer['signal']
        participation = {tuple((c['instruction'], c['target'], c['relation']) for c in v['commands']) for v in known}
        titles = [e.report.get('comment', '').strip() for e in valid]
        for v, title in zip(known, titles):
            v['shared_title'] = bool(title) and titles.count(title) > 1
            v['has_timer_alternative'] = any(b['timers'] for b in known)
            v['single_call'] = len({(c['instruction'],c['target'],position(c['source'])) for item in known for c in item['commands']}) == 1
            v['command_differs'] = len(participation) > 1 and bool(v['commands'])
            v['timer_differs'] = bool(v['timers']) and any(not b['timers'] for b in known)
            v['guard_differs'] = any(v['difference'] != b['difference'] for b in known)
    return result


def audit_writes(source_writes, profiles, evidence):
    """Account for all concrete multi-exit starts, including writes absent from this delivery."""
    from plc_trace.trace.action_branches import Write

    groups = defaultdict(dict)
    for name, start, end, site in source_writes:
        edge = Write(name, start, end, site)
        groups[edge.channel, start][edge.id] = edge
    rows = {}
    for edges in groups.values():
        if len(edges) < 2:
            continue
        for ident, edge in edges.items():
            profile = profiles.get(ident)
            fact = evidence.get(ident, {})
            note = fact.get('dispatch_annotation', {})
            if note.get('mode') in ('exit', 'branch', 'condition'):
                status = '已有分支描述'
            elif not profile:
                status = '缺少同一作用域内可比较的完整出口'
            elif not (profile['guard_differs'] or profile['command_differs'] or profile['timer_differs']):
                status = '未证实写点有不同工艺职责'
            elif ident not in evidence:
                status = '源码有差异，本次未收录'
            elif not fact.get('description'):
                status = '分支事实供B档核对'
            else:
                status = '放行或指令差异详见证据，工艺表述待核'
            rows[ident] = dict(channel=edge.channel, step=edge.start, to=edge.end, source=source_location(edge.site),
                               status=status, in_delivery=ident in evidence, guard=edge.site['guard'], facts=profile,
                               reading=note)
    return rows
