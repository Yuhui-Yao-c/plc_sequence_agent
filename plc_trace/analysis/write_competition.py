"""Local co-enablement of cursor writes. No scheduling or scan-order assumptions."""
from plc_trace.analysis.boundary_logic import combine, negate
from plc_trace.analysis.wait_conditions import operands, required, without
from plc_trace.source.ir.exits import local_cases


def _relation(edge, other):
    a, b = edge.site.get('offset', -1), other.site.get('offset', -1)
    if edge.fragment == other.fragment and min(a, b) >= 0 and a != b:
        return 'lexically_later' if a < b else 'lexically_earlier'
    return 'order_unresolved'


def _signals(guards):
    common = set.intersection(*(set(required(g)) for g in guards))
    return sorted({name for g in guards for name in operands(without(g, common))}, key=lambda x: (x.casefold(), x))


def necessary_release(report):
    """An optional handshake in a parallel arm does not establish target duty."""
    if (report['classification'] != 'wait' or report['duty']['level'] != '源码逻辑'
            or report['duty']['kind'] != '等待' or report['review_reasons'] != ['competing_write']
            or report.get('phase_plan') or report['compatible_effects']):
        return []
    if 'timed_field_release' in report['evidence']:
        return sorted({p['signal'] for p in report['timed_inputs'] if p['status'] == 'necessary_delay'})
    return sorted({c['condition'] for c in report['conditions']
                   if c['required'] and not c['at_known_entry']
                   and (c['handshake_peers'] or c['peer_step_controller'])})


def competition(index, edge, report=None):
    """Query this write with every direct rival, not the transitive component.

    The selector is already fixed in index.guards. Witnesses describe one
    valuation at this source location. ST expressions can change between
    statements and LD serialization is not an execution order.
    """
    graph = index.index
    ids = graph.competitors.get(edge.id, ())
    if not ids:
        return None
    other = [graph.writes[key] for key in ids]
    active = index.guards[edge.id]
    guards = [index.guards[key] for key in ids]
    rivals = [dict(id=e.id, end=e.end, same_destination=e.end == edge.end,
                   guard=g.text(), complete=e.guard_known, relation=_relation(edge, e),
                   source={k:e.site[k] for k in ('source_line', 'node', 'offset', 'st_line') if k in e.site})
              for e, g in zip(other, guards)]
    result = dict(guard=active.text(), rivals=rivals, inspect=_signals([active, *guards]), runtime_order='unverified',
                  scope='shared_selector', isolated_destination=False)
    if not edge.guard_known or any(not e.guard_known for e in other):
        result['status'] = 'incomplete_guard'
        return result
    cases = local_cases(active, guards)
    result['status'] = cases['status']
    if cases['status'] != 'local_only':
        return result
    result['alone_possible'] = cases['possible_without_command']
    implied = set(required(active))
    remaining = combine('or', *(without(g, implied) for g in guards))
    result['alone_guard'] = combine('and', active, negate(remaining)).text()
    result['cases'] = [dict(coenabled=[ids[i] for i in w['active']], values=w['values'])
                       for w in cases['witnesses']]
    # A unique writer of this target can impose an obligation even if another
    # destination competes. This does not identify the winning store at runtime.
    state = edge.channel, edge.start
    siblings = graph.outgoing[state]
    result['isolated_destination'] = bool(
        result['alone_possible'] and edge.start != edge.end and edge.ports
        and not graph.unresolved.get(state) and not graph.unresolved.get((edge.channel, None))
        and not graph.entries.get((edge.channel, edge.end))
        and all(e.guard_known and edge.ports & e.ports for e in siblings)
        and sum(e.end == edge.end for e in siblings) == 1)
    if report and result['isolated_destination']:
        result['necessary_release'] = necessary_release(report)
    return result
