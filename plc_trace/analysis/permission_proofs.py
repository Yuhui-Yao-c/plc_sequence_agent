"""Source proofs for contacts supplied by a device or another sequencer."""
import re

from plc_trace.analysis.boundary_logic import Expr, combine, compatible, negate
from plc_trace.analysis.branch_semantics import condition_text, position, same_block, source_location, symbol_reading
from plc_trace.analysis.feedback_successor import implies_at
from plc_trace.analysis.phase_releases import positive_preset
from plc_trace.analysis.wait_conditions import bool_test, leaves, required
from plc_trace.source.source_expressions import source_condition


def assume_contacts(expr, levels):
    if expr.kind == 'signal' and expr.key() in levels:
        return Expr('const', (levels[expr.key()],))
    if expr.kind == 'not':
        return negate(assume_contacts(expr.args[0], levels))
    if expr.kind in ('and', 'or'):
        return combine(expr.kind, *(assume_contacts(a, levels) for a in expr.args))
    return expr


def same_step_exchange(index, edge, atom):
    """A one-shot request and a guarded response, each in its own waiting step."""
    signal, level = bool_test(atom)
    writers = index.writers.get(signal.casefold(), ())
    if len(writers) != 2 or not all(w['guard_complete'] and type(w['level']) is bool for w in writers):
        return None
    if not index.releases.owns_coils(signal, writers):
        return None
    edge_types = {(row['scope'], row['node']): row.get('coil_edge', 'none')
                  for row, _ in index.releases.coils[signal.casefold()]}
    def trigger(w):
        return edge_types[w['source']['scope'], w['source']['node']]
    request, response = sorted(writers, key=lambda w: trigger(w) != 'rising')
    if (trigger(request) != 'rising' or trigger(response) != 'none'
            or request['level'] == response['level'] or request['controller'].casefold() == response['controller'].casefold()):
        return None
    here, peer = (request, response) if request['controller'].casefold() == edge.channel else (response, request)
    if (here['controller'].casefold(), here['step'], not here['level']) != (edge.channel, edge.start, level):
        return None
    sent = Expr('signal', (signal,))
    if not request['level']:
        sent = negate(sent)
    if sent.key() not in required(source_condition(response['guard'])):
        return None
    def owns_exit(writer, outlet, expected):
        gate = index.guards[outlet.id]
        return (outlet.complete and same_block(outlet.site, writer['source'])
                and position(writer['source']) < position(outlet.site)
                and expected.key() in required(gate)
                and implies_at(gate, source_condition(writer['guard']), outlet.channel, outlet.start))
    others = index.index.outgoing.get((peer['controller'].casefold(), peer['step']), ())
    if owns_exit(here, edge, atom) and any(owns_exit(peer, e, negate(atom)) for e in others):
        return dict(signal=signal, level=level, peer=peer['controller'], request=request, response=response)


