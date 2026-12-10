"""Resolve a normal request/return path separately from a parallel override.

Only executable guards, storage and source identities take part. A success
wire proves ordering, never that a particular scan took that path.
"""
from plc_trace.analysis.branch_semantics import source_location
from plc_trace.analysis.feedback_successor import implies_at
from plc_trace.analysis.boundary_logic import TRUE, combine, negate
from plc_trace.analysis.structural_releases import shared_dispatch_keys as dispatch_keys
from plc_trace.analysis.wait_conditions import bool_test, required, without
from plc_trace.source.source_expressions import source_condition


def _coinitialization(storage, access, signal, cursors):
    """An aggregate clear outside these steps is still a possible reset."""
    if (access['kind'] != 'call_argument' or access.get('call', '').casefold() != 'clear'
            or not signal.casefold().startswith(access['target'].casefold() + '[')):
        return False
    stores = storage.bank_initializers.get((access['fragment'], access['ordinal']), {})
    return all((pair := stores.get(channel)) and pair[1] is not None and pair[1] not in steps
               for channel, steps in cursors.items())


def _alternate(expr, key):
    return (expr.kind == 'or' and any(a.key() == key for a in expr.args)
            or expr.kind in ('and', 'or') and any(_alternate(a, key) for a in expr.args))


def _parallel_selector(index, storage, edge, arm, cursors):
    # An arbitrary OR of independent device replies is not a mode bypass.
    name, high = bool_test(arm)
    key = name.casefold()
    if index.external_tasks.ports.port(key, 'reply'):
        return
    if (index.operand_type(name, edge.site) != 'BOOL' or key in index.scan.input_addresses
            or index.writers.get(key) or index.releases.provenance(name)
            or any(not _coinitialization(storage, a, name, cursors) for a in storage.accesses(key))):
        return
    for other in index.possible_readers[key, high]:
        if other.channel != edge.channel or other.start == edge.start or not other.complete:
            continue
        if _alternate(index.guards[other.id], arm.key()):
            return other.id


def acknowledgement(index, storage, edge, flow, bypass):
    if (not edge.complete or edge.site.get('write_conflict') or len(index.index.outgoing[edge.channel, edge.start]) != 1
            or len(flow['peers']) != 1 or flow['exchanges'] or not flow['requests']):
        return
    # Each tolerated gap must be discharged below with a positive proof.
    if set(flow['gaps']) - {'observation_step_write', 'local_release', 'unresolved_peer_enable',
                            'additional_access', 'call_argument'}:
        return
    peer, = flow['peers']
    writer = peer['writer']
    remote = writer['controller'].casefold()
    signal, high = flow['signal'], flow['required_level']
    key = signal.casefold()
    if (not peer['mandatory'] or key in index.scan.input_addresses
            or (not writer['guard_complete'] and not writer.get('after_exit'))):
        return
    if index.external_tasks.ports.port(key, 'send') or index.external_tasks.ports.port(key, 'reply'):
        return
    for store in index.writers[key]:
        if store['controller'].casefold() != edge.channel:
            continue
        if store['level'] is None or (store['level'] is high and store.get('after_exit') != edge.id):
            return
        if store['step'] == edge.start and store.get('after_exit') != edge.id:
            return
    cursors = {edge.channel: {edge.start, edge.end, *(s['writer']['step'] for s in flow['requests'])},
               remote: {writer['step']}}
    if any(not _coinitialization(storage, a, signal, cursors) for a in flow['other_accesses']):
        return
    guard = index.guards[edge.id]
    literal = source_condition(signal)
    normal = literal if high else negate(literal)
    expected = normal
    alternative = None
    if bypass is not None:
        other = _parallel_selector(index, storage, edge, bypass, cursors)
        if not other or bool_test(bypass)[0].casefold() == key:
            return
        expected = combine('or', normal, bypass)
        alternative = dict(condition=bypass.text(), also_used_at=other)
    common, _ = index.entry_checks(edge.channel, edge.start)
    if without(guard, common | dispatch_keys(index, edge, common)).key() != expected.key():
        return
    peer_write = index.index.writes.get(writer.get('after_exit'))
    return dict(signal=signal, normal=normal.text(), level=high, bypass=alternative, outlet=edge.id,
                peer_end=peer_write.end if peer_write else None,
                peer=peer, requests=flow['requests'], initialization=flow['other_accesses'])


