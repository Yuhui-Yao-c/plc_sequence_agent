"""Evidence at a concrete write: dispatch, producers, and temporal dependencies."""
from collections import defaultdict

from plc_trace.analysis.boundary_logic import FALSE, TRUE, combine, negate, substitute
from plc_trace.analysis.branch_semantics import position, same_block, source_location
from plc_trace.analysis.decision_checks import dispatch_keys, terms
from plc_trace.analysis.feedback_successor import implies_at
from plc_trace.analysis.phase_releases import positive_preset, zero_preset
from plc_trace.analysis.wait_conditions import asserted, bool_test, factor, leaves, required
from plc_trace.source.source_expressions import source_condition


def selection_arms(gate):
    """A selector bypasses a requirement in one polarity and enables it in the other."""
    if gate.kind not in ('and', 'or'):
        return
    if gate.kind == 'or' and len(gate.args) == 2:
        for bypass, arm in (gate.args, gate.args[::-1]):
            if bool_test(bypass) and arm.kind == 'and':
                selector = negate(bypass)
                if selector.key() in {a.key() for a in arm.args}:
                    on = combine('and', *(a for a in arm.args if a.key() != selector.key()))
                    yield dict(bypass=bypass.text(), selected=selector.text(), condition=on.text())
    for arm in gate.args:
        yield from selection_arms(arm)


def peer_change(index, edge, atom, entries):
    test = bool_test(atom)
    if not test or not entries or index.index.entries.get((edge.channel, edge.start)):
        return None
    signal, level = test
    writers = index.writers.get(signal.casefold(), ())
    senders = [w for w in writers if w['level'] is level]
    if (not senders or any(w['controller'].casefold() == edge.channel for w in senders)
            or not all(w['guard_complete'] and type(w['level']) is bool for w in writers)):
        return None
    exclusive = index.releases.owns_coils(signal, writers)
    opposite = negate(atom)
    predecessors = []
    for prior in entries:
        if not prior.complete or prior.body != edge.body:
            return None
        item = dict(step=prior.start, write=prior.id, source=source_location(prior.site))
        if opposite.key() not in required(index.guards[prior.id]):
            set_before = [w for w in writers if w['level'] is not level and w['controller'].casefold() == edge.channel
                          and w['step'] == prior.start and same_block(w['source'], prior.site)
                          and position(w['source']) < position(prior.site)
                          and implies_at(index.guards[prior.id], source_condition(w['guard']), edge.channel, prior.start)]
            if not set_before or not exclusive:
                return None
            item['write_opposite'] = [w['source'] for w in set_before]
        predecessors.append(item)
    known = {(w['source']['scope'], w['source']['source_line']) for w in writers}
    others = []
    for row, _ in index.releases.coils[signal.casefold()]:
        if (row['scope'], row['source_line']) in known:
            continue
        detail = dict(command=row['command'], source=source_location(row))
        if row.get('timer_driver'):
            tag = index.address(row['timer_driver'], row) + '.Q'
            detail.update(signal=tag, timers=index.releases.timers.get(tag.casefold(), ()))
        others.append(detail)
    return dict(signal=signal, level=level, required=atom.text(), before=opposite.text(), predecessors=predecessors,
                exclusive_writers=exclusive, other_coils=others,
                producers=[dict(controller=w['controller'], step=w['step'], source=w['source']) for w in senders])


def timed_feedback(index, edge, name, effects):
    program = edge.site.get('program') or edge.site['scope'].split('::')[0]
    raw = name[len(program)+1:] if name.casefold().startswith(program.casefold()+'.') else name
    drivers = index.releases.timed_outputs.get((program.casefold(), raw.casefold()), ())
    if len(drivers) != 1:
        return None
    d, = drivers
    if index.address(d['relay'], d).casefold() != name.casefold():
        return None
    key = name.casefold()
    # The relay itself can have alternative writers, including whole-structure copies.
    rows = index.releases.coils.get(key, ())
    overlap = any(key[:i] in index.releases.destinations or key[:i] in index.releases.unknown_roots
                  for i,c in enumerate(key) if c in '.[')
    exclusive = (len(rows) == 1 and rows[0][0]['source_line'] == d['relay_line'] and not overlap
                 and key not in index.releases.other_writes and key not in index.releases.unknown_roots
                 and d['instance_calls'] == 1)
    active = []
    for enable in d['formal_enables']:
        if not enable:
            continue
        expected = required(index.bound(dict(d, guard=enable), edge.channel))
        for site, _, data in effects:
            tag = data['target'].casefold()
            if (('signal', tag) not in expected or data['kind'] != 'coil_write'
                    or site.get('negated') or site.get('coil_edge','none') != 'none'):
                continue
            writers = index.writers.get(tag, ())
            if (len(writers) == 1 and index.releases.owns_coils(data['target'], writers)
                    and writers[0]['step'] == edge.start and writers[0]['controller'].casefold() == edge.channel):
                active.append(dict(signal=data['target'], source=source_location(site)))
    return dict(d, signal=name, exclusive=exclusive, activations=active)


