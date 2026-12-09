"""Discover opposed LD drive channels from a visible controller's wiring.

A timeout is only evidence about which feedback the controller monitors.
It is neither an elapsed time nor evidence that a device actually moved.
"""
from collections import Counter, defaultdict
from itertools import combinations

from plc_trace.analysis.successor_graph import connections, own_expr, pin, pins, tag
from plc_trace.analysis.wait_conditions import bool_test, leaves, operands, required
from plc_trace.source.plcopen_trace_control import ERRORS, EvidenceWire, _marked_output


def _contacts(expr, *, mandatory=True):
    atoms = required(expr).values() if mandatory else leaves(expr)
    return {(test[0].casefold(), test[1]) for atom in atoms if (test := bool_test(atom))}


def _member(name, banks):
    root, _, member = name.partition('.')
    return root in banks and member.isidentifier()


def _latches(coils, locals_):
    """Require the self contact and the start contact on separate parallel arms."""
    for lock in sorted(locals_ & coils.keys()):
        _, gate = coils[lock]
        blocked = {name for name, on in _contacts(gate) if not on and name in locals_}
        if not blocked or gate.kind != 'and':
            continue
        for part in gate.args:
            if part.kind != 'or' or len(part.args) != 2:
                continue
            for keep, start in (part.args, part.args[::-1]):
                if (lock, True) not in _contacts(keep) or start.kind != 'signal':
                    continue
                control = start.args[0].casefold()
                if control in locals_ and control in coils and control != lock and control not in blocked:
                    yield lock, control, blocked


def _monitors(body, wire, unit, types):
    timers = {v.get('name', '').casefold()
              for v in unit.findall('./{*}interface/{*}localVars/{*}variable')
              if any(d.get('name', '').casefold() == 'ton' for d in v.findall('{*}type/{*}derived'))}
    if 'ton' in types.block_types or 'ton' in types.aliases:
        return
    consumed = {ref for coil in body.iterchildren('{*}coil') for ref, port in connections(coil)
                if ref in wire.nodes and _marked_output(wire.nodes[ref], port, 'Q')}
    blocks = body.findall('{*}block')
    counts = Counter(b.get('instanceName', '').casefold() for b in blocks)
    for block in blocks:
        name = block.get('instanceName', '').casefold()
        if name not in timers or counts[name] != 1 or block.get('typeName', '').casefold() != 'ton':
            continue
        if block.get('localId') not in consumed:
            continue
        p = pin(block, 'inputVariables', 'IN')
        if p is None or p.get('negated', '').casefold() == 'true':
            continue
        try:
            gate = wire.cp(p)
        except ERRORS:
            continue
        yield gate, block.sourceline