def return_reading(index, edge, path):
    effects = index.effects[edge.channel, edge.start]
    # All local operations must be internal cleanup downstream of this very
    # write. Do not discard an unrelated actuator, call or pre-release reset.
    for _, _, effect in effects:
        target = effect['target'].casefold()
        if (effect.get('after_exit') != edge.id or effect['role'] != 'signal_write'
                or effect['kind'] != ('coil_set' if path['level'] else 'coil_reset')
                or target in index.scan.input_addresses or index.external_tasks.ports.port(target, 'send')
                or not any(w['controller'].casefold() == edge.channel and w['level'] is not path['level']
                           for w in index.writers[target])):
            return
    peer = path['peer']['writer']
    verb = '置位' if path['level'] else '复位'
    name = path['signal']
    lines = {peer['source']['source_line'], *(r['writer']['source']['source_line'] for r in path['requests'])}
    lines.update(index.index.writes[r].site['source_line'] for r in path['peer']['reads'] if isinstance(r, str))
    basis = f"前驱发出请求，{peer['controller']} 读取后在 {peer['step']} 步{verb} {name}"
    if effects:
        basis += '。本侧清理接在本次写步成功输出之后'
    if path['bypass']:
        basis += '。另有并联放行条件 ' + path['bypass']['condition'] + '，实际支路未由步号确认'
    if path['initialization']:
        basis += '。另有与步号初始化同段的整组清除'
    return dict(rule='peer_ack', kind='等待', source=source_location(edge.site), basis=basis,
                text=f"等待{peer['controller']}{verb}{name}", related_lines=sorted(lines),
                acknowledgements={path['normal']: [peer]}, handshake=path)


def publication_reading(index, edge, gate, effects, common):
    paths = index.retained.publications.get(edge.id)
    if not paths or len(paths) != 1 or len(effects) != 1 or not edge.complete or edge.site.get('write_conflict'):
        return
    path, = paths
    site, control, effect = effects[0]
    if (effect['role'] != 'signal_write' or effect['target'].casefold() != path['signal'].casefold()
            or not implies_at(control, index.guards[edge.id], edge.channel, edge.start)
            or not any(r['exit'] == edge.id and r['writer']['source'] == effect['source'] for r in path['requests'])
            or len(index.index.outgoing[edge.channel, edge.start]) != 1):
        return
    # A local interlock is not a dispatch enable merely because it precedes
    # both SET and MOVE. Require the same selector at a receiver reading
    # this permission, plus an opposing operating path on another cursor.
    remaining = without(gate, dispatch_keys(index, edge, common))
    write = dict(signal=path['signal'], level=not path['level'], enabled_on_exit=True, precedes=True,
                 source=source_location(site), consumers=[path['peer']['writer']])
    result = dict(rule='publish_permission', kind='其它', source=source_location(edge.site),
                  text='发布顺控许可', basis='同一条件下发许可并写步，后继步单独核对应答',
                  response=path['outlet'], writes=[write])
    if remaining == TRUE:
        return result
    test = bool_test(remaining)
    if not test:
        return
    name, level = test
    key = name.casefold()
    if (index.writers.get(key) or key in index.scan.input_addresses or index.releases.provenance(name)
            or index.operand_type(name, edge.site) != 'BOOL'):
        return
    remote = path['peer']['writer']['controller'].casefold()
    readers = [e.id for e in index.possible_readers[path['signal'].casefold(), not path['level']]
               if e.channel == remote and e.complete and remaining.key() in required(index.guards[e.id])]
    opposite = [e.id for e in index.possible_readers[key, not level]
                if e.channel not in (edge.channel, remote) and e.complete]
    if not readers or not opposite:
        return
    write['readers'] = readers
    return dict(result, basis='本步与接收侧共用选择条件 ' + remaining.text()
                + '，同一放行条件下发许可并写步，后继步单独核对应答。选择条件也可能抑制发布',
                selector=remaining.text(), consuming_exits=readers, alternate_exits=opposite)