def post_write_flag(index, edge, site, control, target):
    """A repeated local coil on a mode branch after a step write, with no say in that write."""
    if (site.get('negated') or site.get('coil_edge', 'none') != 'none'
            or index.scan.input_addresses.get(target.casefold()) or index.external_tasks.ports.port(target, 'send')
            or index.external_tasks.ports.outputs.get(target.casefold())):
        return None
    def extra_guard(write, source, guard):
        if not write.complete or not same_block(source, write.site) or position(source) <= position(write.site):
            return None
        release = index.guards[write.id]
        gate = factor(substitute(guard, write.channel, write.start))
        for term in terms(gate, 'and'):
            if bool_test(term) and term.key() not in required(release) and combine('and', release, term).key() == gate.key():
                return term
        return None

    mode = extra_guard(edge, site, control)
    if not mode:
        return None
    for writer in index.writers[target.casefold()]:
        if (writer['controller'].casefold() != edge.channel or writer['step'] == edge.start
                or writer['operation'] != site['kind'] or writer['level'] is not asserted(site)
                or not writer['guard_complete']):
            continue
        for other in index.index.outgoing.get((edge.channel, writer['step']), ()):
            if other.body != edge.body:
                continue
            peer = extra_guard(other, writer['source'], source_condition(writer['guard']))
            if peer and peer.key() == mode.key():
                return dict(signal=target, when=mode.text(), source=source_location(site),
                            matching_write=other.id, matching_coil=writer['source'])
    return None


def permission_consumers(index, edge, write):
    tag, level = write['signal'].casefold(), write['level']
    literal = source_condition(write['signal'])
    lit = literal.key() if level else negate(literal).key()
    readers = defaultdict(list)
    for ident in write['readers']:
        other = index.index.writes[ident]
        if any(a.key() == lit for a in leaves(index.guards[ident])):
            readers[other.channel, other.site['scope']].append(other)
    def location(source):
        return source['scope'], source['source_line'], source.get('node'), source.get('offset')
    writers = [w for w in index.writers[tag] if w['controller'].casefold() in index.independent_cursors]
    local = {location(w['source']) for w in writers if w['controller'].casefold() == edge.channel}
    receipts = {}
    for writer in writers:
        site = writer['source']
        if location(site) in local:
            continue
        if writer['level'] is level or writer['level'] is None:
            return []
        peer = writer['controller'].casefold()
        reads = readers.get((peer, site['scope']))
        if writer['guard_complete'] and reads:
            receipts[location(site)] = dict(controller=writer['controller'], step=writer['step'],
                reads=sorted(e.id for e in reads), revoke=site, guard=writer['guard'])
    # A scalar comparator on the receiver's coil can be wired in parallel to its step write.
    # It is sufficient for this receipt when that coil itself requires the published level.
    for site, _ in index.releases.coils.get(tag, ()):
        if site['command'] == ('coil_set' if level else 'coil_reset') and location(site) not in local:
            return []
    for exits in readers.values():
        for other in exits:
            for site, guard in index.releases.comparison_coils.get((other.channel, other.start), ()):
                if (location(site) in receipts or site.get('negated') or site.get('coil_edge', 'none') != 'none'
                        or site['command'] != ('coil_reset' if level else 'coil_set') or other.site.get('binding')
                        or (site['scope'], site['network']) != (other.site['scope'], other.site.get('network'))
                        or index.address(site['arguments'], site).casefold() != tag or lit not in required(guard)):
                    continue
                receipts[location(site)] = dict(controller=index.channels[other.channel], step=other.start,
                    reads=[other.id], revoke=source_location(site), guard=guard.text())
    return list(receipts.values())


def published_permissions(index, edge, writes):
    """Require a peer that reads the published level and can revoke it. Preserve record handovers."""
    members = defaultdict(set)
    result = []
    for write in writes:
        _, dot, member = write['signal'].casefold().rpartition('.')
        if dot:
            members[member].add(write['level'])
        consumers = permission_consumers(index, edge, write)
        if not consumers:
            return []
        result.append(dict(write, consumers=consumers))
    # Clearing one record's field and asserting its counterpart transfers state between objects.
    return [] if any(len(levels) > 1 for levels in members.values()) else result


