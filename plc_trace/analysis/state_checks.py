"""Explain a grouped consistency check without assigning time to it.

A computed Boolean can be sampled, overwritten, or become true later. Even a
separate monitor fed by its inverse cannot determine the production duty.
"""
import re

from plc_trace.analysis.boundary_logic import combine, negate, substitute
from plc_trace.analysis.branch_semantics import source_location
from plc_trace.analysis.structural_releases import shared_dispatch_keys
from plc_trace.analysis.wait_conditions import bool_test, without
from plc_trace.capture.step_discovery import fixed_path
from plc_trace.source.source_expressions import source_condition


def groups(gate):
    """A conjunction of fixed members from one record family, or a bypass."""
    for term in gate.args if gate.kind == 'and' else (gate,):
        if term.kind != 'or' or len(term.args) != 2:
            continue
        for bypass, arm in (term.args, term.args[::-1]):
            if not bool_test(bypass) or arm.kind != 'and' or len(arm.args) < 2:
                continue
            records = {}
            family = None
            for contact in arm.args:
                if contact.kind != 'signal' or not fixed_path(contact.args[0]):
                    break
                name = contact.args[0]
                match = re.fullmatch(r'(.+)\[(\d+)\](\.\w+)', name.casefold())
                if not match or family not in (None, (match[1], match[3])) or int(match[2]) in records:
                    break
                family = match[1], match[3]
                records[int(match[2])] = name
            else:
                yield term, bypass, records


def _consistency(condition, prefix):
    """(state=k AND NOT bit) OR (state<>k AND (bit OR override))."""
    if condition.kind != 'or' or len(condition.args) != 2:
        return
    for empty, occupied in (condition.args, condition.args[::-1]):
        if not all(arm.kind == 'and' and len(arm.args) == 2 for arm in (empty, occupied)):
            continue
        eq = next((c for c in empty.args if c.kind == 'eq'), None)
        negative = next((c for c in empty.args if bool_test(c) and not bool_test(c)[1]), None)
        if not eq or not negative:
            continue
        value, bit = eq.args[0], bool_test(negative)[0]
        if not all(s.casefold().startswith(prefix) and fixed_path(s) for s in (value, bit)):
            continue
        terms = [t for t in occupied.args if t.key() != negate(eq).key()]
        if len(terms) != 1:
            continue
        signals = terms[0].args if terms[0].kind == 'or' else terms
        if not all(bool_test(s) for s in signals) or negate(negative).key() not in {s.key() for s in signals}:
            continue
        return dict(state=value, expected=eq.args[1], bit=bit,
                    overrides=[s.text() for s in signals if s.key() != negate(negative).key()])


def _definition(storage, name):
    # Attribute just this local definition. Aggregate copies / FB calls can
    # still change the record, so never promote it to the exclusive producer.
    key = name.casefold()
    writes = [w for w in storage.accesses(key) if w['target'].casefold() == key]
    if len(writes) != 2 or any(w['kind'] != 'assignment' for w in writes):
        return
    values = {w['value'].upper().removeprefix('BOOL#'): w for w in writes}
    if values.keys() != {'TRUE', 'FALSE'}:
        return
    yes, no = values['TRUE'], values['FALSE']
    if yes['fragment'] != no['fragment'] or yes['fragment'] in storage.unbound_fragments:
        return
    guard = source_condition(yes['guard'])
    if negate(guard).key() != source_condition(no['guard']).key():
        return
    pair = _consistency(guard, key.rsplit('.', 1)[0] + '.')
    if pair:
        return dict(pair, member=name, condition=yes['guard'], lines=[yes['line'], no['line']],
                    fragment=yes['fragment'])


def record_check(index, edge, gate, effects, common):
    if not edge.complete or edge.site.get('binding') or len(effects) != 1:
        return
    site, control, effect = effects[0]
    if effect['kind'] != 'coil_set' or effect['role'] != 'signal_write' or not site.get('guard_complete'):
        return
    skip = common | shared_dispatch_keys(index, edge, common)
    test = without(gate, skip)
    enabled = without(substitute(control, edge.channel, edge.start), skip)
    storage = index.retained.storage
    for term, bypass, records in groups(test):
        if test.key() != term.key() or enabled.key() != negate(bypass).key():
            continue
        checks = []
        reference = None
        for number, name in sorted(records.items()):
            check = _definition(storage, name)
            if not check:
                break
            shape = (check['fragment'], check['state'].rsplit('.', 1)[1].casefold(),
                     check['bit'].rsplit('.', 1)[1].casefold(), check['expected'])
            if reference is not None and reference != shape:
                break
            reference = shape
            monitor = combine('and', source_condition(effect['target']), negate(source_condition(name)))
            check['monitors'] = storage.monitors.get(monitor.key(), [])
            checks.append(check)
        else:
            nums = sorted(records)
            label = (f'{nums[0]}～{nums[-1]}' if nums[-1]-nums[0]+1 == len(nums)
                     else '、'.join(map(str, nums)))
            lines = {site['source_line'], *(n for c in checks for n in c['lines'])}
            lines.update(m['coil_line'] for c in checks for m in c['monitors'])
            basis = '源码逐项比对记录值和状态位。各项均通过或旁路成立时写步'
            if all(c['monitors'] for c in checks):
                basis += '。本步置位信号与各项未通过条件另接监视支路，监视输出未直接串入写步条件'
            return dict(rule='record_consistency', kind=None, source=source_location(edge.site),
                        text=f'核对第{label}条记录的数值与状态位是否一致（含旁路）',
                        basis=basis, checks=checks, bypass=bypass.text(), enable=effect['target'],
                        related_lines=sorted(lines), exclusive_producer_proven=False)
