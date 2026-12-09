"""Prove a necessary field-input delay at a specific source write.

An independent timer can already have elapsed when a step is selected. Its
preset is a property of the signal path, never a duration of that step.
"""
import re

from plc_trace.analysis.boundary_logic import TRUE, compatible, negate, symbol
from plc_trace.analysis.phase_releases import positive_preset
from plc_trace.analysis.wait_conditions import bind, bool_test, leaves, operands, replace_atoms, required
from plc_trace.capture.plcopen_tasks import _milliseconds
from plc_trace.capture.step_discovery import fixed_path
from plc_trace.source.source_expressions import source_condition


def _physical(index, raw, name, site):
    if index.operand_type(name, site) != 'BOOL':
        return
    mappings = index.actuators.program.mappings.get(name.casefold(), ())
    if mappings:
        if len(mappings) == 1 and mappings[0][0] == 'input':
            return dict(signal=name, mapping_line=mappings[0][1])
        return
    node, decls = index.plcopen_types.resolve(raw, site['program'])
    if node is not None and len(decls) == 1:
        var = decls[0][1]
        if re.fullmatch(r'%IX?\d+(?:\.\d+)?', var.get('address', ''), re.I):
            return dict(signal=name, mapping_line=var.sourceline, address=var.get('address'))


def _unique(storage, path, site, ordinal, kind):
    accesses = storage.accesses(path)
    return (len(accesses) == 1 and accesses[0]['kind'] == kind
            and accesses[0].get('fragment') == site['fragment'] and accesses[0].get('ordinal') == ordinal)


def _producer(index, storage, signal, site, op, ordinal, declared):
    ports = op.ports()
    if (set(ports) - {'in','pt','q','et'} or any(ports.get(k, ('',))[0] != ':=' for k in ('in','pt'))
            or 'et' in ports and ports['et'][0] != '=>'):
        return
    resolve = lambda name: index.address(symbol(name), site)
    instance = resolve(op.target)
    preset = ports['pt'][1]
    expression = source_condition(ports['in'][1])
    condition = bind(expression, resolve)
    gaps = set()
    physical = []
    for atom in required(expression).values():
        test = bool_test(atom)
        if test and fixed_path(test[0]):
            name = resolve(test[0])
            pin = _physical(index, test[0], name, site)
            if pin:
                physical.append(dict(pin, level=test[1]))
                if storage.accesses(name):
                    gaps.add('field_input_write')
    if not physical:
        gaps.add('no_necessary_field_input')
    if (any(a.kind not in ('eq','ne','lt','gt','le','ge') and not bool_test(a) for a in leaves(condition))
            or any(not fixed_path(n) or not index.operand_type(n, site) for n in operands(condition))):
        gaps.add('unresolved_input_expression')
    delay = _milliseconds(preset) if positive_preset(preset) else None
    if delay is None:
        gaps.add('unknown_or_zero_preset')
    if not _unique(storage, signal, site, ordinal, 'call_argument'):
        gaps.add('other_output_access')
    if not _unique(storage, instance, site, ordinal, 'invocation'):
        gaps.add('other_instance_access')
    if index.operand_type(signal, site) != 'BOOL':
        gaps.add('unknown_output_type')
    _, declarations = index.plcopen_types.resolve(ports['q'][1], site['program'])
    if (any(var.get('address') for _, var in declarations)
            or index.actuators.program.mappings.get(signal.casefold())):
        gaps.add('mapped_output_storage')
    if op.guard != TRUE:
        gaps.add('conditional_timer')
    calls = []
    if site['unit'] == 'action':
        calls = storage.action_calls.get((site['program'], site['scope'].split('::')[-1].casefold()), [])
        if len(calls) != 1 or not calls[0]['unconditional']:
            gaps.add('action_enable_unverified')
    elif site['unit'] != 'program':
        gaps.add('unknown_owner')
    return dict(instance=instance, timer_type='TON', declaration_line=declared, line=op.line,
                scope=site['scope'], program=site['program'], indices=op.loops, action_calls=calls,
                enable=op.guard.text(), input=condition.text(), field_inputs=physical, preset=preset,
                preset_ms=delay, gaps=sorted(gaps))


def timed_inputs(index, edge, roles):
    storage = index.retained.storage
    if not storage.output_calls:
        return []
    result = []
    gate = index.guards[edge.id]
    by_condition = {a.text():a for a in leaves(gate)}
    for role in roles:
        atom = by_condition[role['condition']]
        contact = bool_test(atom)
        if not contact:
            continue
        signal, level = contact
        for event in storage.output_calls.get(signal.casefold(), ()):
            fact = _producer(index, storage, signal, *event)
            if not fact:
                continue
            order = index.actuators.program.order_between(fact, edge.site)
            gaps = set(fact['gaps'])
            if any(len(order[k]) != 1 or not order[k][0]['period_ms'] for k in ('producer','consumer')):
                gaps.add('no_unique_cyclic_schedule')
            if not role['required']:
                gaps.add('optional_contact')
                if edge.guard_known:
                    residual = replace_atoms(gate, {atom.key():False, negate(atom).key():True})
                    if compatible(residual, edge.channel, edge.start, check_remaining=True):
                        fact['without_contact'] = residual.text()
            if not level:
                gaps.add('negative_contact')
            if role['at_known_entry']:
                gaps.add('already_checked')
            if not edge.guard_known or not compatible(index.guards[edge.id], edge.channel, edge.start,
                                                       check_remaining=True):
                gaps.add('unknown_or_infeasible_guard')
            if index.operand_type(signal, edge.site) != 'BOOL':
                gaps.add('unknown_observation_type')
            result.append(dict(fact, signal=signal, level=level, order=order, gaps=sorted(gaps),
                               status='necessary_delay' if not gaps else 'candidate'))
    return result


def timed_release(report):
    """An outlet may require Q even when a different write could win this scan."""
    if (report['classification'] != 'review' or report.get('reading') or report.get('decision')
            or report.get('phase_plan', {}).get('phases') or report['compatible_effects']
            or report.get('retained_signals') or not report['guard_complete']):
        return
    proven = [p for p in report.get('timed_inputs', ()) if p['status'] == 'necessary_delay']
    if not proven:
        return
    evidence = '、'.join(f"{p['signal']}（TON 预置 {p['preset_ms']:g} ms）" for p in proven)
    return dict(rule='timed_field_release', kind='等待', source=report['source'], timed_inputs=proven,
                basis=f'本出口要求现场输入通过定时确认 {evidence}。预置时间不计作步时长',
                text='等待输入稳定确认 ' + evidence,
                related_lines=sorted({n for p in proven for n in (p['line'],p['declaration_line'],
                                     *(pin['mapping_line'] for pin in p['field_inputs']))}))
