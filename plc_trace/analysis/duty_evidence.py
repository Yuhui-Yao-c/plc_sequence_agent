"""Positive source evidence for a previously unassigned exit. No text or timing inputs."""
import re

from plc_trace.analysis.boundary_logic import FALSE, TRUE, combine, compatible, integer
from plc_trace.analysis.branch_semantics import source_location
from plc_trace.analysis.decision_checks import dispatch_keys
from plc_trace.analysis.operator_routes import only_step_moves, selector_enable
from plc_trace.analysis.step_duty import Duty, provisional
from plc_trace.analysis.structural_releases import peer_change
from plc_trace.analysis.wait_conditions import bool_test, factor, leaves, operands, required, without
from plc_trace.capture.step_discovery import fixed_path
from plc_trace.source.ir.exits import local_cases
from plc_trace.source.source_expressions import source_condition


def _must_use(expr, keys):
    """Sufficient proof that every successful AND/OR path uses a supported literal."""
    if expr.key() in keys:
        return True
    if expr.kind == 'and':
        return any(_must_use(term, keys) for term in expr.args)
    if expr.kind == 'or':
        return all(_must_use(term, keys) for term in expr.args)
    return False


def other_work_possible(index, edge, gate):
    """Keep an unresolved operation unless its own guard excludes this outlet."""
    at = edge.channel, edge.start
    if (edge.channel, None) in index.other_step_work:
        return True
    if at not in index.other_step_work:
        return False
    guards = index.work_guards.get(at)
    if not guards:
        return True
    for program, condition in guards:
        # Do not identify same-spelled locals across routines or instances. Only
        # fully resolved shared operands can disprove a possible overlap here.
        roots = {re.split(r'[.\[]', n, 1)[0].casefold() for n in operands(condition)}
        shadowed = index.units.get(program, ('', ()))[1]
        if (program != edge.site.get('program') or edge.site.get('binding') or
                not roots.issubset(index.globals) or not roots.isdisjoint(shadowed)):
            return True
        if compatible(combine('and', gate, condition), edge.channel, edge.start, check_remaining=True):
            return True
    return False


def _producer(index, edge, atom):
    test = bool_test(atom)
    if test:
        name, value = test
        def supplies(w):
            return w['level'] is value
    elif atom.kind == 'eq' and type(atom.args[1]) is int:
        name, value = atom.args
        def supplies(w):
            return w['level'] is None and integer(str(w.get('value'))) == value
    else:
        return
    if not fixed_path(name):
        return
    key = name.casefold()
    writes = index.writers.get(key, ())
    if any(w['controller'].casefold() == edge.channel and w['step'] == edge.start for w in writes):
        return
    trail = index.releases.provenance(name)
    if trail:
        return dict(condition=atom.text(), origin='field_input', mapping=trail)
    peers = [w for w in writes if supplies(w) and w.get('guard') != 'FALSE'
             and w['controller'].casefold() in index.independent_cursors and w['controller'].casefold() != edge.channel]
    def sites(items):
        return [dict(channel=w['controller'], step=w['step'], source=w['source'],
                     guard_complete=w['guard_complete']) for w in items]
    if complete := [w for w in peers if w['guard_complete']]:
        return dict(condition=atom.text(), origin='peer_write', writers=sites(complete))
    if peers and test:
        # An incomplete producer guard alone cannot supply a candidate. A paired,
        # opposite-level request at a direct predecessor identifies the exchange.
        predecessors = {p.start for p in index.index.incoming.get((edge.channel, edge.start), ())
                        if p.body == edge.body and p.guard_known}
        issued = [w for w in writes if w['controller'].casefold() == edge.channel and
                  w['step'] in predecessors and w['level'] is (not value) and w.get('guard') != 'FALSE']
        if issued:
            return dict(condition=atom.text(), origin='paired_peer_candidate', writers=sites(peers), requests=sites(issued))


def source_responsibility(index, edge, gate, common, report):
    """Return a duty and its checkable proof, or leave the exit unassigned."""
    effects = report['compatible_effects']
    if (not report['guard_complete'] or gate == FALSE or edge.start == edge.end
            or any(e['role'] not in ('signal_write',) for e in effects)
            or other_work_possible(index, edge, gate)):
        return
    dispatch = dispatch_keys(index, edge, common)
    residual = factor(without(gate, dispatch))
    if residual == TRUE:
        return
    needed = required(residual)
    inputs = {}
    for atom in leaves(residual):
        key = atom.key()
        if key in inputs or key in common:
            continue
        producer = _producer(index, edge, atom)
        if producer:
            inputs[key] = producer
            if key in needed and not effects and bool_test(atom) and producer['origin'] == 'peer_write':
                before = index.index.incoming.get((edge.channel, edge.start), ())
                change = peer_change(index, edge, atom, before)
                if change and change['exclusive_writers']:
                    return (Duty('等待', '前驱写步时要求相反电平，本出口必需对端改位 ' + atom.text(),
                                 rule='opposite_at_entry'),
                            dict(rule='opposite_at_entry', outlet=edge.id, change=change))
    if inputs and _must_use(residual, inputs):
        # Optional alternative writers or an already valid input preclude a certain wait.
        tags = '、'.join(sorted(v['condition'] for v in inputs.values()))
        review = ('前驱请求与对端应答的写点已定位，写入使能尚未完整解析'
                  if any(v['origin'] == 'paired_peer_candidate' for v in inputs.values())
                  else '前驱未证明该条件必经改位')
        return (provisional('此出口的每条放行路径都读取已定位来源的信号 ' + tags,
                            kind='等待', rule='independent_release_candidate').with_review(review),
                dict(rule='independent_release_candidate', outlet=edge.id, condition=residual.text(),
                     producers=list(inputs.values())))
    return None


def complementary_bypass(index, exits):
    """A condition skips one bound motion. The skipped arm has no other operation."""
    if len(exits) != 2:
        return
    for normal, bypass in (exits, exits[::-1]):
        a, b = normal.write, bypass.write
        plan = normal.report.get('phase_plan') or {}
        if (a.body != b.body or a.start in (a.end, b.end) or not b.complete or not a.complete
                or normal.report['duty']['kind'] != '动作' or not bypass.report['duty']['flow_default']
                or [p['kind'] for p in plan.get('phases',())] != ['动作'] or plan['review']
                or not plan.get('commands') or not all(c['when'] == 'TRUE' for c in plan['commands'])
                or plan.get('remaining') != 'TRUE' or bypass.report['compatible_effects']
                or not only_step_moves(index, b)
                or other_work_possible(index, b, bypass.condition)):
            continue
        base = factor(selector_enable(index, b))
        if base.key() != factor(selector_enable(index, a)).key():
            continue
        active, done = source_condition(plan['activation']), source_condition(plan['done'])
        # Sometimes one at-step case is selected by a composite condition. Check the
        # Boolean function, not the XML spelling or the names of the switches.
        cases = local_cases(TRUE, [base, active, done, normal.condition, bypass.condition])
        if cases['status'] != 'local_only':
            continue
        states = [set(w['active']) for w in cases['witnesses']]
        if not (any(3 in s for s in states) and any(4 in s for s in states)):
            continue
        if all((3 in s) == (1 in s and 2 in s) and
               (4 in s) == (0 in s and 1 not in s) and (1 not in s or 0 in s) for s in states):
            return bypass, dict(rule='complementary_bypass', normal=a.id, bypass=b.id,
                                activation=active.text(), feedback=done.text(), guard=bypass.condition.text(),
                                source=source_location(b.site))

