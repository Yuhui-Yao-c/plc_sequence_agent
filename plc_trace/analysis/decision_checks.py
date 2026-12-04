"""Source proofs for checks with distinct pass/fault paths and immediate routing choices."""
import re
from decimal import Decimal
from itertools import combinations

from plc_trace.analysis.boundary_logic import IDENT, TRUE, combine, compatible, negate, substitute
from plc_trace.analysis.branch_semantics import same_block, source_location
from plc_trace.analysis.wait_conditions import bool_test, leaves, required
from plc_trace.capture.step_discovery import fixed_path
from plc_trace.source.source_expressions import DECIMAL


def terms(expr, op):
    return expr.args if expr.kind == op else (expr,)


_SIGNS = {'lt': '<', 'gt': '>', 'le': '<=', 'ge': '>='}
_OPERAND = rf'(?:{IDENT}|(?:L?REAL#)?{DECIMAL})'
_ORDER = re.compile(rf'@condition\(\s*({_OPERAND})\s*(<=|>=|<|>)\s*({_OPERAND})\s*\)', re.I)


def ordered_test(atom):
    if atom.kind in _SIGNS:
        return str(atom.args[0]), _SIGNS[atom.kind], str(atom.args[1])
    if atom.kind == 'opaque_cmp' and (m := _ORDER.fullmatch(atom.args[0])):
        return m.groups()


def _range_pair(arm):
    """Two directed comparisons around one subject, in either operand order."""
    parts = terms(arm, 'and')
    if len(parts) != 2:
        return None
    sides = [ordered_test(part) for part in parts]
    if not all(sides):
        return None
    subjects = {v.casefold() for v in sides[0][::2] if fixed_path(v)} & {
        v.casefold() for v in sides[1][::2] if fixed_path(v)}
    if len(subjects) != 1:
        return None
    subject, = subjects
    bounds = {}
    for a, op, b in sides:
        if a.casefold() == subject:
            name, limit = a, b
            lower = op.startswith('>')
        else:
            name, limit = b, a
            lower = op.startswith('<')
        bounds['lower' if lower else 'upper'] = (limit, '=' in op)
    if len(bounds) == 2:
        return dict(subject=name, **bounds)


def range_checks(gate):
    """A disabled limit belongs only to its own parallel range arm."""
    checks = []
    for term in terms(gate, 'and'):
        if term.kind != 'or' or len(term.args) != 2:
            continue
        for within, bypass in (term.args, term.args[::-1]):
            pair = _range_pair(within)
            if not pair:
                continue
            zeros = terms(bypass, 'and')
            if len(zeros) != 2 or not all(
                    a.kind in ('eq', 'veq') and re.fullmatch(DECIMAL, str(a.args[1])) and Decimal(str(a.args[1])) == 0
                    for a in zeros):
                continue
            if {a.args[0].casefold() for a in zeros} == {pair[k][0].casefold() for k in ('lower','upper')}:
                checks.append(dict(pair, predicate=term.text(), key=term.key()))
    return checks


def fault_target(index, target, site):
    name = re.sub(r'(?<=[a-z])(?=[A-Z])|_', ' ', target)
    return (re.search(r'报警|故障|超限|警告|\b(?:alarm|fault|trip|jam|warning)\b', name, re.I)
            and not re.search(r'屏蔽|使能|复位|消警|确认按钮|指示灯|蜂鸣器|\b(?:enable|reset|mask|ack|inhibit|lamp|indicator|buzzer)\b', name, re.I))


def asserted_fault(index, site, effect):
    positive = (effect['kind'].casefold() in ('coil_set', 'coil_write')
                or str(site.get('value', '')).upper() in ('TRUE', 'BOOL#TRUE'))
    return (effect['role'] == 'signal_write' and positive and not site.get('negated')
            and site.get('coil_edge', 'none') == 'none' and fault_target(index, effect['target'], site))


