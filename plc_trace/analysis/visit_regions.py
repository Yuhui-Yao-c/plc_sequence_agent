"""Find a bounded retry region whose successful local paths share a decision write."""
from collections import defaultdict, deque
from itertools import combinations

from plc_trace.analysis.atomic_boundaries import stable_id
from plc_trace.analysis.boundary_logic import combine, compatible
from plc_trace.description.dispatch_annotations import ENTRY
from plc_trace.source.plcopen_trace_control import step_comment_text
from plc_trace.source.source_expressions import source_condition


def heading(edge):
    raw = edge.site.get('network_comment') or edge.site.get('comment', '')
    text = step_comment_text(raw, edge.start, single_step=True).splitlines()
    value = text[0].strip() if text else ''
    match = ENTRY.match(value)
    return match[2].strip() if match and int(match[1]) == edge.start else value


def write_fact(edge):
    site = edge.site
    return dict(id=edge.id, start=edge.start, end=edge.end, heading=heading(edge),
                guard=site['guard'], guard_known=edge.guard_known, scope=site['scope'],
                line=site['source_line'], network=site.get('network'), node=site.get('node'),
                competing_write=site.get('write_conflict'))


def local_edges(index, owner, value):
    """Require all concrete writers of this starting value to belong to the same execution context."""
    channel = owner.channel
    if index.unresolved.get((channel, value)) or index.unresolved.get((channel, None)):
        return ()
    edges = index.outgoing.get((channel, value), ())
    # Simultaneous internal writes still lead to listed successors. Keep every
    # possibility in the closure. Exclusivity is required at the actual decision.
    if any(not index.same_route(owner, edge) for edge in edges):
        return ()
    return edges


def exclusive(first, second):
    if first.decision(second):
        return True
    gate = combine('and', source_condition(first.site['guard']), source_condition(second.site['guard']))
    return not compatible(gate, first.site.get('selector', first.channel), first.start, check_remaining=True)


def is_selector(edges):
    return (len({e.end for e in edges}) >= 2 and all(e.guard_known for e in edges)
            and all(exclusive(a, b) for a, b in combinations(edges, 2) if a.end != b.end))


def reachable(start, links, stop=()):
    seen, todo = set(), [start]
    while todo:
        value = todo.pop()
        if value not in seen and value not in stop:
            seen.add(value)
            todo.extend(links.get(value, ()))
    return seen


def closed_region(index, owner, decision, budget):
    """Cut at the proposed decision before looking for cycles. A production loop can be much larger."""
    entry = owner.end
    internal, todo = {}, [entry]
    while todo:
        value = todo.pop()
        if value == decision or value in internal:
            continue
        edges = local_edges(index, owner, value)
        if value == owner.start or not edges or len(internal) >= budget:
            return
        internal[value] = edges
        todo.extend(e.end for e in edges)

    links = {v: {e.end for e in edges} for v, edges in internal.items()}
    reverse = defaultdict(set)
    for v, dests in links.items():
        for dest in dests:
            reverse[dest].add(v)
    if not internal or not set(internal) <= reachable(decision, reverse):
        return
    forks = {v for v, dests in links.items() if len(dests) > 1}
    cycles = {v for v in internal if any(v in reachable(n, links) for n in links[v])}
    # A retry must be escapable and unavoidable on the way to this decision.
    # A competing dispatch / bypass before verification leaves the region uncontracted.
    if len(forks) != 1 or not forks <= cycles or decision in reachable(entry, links, stop=cycles):
        return
    if any(e.end in internal or e.end == decision for e in local_edges(index, owner, decision)):
        return
    return internal, cycles