def cursor_advance(index, edge, gate):
    """Prove a resolved cursor write with no step-specific release or secondary operation."""
    site = edge.site
    if ((edge.channel, edge.start) in index.other_step_work or (edge.channel, None) in index.other_step_work
            or site.get('kind') == 'plcopen_partial_st_body'
            or any(site.get(k) for k in ('dependencies', 'output_dependencies', 'exit_timers', 'binding', 'commit'))):
        return None
    detail = dict(write=edge.end, operating_enable=gate.text(), source=source_location(site))
    basis = '本步仅写入后继步号'
    if gate != TRUE:
        shared = index.dispatch_enables.get((edge.body, gate.key()), ())
        adjacent = (*index.index.incoming[edge.channel, edge.start], *index.index.outgoing[edge.channel, edge.end])
        witness = next((e for e in adjacent if e.id != edge.id and e.body == edge.body and e.id in shared), None)
        if edge.id not in shared or not witness:
            return None
        for term in terms(gate, 'and'):
            test = bool_test(term)
            if not test:
                return None
            signal = test[0].casefold()
            if (signal in index.scan.input_addresses or index.external_tasks.ports.port(test[0], 'reply')
                    or any(w['controller'].casefold() != edge.channel for w in index.writers.get(signal, ()))):
                return None
        detail['shared_selector_write'] = witness.id
        basis += '，写步沿用步号选择前的公共运行使能'
    return dict(rule='cursor_advance', kind='其它', text=f'直接转至{edge.end}步', basis=basis, **detail)


def shared_dispatch_keys(index, edge, common):
    dispatch = dispatch_keys(index, edge, common)
    # A pre-selector contact also used by another step as its whole dispatch
    # enable is structural evidence for accounting, including after an unknown entry.
    prefix = index.bound(dict(edge.site, guard=edge.site.get('selector_enable') or 'TRUE'), edge.channel)
    dispatch.update(key for key in required(prefix) if index.selector_uses.get((edge.body, key), set()) - {edge.start})
    return dispatch