def increasing(test):
    a, op, b = test
    return (a.casefold(), b.casefold()) if op.startswith('<') else (b.casefold(), a.casefold())


def dispatch_keys(index, edge, common):
    site = edge.site
    outer = index.bound(dict(site, guard=site.get('operating_guard') or 'TRUE'), edge.channel)
    enable = index.bound(dict(site, guard=site.get('selector_enable') or 'TRUE'), edge.channel)
    # Only an actual pre-selector contact, also necessary at every known
    # preceding write, may be carried across as a ladder operating condition.
    enable_keys = {k for k, atom in required(enable).items() if bool_test(atom)}
    inherited = set(common)
    state = edge.channel, edge.start
    if enable_keys - inherited and not index.index.entries.get(state):
        previous = index.index.incoming.get(state, ())
        # Competing destinations affect which write was taken. A contact
        # required by every fully wired incoming path still powered the write.
        if previous and all(e.guard_known for e in previous):
            inherited.update(set.intersection(*(set(required(index.guards[e.id])) for e in previous)))
    return set(required(outer)) | (enable_keys & inherited)


def inspection_proof(index, edge, gate, effects, common, ranges):
    """Account for each accepted boundary and its own asserted diagnostic write."""
    if edge.site.get('write_conflict') or edge.start == edge.end:
        return None
    by_term = {r['key'] for r in ranges}
    dispatch = dispatch_keys(index, edge, common)
    limits, base = [], []
    for term in terms(gate, 'and'):
        if term.key() in by_term:
            arm = next(a for a in term.args if _range_pair(a))
            limits.extend(ordered_test(p) for p in terms(arm, 'and'))
        elif test := ordered_test(term):
            limits.append(test)
        elif (term.key() in dispatch and (contact := bool_test(term))
              and contact[0].casefold() not in index.releases.timers):
            base.append(term)
        else:
            return None
    if not limits:
        return None
    state = edge.channel, edge.start
    base = combine('and', *base)
    timers = {t['signal'].casefold(): t for t, control in index.releases.watchdogs.get(state, ())
              if t['input'] and len(index.releases.timers[t['signal'].casefold()]) == 1
              and substitute(control, *state).key() == base.key()}
    writers = list(index.releases.comparison_coils.get(state, ()))
    for site, control, effect in effects:
        if effect['role'] == 'timer' and any(t['source']['source_line'] == site['source_line'] for t in timers.values()):
            continue
        if not asserted_fault(index, site, effect):
            return None
        writers.append((dict(site, command=effect['kind'], arguments=effect['target']), control))
    alarms = {}
    # A delayed fault on a single threshold is also a common process wait.
    # For a monitored inspection require explicit lower and upper tests on the same value.
    low_ends = {increasing(test)[0] for test in limits}
    high_ends = {increasing(test)[1] for test in limits}
    bounded = {name for name in low_ends & high_ends if fixed_path(name)}
    for site, control in writers:
        if (not same_block(edge.site, dict(site, program=site.get('program') or edge.site.get('program')))
                or site.get('negated') or site.get('coil_edge', 'none') != 'none'
                or site['command'].casefold() == 'coil_reset'):
            continue
        parts = terms(substitute(control, *state), 'and')
        # Remove the same operating conditions and, on the fault path alone,
        # at most one positively asserted timer output belonging to this step.
        base_keys = set(required(base))
        if not base_keys <= {p.key() for p in parts}:
            continue
        residual, monitors = [], []
        for part in parts:
            if part.key() in base_keys:
                continue
            monitor = timers.get(part.args[0].casefold()) if part.kind == 'signal' else None
            if monitor:
                monitors.append(monitor)
            else:
                residual.append(part)
        if len(residual) != 1 or len(monitors) > 1:
            continue
        failures = [ordered_test(arm) for arm in terms(residual[0], 'or')]
        if not all(failures):
            continue
        target = index.address(site['arguments'], site)
        if not fault_target(index, target, site):
            continue
        for failure in failures:
            adverse = increasing(failure)
            for limit in limits:
                if increasing(limit) != adverse[::-1] or ('=' in limit[1] and '=' in failure[1]):
                    continue
                if monitors and bounded.isdisjoint(adverse):
                    continue
                item = dict(target=target, condition=' '.join(failure), source=source_location(site))
                if monitors:
                    item['monitor'] = monitors[0]
                alarms.setdefault(limit, {})[(target, site['source_line'], site.get('offset'))] = item
    if not all(limit in alarms for limit in limits):
        return None
    details = [dict(comparison=' '.join(limit), alarms=list(writes.values())) for limit, writes in alarms.items()]
    equalities = [f'{a} = {b}' for (a, op, b), ws in alarms.items()
                  if '=' not in op and all('=' not in w['condition'] for w in ws.values())]
    return dict(comparisons=[' '.join(x) for x in limits], fault_paths=details, unchecked_equalities=equalities)