def monitored_input(index, edge, gate, common):
    """An opposite-state timeout and an outlet opened by the same field contact."""
    monitors = index.releases.watchdogs.get((edge.channel, edge.start), ())
    if not monitors:
        return None
    contacts = {a.key(): a for a in leaves(gate) if bool_test(a) and a.key() not in common}
    for timer, alarm in monitors:
        if not positive_preset(timer['preset']) or len(index.releases.timers[timer['signal'].casefold()]) != 1:
            continue
        missing = [a for a in contacts.values() if negate(a).key() in required(alarm)]
        for atom in missing:
            tag, level = bool_test(atom)
            source = index.releases.input_contact(tag)
            if not source:
                continue
            mode = source_condition(source['when'])
            # Changing this one contact to its release level must actually enable this
            # write. A watchdog on a parallel fault or service exit is insufficient.
            watch = combine('and', mode, alarm)
            if (not compatible(watch, edge.channel, edge.start, check_remaining=True)
                    or compatible(combine('and', watch, gate), edge.channel, edge.start, check_remaining=True)
                    or not implies_at(watch, assume_contacts(gate, {Expr('signal', (tag,)).key(): level}), edge.channel, edge.start)):
                continue
            names = dict.fromkeys(bool_test(a)[0] for a in contacts.values())
            inputs = {name: mapped for name in names if (mapped := index.releases.input_contact(name))}
            labels = {}
            for name, proof in inputs.items():
                label = symbol_reading(index, proof['input'], edge.site)['text']
                # Keep the channel and full address in the proof. In a mapped I/O
                # table the last component of an address-prefixed label names the device.
                labels[name] = dict(text=label.rsplit('_', 1)[-1] if re.match(r'^[IX]\d+\.\d+_', label, re.I) else label)
            fixed = {}
            for term in required(watch).values():
                test = bool_test(term)
                if test and test[0] not in inputs:
                    fixed[Expr('signal', (test[0],)).key()] = test[1]
            normal = assume_contacts(gate, fixed)
            label = condition_text(normal, labels) if all(bool_test(a) for a in leaves(normal)) else ''
            return dict(rule='monitored_field_input', kind='等待', text='等待' + (label or condition_text(atom, labels)),
                        basis='现场输入经接线映射到写步触点，反向条件启动独立定时监视，放行条件保留全部并联路径',
                        monitored=atom.text(), monitor=timer, monitor_guard=alarm.text(), inputs=inputs, normal=normal.text(),
                        guard=gate.text(), source=source_location(edge.site))
    return None


def forwarded_permission(index, edge, gate, common, title):
    """Every arm of a required relay group must have a peer-supplied grant."""
    def trace_relay(atom):
        if atom.kind != 'signal' or atom.key() in common:
            return None
        tag = atom.args[0]
        writes = index.writers.get(tag.casefold(), ())
        setters = [w for w in writes if w['level'] is True]
        if (len(setters) != 1 or not all(w['guard_complete'] and type(w['level']) is bool for w in writes)
                or not index.releases.owns_coils(tag, writes)):
            return None
        local = setters[0]
        if (local['controller'].casefold(), local['step']) != (edge.channel, edge.start):
            return None
        if not same_block(local['source'], edge.site) or position(local['source']) >= position(edge.site):
            return None
        consumers = {w['controller'].casefold() for w in writes if w['level'] is False} - {edge.channel}
        if not any(r.channel in consumers for r in index.possible_readers[tag.casefold(), True]):
            return None
        for operand in required(source_condition(local['guard'])).values():
            if operand.kind != 'signal' or operand.key() in common:
                continue
            upstream = operand.args[0]
            ws = index.writers.get(upstream.casefold(), ())
            if not ws or not all(w['guard_complete'] and type(w['level']) is bool for w in ws) or not index.releases.owns_coils(upstream, ws):
                continue
            grants = [w for w in ws if w['level'] and w['controller'].casefold() != edge.channel]
            bypass = [w for w in ws if w['level'] and w['controller'].casefold() == edge.channel]
            if (not grants or any(w['step'] != edge.start or implies_at(source_condition(local['guard']),
                        source_condition(w['guard']), edge.channel, edge.start) for w in bypass)):
                continue
            if all(any(r.channel == w['controller'].casefold() and r.start == w['step'] and r.complete
                       for r in index.possible_readers[upstream.casefold(), True]) for w in grants):
                return dict(relay=tag, setter=local, permission=upstream, grants=grants, bypass=bypass)
        return None

    for part in gate.args if gate.kind == 'and' else (gate,):
        arms = part.args if part.kind == 'or' else (part,)
        if not all(a.kind == 'signal' for a in arms):
            continue
        paths = [trace_relay(a) for a in arms]
        if all(paths):
            labels = [symbol_reading(index, p['permission'], edge.site)['text'] for p in paths]
            return dict(rule='forwarded_permission', kind='等待',
                        text='等待' + '或'.join(dict.fromkeys(labels)) + ('，' + title if title else f'，转步{edge.end}'),
                        basis='本步按上游步序的许可置位下发标志，各并联放行支路均有对应的许可写点和下游接收方',
                        condition=part.text(), paths=paths, source=source_location(edge.site))
    return None
