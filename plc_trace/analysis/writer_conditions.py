"""Compare local command enables without assuming scan order or retained values."""
from itertools import combinations, product, islice

from plc_trace.analysis.wait_conditions import leaves, operands
from plc_trace.capture.step_discovery import fixed_path
from plc_trace.source.ir.exits import local_cases
from plc_trace.source.source_expressions import source_condition


def _relation(left, right):
    guards = []
    for site in (left, right):
        if site.get('kind') not in (None, 'assignment', 'set', 'reset'):
            return dict(status='unknown', reason='unresolved_write')
        if (not site.get('guard') or not site.get('guard_complete', True)
                or '__source_predicate_' in site['guard']):
            return dict(status='unknown', reason='incomplete_guard')
        gate = source_condition(site['guard'])
        if any(not fixed_path(name) for atom in leaves(gate) for name in operands(atom)):
            return dict(status='unknown', reason='dynamic_reference')
        guards.append(gate)
    cases = local_cases(guards[0], [guards[1]])
    if cases['status'] != 'local_only':
        return dict(status='unknown', reason=cases['status'])
    for case in cases['witnesses']:
        if case['active']:
            return dict(status='possible_overlap', witness=case['values'])
    return dict(status='disjoint_conditions')


def writer_conditions(writers, incoming, others, limit=128):
    """Indices refer to this request's original lists. A witness is one valuation only."""
    groups = (('incoming', incoming), ('other_accesses', others))
    total = len(writers) * (len(writers) - 1) // 2 + len(writers) * (len(incoming) + len(others))

    def pairs():
        for key, records in groups:
            for i, j in product(range(len(writers)), range(len(records))):
                yield i, key, j, records[j]
        for i, j in combinations(range(len(writers)), 2):
            yield i, 'sequence_writers', j, writers[j]

    checked = [dict(sequence=i, against=key, index=j, **_relation(writers[i], other))
               for i, key, j, other in islice(pairs(), limit)]
    return dict(comparisons=checked, unchecked=total-len(checked), runtime_order='unverified')