def boolean_inspection(index, edge, gate, effects, common):
    """A current boolean result has an immediate, explicitly asserted fault alternative."""
    if not effects or not edge.complete or edge.start == edge.end:
        return None
    dispatch = dispatch_keys(index, edge, common)
    parts = terms(gate, 'and')
    base = combine('and', *(p for p in parts if p.key() in dispatch))
    accepted = combine('and', *(p for p in parts if p.key() not in dispatch))
    if accepted == TRUE or not all(bool_test(a) for a in leaves(accepted)):
        return None
    failure = negate(accepted)
    expected = combine('and', base, failure)
    alarms = []
    for site, control, effect in effects:
        if (not asserted_fault(index, site, effect) or not site.get('guard_complete') or not same_block(site, edge.site)
                or substitute(control, edge.channel, edge.start).key() != expected.key()):
            return None
        alarms.append(dict(target=effect['target'], condition=failure.text(), source=source_location(site)))
    return dict(comparisons=[accepted.text()], fault_paths=[dict(comparison=accepted.text(), alarms=alarms)])


def routing_decision(index, edges, effects, common):
    """Prove exclusive and exhaustive outcomes under the same dispatch enable."""
    if effects or len(edges) < 2:
        return {}
    first = edges[0]
    state = first.channel, first.start
    if (len({e.end for e in edges}) != len(edges) or any(e.end == e.start or not e.complete for e in edges)
            or index.index.unresolved.get(state) or index.index.unresolved.get((first.channel, None))
            or any(not a.decision(b) for a, b in combinations(edges, 2))):
        return {}
    enables, predicates = [], []
    for edge in edges:
        terms_ = terms(index.guards[edge.id], 'and')
        keys = dispatch_keys(index, edge, common)
        enables.append(combine('and', *(p for p in terms_ if p.key() in keys)))
        predicates.append(combine('and', *(p for p in terms_ if p.key() not in keys)))
    if any(v.key() != enables[0].key() for v in enables) or TRUE in predicates:
        return {}
    # The bounded satisfiability checker returns possible for an unknown result.
    if not (len(edges) == 2 and negate(predicates[0]).key() == predicates[1].key()):
        if (any(not compatible(p, *state, check_remaining=True) for p in predicates)
                or compatible(negate(combine('or', *predicates)), *state, check_remaining=True)
                or any(compatible(combine('and', a, b), *state, check_remaining=True)
                       for a, b in combinations(predicates, 2))):
            return {}
    enable = '' if enables[0] == TRUE else f'在 {enables[0].text()} 使能下，'
    return {e.id: dict(basis=f'{enable}{len(edges)} 个出口互斥且覆盖全部取值。{g.text()} 时写步 {e.end}',
                       predicate=g.text(), alternatives=[w.id for w in edges if w is not e],
                       **({'alternative': edges[1-i].id} if len(edges) == 2 else {}),
                       source=source_location(e.site))
            for i, (e, g) in enumerate(zip(edges, predicates))}