def structural_reading(index, edge, gate, effects, common):
    """Return observations separately from a business classification supported by them."""
    state = edge.channel, edge.start
    needed = required(gate)
    timers, blocks = [], []
    for atom in {a.key():a for a in leaves(gate)}.values():
        test = bool_test(atom)
        if not test or not test[1]:
            continue
        tag = test[0]
        for t in index.releases.timers.get(tag.casefold(), ()):
            timers.append(dict(signal=tag, preset=t['preset'], input=t['input'], source=t['source'],
                               required=atom.key() in needed))
        fb = timed_feedback(index, edge, tag, effects)
        if fb:
            blocks.append(dict(fb, required=atom.key() in needed))
    structure = {key: value for key,value in [('timers',timers),('feedback_blocks',blocks),
                  ('selection',list(selection_arms(gate)))] if value}
    def fact(rule, role, text, basis, **detail):
        return structure, dict(rule=rule, kind=role, text=text, basis=basis, source=source_location(edge.site), **detail)
    if (gate == FALSE or edge.start == edge.end or index.index.unresolved.get(state)
            or index.index.unresolved.get((edge.channel, None))):
        return structure, None
    if any(v['role'] in ('actuator_command','source_call') for _,_,v in effects):
        return structure, None
    kinds = {v['kind'] for _,_,v in effects}
    conflict = edge.site.get('write_conflict')
    competitor = index.index.writes.get(conflict)
    same_destination = bool(competitor and competitor.body == edge.body and competitor.start == edge.start and competitor.end == edge.end)
    if not conflict and edge.guard_known and blocks and kinds <= {'coil_write'}:
        stable = [b for b in blocks if b['required'] and b['exclusive'] and not b['bypass'] and b['positive'] and b['activations']]
        enables = {a['signal'].casefold() for b in stable for a in b['activations']}
        if stable and all(v['target'].casefold() in enables for _,_,v in effects):
            tags = '、'.join(b['signal'] for b in stable)
            return fact('stable_feedback','等待',f'等待{tags}稳定确认', '本步使能校验实例，转步必须读取由正预置定时输出驱动的完成位', blocks=stable)
    if ((not conflict or same_destination) and all(v['role']=='timer' for _,_,v in effects) and edge.site.get('kind') != 'native_structured_st'
            and (edge.guard_known or edge.site.get('phase_timer_guard'))):
        delays = [t for t in timers if t['required'] and positive_preset(t['preset'])
                  and len(index.releases.timers[t['signal'].casefold()]) == 1 and t['input']
                  and ('eq',edge.channel,edge.start) in required(source_condition(t['input']))]
        if delays:
            labels = '、'.join(t['signal']+'（'+t['preset']+'）' for t in delays)
            return fact('timed_release','等待','等待定时放行 '+labels,'此写点必经本步使能的正预置 TON 输出', delays=delays, competing_write=conflict)
    if conflict or not edge.guard_known or len(index.index.outgoing[state]) != 1:
        return structure, None
    if not effects and not structure and (advance := cursor_advance(index, edge, gate)):
        return structure, advance
    dispatch = shared_dispatch_keys(index, edge, common)
    contacts = [atom for term in terms(gate, 'and') if term.key() not in dispatch for atom in leaves(term)]
    writes = [(site, control, data) for site, control, data in effects if data['role'] != 'timer']
    literal_writes = any(data['kind'] not in ('coil_set', 'coil_reset') for _, _, data in writes)
    if any(data['role'] != 'signal_write' or asserted(site) is None for site, _, data in writes):
        return structure, None
    pure, side = [], []
    for site, control, data in writes:
        tag = data['target']
        if (not site.get('guard_complete') or site.get('negated') or not same_block(site,edge.site)
                or index.scan.input_addresses.get(tag.casefold()) or index.external_tasks.ports.outputs.get(tag.casefold())
                or index.external_tasks.ports.port(tag, 'send')):
            break
        readers = [w.id for w in index.handoff_consumers.get(tag.casefold(), ()) if w.channel != edge.channel]
        if not readers:
            if not contacts and (flag := post_write_flag(index, edge, site, control, tag)):
                side.append(flag)
                continue
            break
        pure.append(dict(signal=tag, level=asserted(site), source=source_location(site),
                         guard=control.text(), precedes=position(site) < position(edge.site),
                         enabled_on_exit=implies_at(gate, control, *state), readers=sorted(set(readers))))
    if (pure and not contacts and len(pure) + len(side) == len(writes) == len(effects)
            and all(w['enabled_on_exit'] and w['precedes'] for w in pure)
            and all(site.get('coil_edge', 'none') == 'none' for site, _, _ in writes)
            and len({w['signal'].casefold() for w in pure}) == len(pure)
            and (published := published_permissions(index, edge, pure))):
        return fact('publish_permission', '其它', '发布顺控许可',
                    '本步在写步前发布许可，对端有对应电平的读取和撤销写点，写步只需顺控使能',
                    writes=published, side_flags=side)
    if not literal_writes and len(pure) == len(writes):
        entries = index.index.incoming.get(state, ())
        changes = [change for atom in needed.values() if atom.key() not in dispatch
                   and (change := peer_change(index, edge, atom, entries))]
        if changes:
            targets = '、'.join(change['required'] for change in changes)
            return fact('peer_change', '等待', f'等待 {targets}',
                        '前驱写步时信号取相反值，本出口要求其改位，实际写者须按本次放行路径核实', changes=changes)
        if len(writes) != len(effects):
            return structure, None
        same = {(v['signal'].casefold(),v['level']) for v in pure}
        if all(bool_test(a) and (bool_test(a)[0].casefold(), bool_test(a)[1]) in same for a in contacts):
            if pure:
                return fact('signal_handoff','等待','交接'+'、'.join(v['signal'] for v in pure),
                            '本步程序操作限于顺控交接位的条件置复位，对端步序读取这些位。出口核对运行使能或交接位电平', writes=pure)
            if gate != TRUE:
                return fact('dispatch_only','等待',f'按运行使能转步{edge.end}','运行使能成立后，源码只写入下一步')
    return structure, None


def review_structure(structure):
    messages = []
    for arm in structure.get('selection', ()):
        messages.append(f"{arm['bypass']} 时旁路，{arm['selected']} 时另需 {arm['condition']}")
    for t in structure.get('timers', ()):
        if zero_preset(t['preset']):
            messages.append(f"{t['signal']} 预置 {t['preset']}，此定时器没有正延时")
            continue
        messages.append(f"{t['signal']} 预置 {t['preset']}，"+('为必经条件' if t['required'] else '须核对并联放行路径'))
    for b in structure.get('feedback_blocks', ()):
        extra = '，完成位另有并联旁路' if b['bypass'] else ''
        messages.append(f"{b['signal']} 来自 {b['instance']}.{b['output']}（XML {b['source_line']}）{extra}")
    return messages