def interlocked_outputs(unit, body, ports, types):
    """Require two complete, distinct control/hold/output/feedback chains."""
    def names(group):
        return {k for k, v in ports.items() if v['direction'] == group}
    refs, outputs = names('inOutVars'), names('outputVars')
    local = {name for name in names('localVars') if ports[name]['bool']}
    if (not refs or not outputs or len(local) < 4 or
            len(ports) != len(unit.findall('{*}interface/*/{*}variable'))):
        return
    wire = EvidenceWire(body, {}, {})
    if wire.duplicate_ids:
        return
    writes = defaultdict(list)
    resets = defaultdict(list)
    for node in body.iterchildren('{*}coil', '{*}outVariable', '{*}inOutVariable'):
        key = own_expr(node).casefold()
        writes[key].append(node)
    for block in body.iterchildren('{*}block'):
        for group in ('outputVariables', 'inOutVariables'):
            for p in pins(block, group):
                if path := own_expr(p):
                    writes[path.casefold()].append(block)
    coils = {}
    for key, writers in writes.items():
        if key.partition('.')[0] in writes and '.' in key:
            continue
        for node in writers:
            if (tag(node) != 'coil' or node.get('negated', '').casefold() == 'true'
                    or node.get('edge', 'none').casefold() != 'none'):
                continue
            try:
                gate = wire.cp(node)
            except ERRORS:
                continue
            storage = node.get('storage', 'none').casefold()
            if storage == 'reset' and _member(key, refs):
                resets[key].append((node, _contacts(gate)))
            elif len(writers) == 1 and storage == 'none':
                coils[key] = (node, gate)
    monitors = tuple(_monitors(body, wire, unit, types))

    def arm(lock, control, opposite):
        signals = {(s, level) for s, level in _contacts(coils[control][1], mandatory=False)
                   if _member(s, refs)}
        requests = {}
        for path, level in sorted(signals):
            if not level or (path, False) in signals or len(resets[path]) != len(writes[path]):
                continue
            for reset, conditions in resets[path]:
                if (lock, True) in conditions and (opposite, True) not in conditions:
                    requests[path] = reset
        terminals = [name for name, (_, gate) in coils.items() if _member(name, outputs)
                     and (lock, True) in _contacts(gate) and (opposite, True) not in _contacts(gate)]
        if len(terminals) != 1 or not requests:
            return
        terminal, = terminals
        feedback = {}
        for gate, line in monitors:
            if (lock, True) not in _contacts(gate) or (opposite, True) in _contacts(gate):
                continue
            for name, on in _contacts(gate, mandatory=False):
                if (on or name not in coils or name == terminal or
                        not _member(name, {terminal.partition('.')[0]})):
                    continue
                reads = {s.casefold() for s in operands(coils[name][1])}
                if reads and not reads.intersection({lock, opposite, control, terminal, name, *requests}):
                    feedback[name] = (gate, line)
        if len(feedback) != 1:
            return
        reply, = feedback
        lines = (coils[control][0].sourceline, coils[lock][0].sourceline, coils[terminal][0].sourceline,
                 coils[reply][0].sourceline, feedback[reply][1])
        return requests, terminal, reply, lines, feedback[reply][0]

    def checked(side, reverse):
        # A failed monitor may mean "not at this end OR still at the
        # opposite end". An unrelated parallel bypass is insufficient.
        _, _, reply, _, gate = side
        if (reply, False) in _contacts(gate):
            return True
        if gate.kind != 'and':
            return False
        return any(p.kind == 'or' and len(p.args) == 2 and
                   _contacts(p, mandatory=False) == {(reply, False), (reverse[2], True)}
                   and all(bool_test(a) for a in p.args) for p in gate.args)

    for (a, x, veto), (b, y, other) in combinations(_latches(coils, local), 2):
        if y not in veto or x not in other or len({a, b, x, y}) < 4:
            continue
        left, right = arm(a, x, b), arm(b, y, a)
        if not left or not right or len({*left[1:3], *right[1:3]}) != 4:
            continue
        if (not checked(left, right) or not checked(right, left) or
                left[0].keys() & right[0].keys() or
                left[1].partition('.')[0] != right[1].partition('.')[0]):
            continue
        common = {key.partition('.')[0] for key in left[0]} & {key.partition('.')[0] for key in right[0]}
        for bank in sorted(common):
            # At least one feedback calculation must read a separate input
            # from the actual record. A complementary contact may use it too.
            sensors = []
            for side in (left, right):
                values = _contacts(coils[side[2]][1], mandatory=False)
                sensors.append(any(_member(s, {bank}) and s not in writes for s, _ in values))
            if not any(sensors):
                continue
            if any(not direct and (reverse[2], False) not in _contacts(coils[side[2]][1], mandatory=False)
                   for direct, side, reverse in ((sensors[0],left,right), (sensors[1],right,left))):
                continue
            for side, reverse in ((left, right), (right, left)):
                requests, terminal, reply, lines, _ = side
                for key, reset in requests.items():
                    if _member(key, {bank}):
                        yield dict(request=own_expr(reset), feedback=own_expr(coils[reply][0]),
                                   method='ld_interlocked_outputs', lines=(*lines, reset.sourceline, *reverse[3][:2]),
                                   terminals=(own_expr(coils[terminal][0]), own_expr(coils[reverse[1]][0])))