def retry_decision(index, owner, notes, budget=24):
    todo, seen, choices = deque([owner.end]), set(), []
    while todo and len(seen) < budget:
        v = todo.popleft()
        if v in seen or v == owner.start:
            continue
        seen.add(v)
        edges = local_edges(index, owner, v)
        if is_selector(edges):
            closure = closed_region(index, owner, v, budget)
            if closure:
                internal, cycles = closure
                if any(notes.get((owner.channel, n), {}).get('mode') == 'start' for n in internal):
                    continue
                note = notes.get((owner.channel, v), {})
                labels = {o['write']: o['label'] for o in note.get('options', ())}
                writes = [write_fact(e) for group in internal.values() for e in group]
                options = [dict(**write_fact(e), label=labels.get(e.id, '')) for e in edges]
                choices.append(dict(step=v, internal=sorted(internal), retry=sorted(cycles),
                                    writes=sorted(writes, key=lambda w:(w['start'], w['line'], w['id'])),
                                    options=sorted(options, key=lambda w:(w['end'], w['id'])),
                                    heading=note.get('heading') or heading(edges[0]) or '流程选择'))
                continue
        todo.extend(sorted({e.end for e in edges} - seen))
    # Every path inside the chosen region was checked independently of the candidate search budget.
    return choices[0] if len(choices) == 1 else None


def visit_plans(index, observations, cached, names, notes):
    endpoints = defaultdict(set)
    for channel, start, end in observations:
        endpoints[channel, start].add(end)
    foreign = defaultdict(list)
    for row in cached.get('unpaired_writes', ()):
        foreign[row['控制器'].casefold()].append(row)
    blocked = defaultdict(set)
    for channel, rows in foreign.items():
        for row in rows:
            if row['写点核对'] != '门控恒假':
                blocked[channel].update(int(n) for n in row['上游起步候选'].split('、') if n.lstrip('+-').isdigit())
    result = {}
    for (channel, value), destinations in sorted(endpoints.items()):
        edges = index.outgoing.get((channel, value), ())
        key = f'{channel}={value}'
        kind = cached['step_kinds'].get(key, {})
        # A single proven wait writer keeps exceptional exits, mixed action/wait
        # and sibling branch responsibilities from being merged by display text.
        if value in blocked[channel] or len(edges) != 1 or kind.get('classification') != 'wait':
            continue
        edge, = edges
        duty = kind.get('exit_kinds', {}).get(edge.id, {})
        if (not edge.complete or not local_edges(index, edge, value) or edge.end == value
                or duty.get('classification') != 'wait' or duty.get('reasons') or edge.id in cached.get('phase_plans', {})):
            continue
        region = retry_decision(index, edge, notes)
        if region and (blocked[channel].intersection([region['step'], *region['internal']])
                       or any(cached['step_kinds'].get(f'{channel}={n}', {}).get('classification') in ('wait', 'mixed')
                              for n in region['internal'])):
            region = None
        facts = cached.get('process_facts', {})
        if region:
            region['effects'] = {n: facts.get(f'{channel}={n}', {}).get('effects', [])
                                 for n in region['internal']}
            # A physical operation before reaching a check has its own responsibility.
            if any(e['role'] == 'actuator_command' for n, effects in region['effects'].items()
                   if n not in region['retry'] for e in effects):
                region = None
        if len(destinations) < 2 and not region:
            continue
        label = f'{names[channel]}={value}'
        entry_writes = [dict(target=dest, scope=site.get('scope'), line=site.get('source_line'),
                             guard=site.get('guard', '')) for (name, dest), sites in index.entries.items()
                        if name == channel for site in sites]
        parent = write_fact(edge)
        if reading := duty.get('reading'):
            parent['heading'] = reading['text']
            parent['outlet_reading'] = reading
        for site in [parent, *(region['options'] if region else ())]:
            site['sample_guard'] = facts.get(f"{channel}={site['start']}", {}).get('guards', {}).get(site['id'], site['guard'])
        result[key] = dict(id=stable_id('VG', [edge.id]), label=label, channel=names[channel], step=value,
                           parent=parent, signals=duty.get('signals', ()),
                           writers=facts.get(key, {}).get('writers', {}),
                           entry_writes=entry_writes, unpaired=foreign[channel], decision=region)
    return result
