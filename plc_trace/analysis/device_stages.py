"""Link a later device result to an earlier preparation on the same control-flow path."""
from plc_trace.analysis.boundary_logic import FALSE, TRUE, combine, compatible
from plc_trace.analysis.branch_semantics import position, source_location
from plc_trace.analysis.device_interfaces import paired, reply_stage
from plc_trace.analysis.feedback_successor import implies_at
from plc_trace.analysis.wait_conditions import leaves, operands, replace_atoms
from plc_trace.source.source_expressions import source_condition


def system_flags(index, site):
    """Only unqualified, unshadowed Sysmac system contacts have a fixed value."""
    if index.dialect != 'omron_iec61131_10' or site.get('binding'):
        return {}
    program = site.get('program') or site['scope'].partition('::')[0]
    unit = index.scan.programs.get(program.casefold())
    names = set(operands(source_condition(site.get('guard', ''))))
    flags = {}
    for name in sorted(names):
        root = name.casefold()
        if root not in ('p_on', 'p_off') or (unit, root) in index.scan.declarations or (None, root) in index.scan.declarations:
            continue
        key = index.address(name, site).casefold()
        if not any(n.casefold() != root and index.address(n, site).casefold() == key for n in names):
            flags[('signal', key)] = (name, root == 'p_on')
    return flags


def effective_gate(gate, flags, state):
    if not flags:
        return gate
    result = replace_atoms(gate, {k: value for k, (_, value) in flags.items()})
    if not compatible(result, *state, check_remaining=True):
        return FALSE
    return TRUE if implies_at(TRUE, result, *state) else result


def powered_contacts(gate, flags, state, enable=TRUE):
    """Retain viable parallel arms even when a parallel system contact is always on."""
    if effective_gate(combine('and', enable, gate), flags, state) == FALSE:
        return
    if gate.kind in ('and', 'or'):
        for i, arm in enumerate(gate.args):
            parent = combine('and', enable, *gate.args[:i], *gate.args[i+1:]) if gate.kind == 'and' else enable
            yield from powered_contacts(arm, flags, state, parent)
    else:
        yield gate


def predecessors(index, edge, state):
    """Return all same-origin writes on a single, unambiguous chain."""
    incoming = index.index.incoming.get(state, ())
    if (not incoming or index.index.entries.get(state) or index.index.unresolved.get(state)
            or any(e.body != edge.body for e in incoming) or len({e.start for e in incoming}) != 1):
        return ()
    previous = edge.channel, incoming[0].start
    if any(e.end != state[1] or e.body != edge.body for e in index.index.outgoing.get(previous, ())):
        return ()
    return incoming


def preparation(tasks, incoming, reply):
    index = tasks.index
    state = incoming[0].channel, incoming[0].start
    common, _ = index.entry_checks(*state)
    anchors, known = [], {}
    for edge in incoming:
        matches = []
        if edge.guard_known:
            gate = effective_gate(index.guards[edge.id], system_flags(index, edge.site), state)
            for atom in {a.key(): a for a in leaves(gate)}.values():
                port = tasks.reply(atom)
                if not port:
                    continue
                if reply_stage(port) != 'ready' or atom.key() in common:
                    return None
                if implies_at(replace_atoms(gate, {atom.key(): True}), replace_atoms(gate, {atom.key(): False}), *state):
                    return None
                request = tasks.request(edge, port, atom)
                if not request:
                    return None
                known[atom.text()] = request
                if paired(request['port'], reply):
                    matches.append((request, dict(step=edge.start, signal=port['signal'], label=port['label'],
                                                  accepted=atom.text(), write=edge.id, source=source_location(edge.site))))
        if matches:
            if len(matches) != 1:
                return None
            anchors.append(matches[0])
        elif edge.guard_known and any(tasks.reply(a) for a in leaves(index.guards[edge.id])):
            return None
    if not anchors or any(w != anchors[0][0] for w, _ in anchors):
        return None
    covered = {m['write'] for _, m in anchors}
    if any(e.id not in covered and not tasks.timed(e, known) for e in incoming):
        return None
    return dict(anchors[0][0], preparation=[m for _, m in anchors])


def staged_request(tasks, edge, reply):
    if reply_stage(reply) != 'done':
        return None
    index = tasks.index
    step, seen, bridge = edge.start, set(), []
    while step not in seen:
        seen.add(step)
        state = edge.channel, step
        # A new outgoing command can start a different job. Lowering a pulse
        # between ready and done is ordinary protocol housekeeping.
        if any((e.site['scope'], e.site.get('network')) in tasks.unbound_commands
               for e in index.index.outgoing.get(state, ())):
            return None
        if any(w['value'] is not False and (step != edge.start or position(w['source']) < position(edge.site))
               for w in tasks.writes.get(state, {}).values()):
            return None
        incoming = predecessors(index, edge, state)
        if not incoming or incoming[0].start in seen:
            return None
        previous = incoming[0].start
        before = edge.channel, previous
        if any(tasks.reply(a) for e in incoming for a in leaves(index.guards[e.id])):
            if anchor := preparation(tasks, incoming, reply):
                return dict(anchor, intermediate_writes=list(reversed(bridge)))
            return None
        if any(not (e.guard_known or e.site.get('phase_timer_guard')) for e in incoming):
            return None
        for site, gate, effect in index.effects.get(before, ()):
            if effect['role'] == 'source_call' and effective_gate(gate, system_flags(index, site), before) != FALSE:
                return None
        bridge.append(dict(step=previous, writes=[e.id for e in incoming]))
        step = previous
    return None
