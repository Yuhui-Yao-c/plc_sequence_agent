"""Prove a timed working stroke from the requests retained until the successor reverses them."""
from collections import defaultdict

from plc_trace.analysis.boundary_logic import TRUE, combine, compatible, substitute
from plc_trace.analysis.branch_semantics import same_block
from plc_trace.analysis.feedback_successor import implies_at
from plc_trace.analysis.structural_releases import post_write_flag
from plc_trace.analysis.wait_conditions import factor
from plc_trace.source.source_expressions import source_condition


def working_requests(index, edge, activation):
    """Cover every command in the selected network, including secondary outputs of a ganged call."""
    requests = {}
    for site, control, effect in index.effects[edge.channel, edge.start]:
        if effect['role'] == 'timer':
            continue
        if (effect['role'] == 'signal_write' and effect['kind'] in ('coil_set', 'coil_reset')
                and site.get('guard_complete') and post_write_flag(index, edge, site, control, effect['target'])):
            continue
        if (effect['role'] not in ('actuator_command', 'source_call') or not site.get('guard_complete')
                or not same_block(site, edge.site)
                or site['source_line'] >= edge.site['source_line']
                or factor(substitute(control, edge.channel, edge.start)).key() != activation.key()):
            return {}
        group = index.contracts.maintained_requests(site, lambda name: index.address(name, site))
        if not group or requests.keys() & group.keys():
            return {}
        requests.update({tag: dict(record, call=effect['kind'], source=effect['source']) for tag, record in group.items()})
    return requests


def process_hold(index, edge, activation, boundary, term, timer, commands):
    """A finite local timer can end the operation by itself, and the next step reverses every request."""
    if (not all(c['method'] == 'selected_request_sensor' and c['when'] == 'TRUE' for c in commands)
            or factor(source_condition(timer['input'])).key() != factor(boundary).key()):
        return None
    following = index.index.outgoing.get((edge.channel, edge.end), ())
    if (len(index.index.outgoing[edge.channel, edge.start]) != 1 or len(following) != 1
            or index.index.unresolved.get((edge.channel, None))
            or any(index.index.unresolved.get((edge.channel, n)) for n in (edge.start, edge.end))):
        return None
    successor, = following
    if not successor.complete or successor.body != edge.body or edge.start == edge.end:
        return None
    active = working_requests(index, edge, activation)
    reverse = working_requests(index, successor, activation)
    if (not active or active.keys() != reverse.keys()
            or any(not c['requests'] or any(index.address(r, c['source']).casefold() not in active for r in c['requests'])
                   for c in commands)):
        return None
    modes = defaultdict(list)
    for tag, current in active.items():
        other = reverse[tag]
        if (current['call'].casefold() != other['call'].casefold() or current['when'] != other['when']
                or current['level'] == other['level']):
            return None
        guards = modes[current['object']]
        if current['level']:
            guards.append(source_condition(current['when']))
    if not all(implies_at(TRUE, combine('or', *guards), edge.channel, edge.start) for guards in modes.values()):
        return None
    writers = {}
    for tag, request in active.items():
        for key, (source, guard, complete) in index.feedback_writers[tag].items():
            if source == request['source']:
                continue
            if not complete or compatible(combine('and', activation, guard), edge.channel, edge.start, check_remaining=True):
                item = writers.setdefault(key, dict(source=source, guard=guard.text(), complete=complete, signals=[]))
                item['signals'].append(request['signal'])
    return dict(ready=boundary.text(), release=term.text(), timer=timer, successor=edge.end, other_writers=list(writers.values()),
                requests=[dict(active=active[tag], reverse=reverse[tag]) for tag in sorted(active)])
