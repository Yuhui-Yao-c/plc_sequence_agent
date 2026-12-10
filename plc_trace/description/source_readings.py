"""Describe executable evidence at its own scope: a command, a write or a choice of exits."""
from collections import Counter
import re

from plc_trace.analysis.actuator_interfaces import enabled_on_exit, timer_keys
from plc_trace.analysis.boundary_logic import TRUE, substitute
from plc_trace.analysis.branch_semantics import source_location
from plc_trace.analysis.feedback_successor import implies_at
from plc_trace.analysis.wait_conditions import bool_test, factor, operands, required
from plc_trace.source.source_expressions import required_atoms, source_condition


def drive_reading(edge, gate, effects, duty):
    drives = []
    timers = edge.site.get('exit_timers', ())
    timer_contacts = timer_keys(timers, gate) if timers else set()
    for site, control, data in effects:
        if drive := data.get('drive'):
            drives.append(dict(drive, source=source_location(site),
                               enabled=enabled_on_exit(edge, gate, site, control), guard=data['guard'],
                               after_exit_timers=bool(timer_contacts and timer_contacts <= timer_keys(timers, control)),
                               when_incomplete=data.get('when_incomplete', False)))
    if not drives or duty['kind'] != '动作':
        return None
    phrases = [('未到位时' if d['when_incomplete'] else '' if d['enabled'] else '按支路条件') + d['text'] for d in drives]
    present = {t[0].casefold() for a in required(gate).values() if (t := bool_test(a)) and t[1]}
    done = [d['feedback'] for d in drives if d['feedback'].casefold() in present]
    description = '，'.join(dict.fromkeys(phrases))
    if done:
        description += '，确认' + ('各机构' if len(done) == len(drives) and len(done) > 1 else
                                 '对应机构' if len(done) == len(drives) else '、'.join(done)) + '到位'
    if timers:
        preset = '、'.join(dict.fromkeys(t['preset'] for t in timers if re.fullmatch(r'(?:T|TIME)#[\w.]+', t['preset'] or '', re.I)))
        delay = '定时放行' + (f'（预置 {preset}）' if preset else '')
        if all(d['after_exit_timers'] for d in drives):
            description = delay + '后，' + description
        else:
            description += '，' + delay
        cleared = {d['target'].casefold() for site, control, d in effects if d['kind'] == 'coil_reset'
                   and (site['guard'] == edge.site['guard'] or implies_at(gate, control, edge.channel, edge.start))}
        if all(d['request'].casefold() in cleared for d in drives):
            description += '后撤销启动指令'
    return dict(rule='structured_actuation', kind=duty['kind'], text=description,
                basis='本步请求写入已绑定设备控制块的输入，反馈及定时条件按本出口的必要触点核对',
                source=source_location(edge.site), drives=drives, done=done, exit_timers=timers)


def retained_reading(edge, report):
    """Use the observed level as the boundary, even when several writers can release it."""
    flows = report.get('retained_signals', ())
    if (len(flows) != 1 or report.get('reading') or report.get('decision')
            or report.get('phase_plan', {}).get('phases') or report['compatible_effects']
            or not edge.complete or report['classification'] != 'review'):
        return
    flow, = flows
    if 'level_already_checked' in flow['gaps']:
        return
    name = flow['signal']
    level = '置位' if flow['required_level'] else '复位'
    proven = flow['status'] == 'peer_release'
    routes = flow['exchanges']
    lines = [s['writer']['source']['source_line'] for s in flow['requests']]
    if routes:
        replies = '、'.join(dict.fromkeys(r['reply'] for r in routes))
        lines.extend(r['reset_line'] for r in routes)
        basis = f'写步要求 {name} {level}。{replies} 接至同一线圈，通信地址和本次回执的对应关系待核'
        if any(r['alternatives'] for r in routes):
            basis += '。另有并联放行路径'
    elif flow['peers']:
        peers = '、'.join(dict.fromkeys(p['writer']['controller'] for p in flow['peers']))
        lines.extend(p['writer']['source']['source_line'] for p in flow['peers'])
        basis = (f'前驱各路径均发出请求，{peers} 读取请求后写回，当前出口要求 {name} {level}' if proven
                 else f'写步要求 {name} {level}。{peers} 存在读取和写回路径，本次请求与写回关系待核')
    else:
        return
    text = f'等待 {name} {level}'
    wording = []
    if routes:
        for route in routes:
            lines.extend(c['line'] for c in route['outbound'] + route['inbound'])
            lines.extend(c['line'] for c in route['alternatives'] if c.get('line'))
        # Wording only. Never use a device title to infer who released the bit.
        note = report.get('comment', '')
        title = re.fullmatch(r'等(?:待)?([^\n，。；]{2,30})完成', note)
        if title:
            text = f'{title[1]}，核对 {name} {level}'
            wording.append(dict(text=note, line=edge.site['source_line'], source='本写点网段'))
        if any(r['alternatives'] for r in routes):
            text += '（含并联复位支路）' if level == '复位' else '（含并联置位支路）'
    return dict(rule='retained_release', kind='等待', text=text, basis=basis, wording_refs=wording,
                source=source_location(edge.site), related_lines=sorted(set(lines)), proven=proven)


def pending_peer_reading(index, edge, gate, report):
    """Describe the proven release polarity without asserting an unproved writer guard."""
    if (not report['duty']['flow_default'] or report['compatible_effects']
            or not report['guard_complete'] or report.get('reading')):
        return
    controls = [c for c in report['conditions'] if not c['at_known_entry']]
    if len(controls) != 1 or not controls[0]['required']:
        return
    term = next((a for a in required(gate).values() if a.text() == controls[0]['condition']), None)
    if not term or not (test := bool_test(term)):
        return
    tag, level = test
    writers = index.writers.get(tag.casefold(), ())
    before = {p.start for p in index.index.incoming[edge.channel, edge.start]}
    issued = [w for w in writers if w['controller'].casefold() == edge.channel
              and w['step'] in before and w['level'] is (not level)]
    peers = [w for w in writers if w['controller'].casefold() != edge.channel and w['level'] is level]
    if not issued or not peers or all(w['guard_complete'] for w in issued + peers):
        return
    return dict(rule='pending_peer_level', kind='等待', text=f"等待 {tag} {'置位' if level else '复位'}",
                basis='写步要求该触点满足指定电平。前步与对端存在相反写点，写入使能尚未完全解析',
                source=source_location(edge.site), candidate_writers=[w['source'] for w in issued + peers])


def routing_description(edges, channel, step):
    """Name a choice only when concrete exits in one caller test different process operands."""
    if len({e.end for e in edges}) < 2 or len({e.body for e in edges}) != 1:
        return None
    conditions = []
    refs = {}
    for edge in edges:
        gate = factor(substitute(source_condition(edge.site['guard']), edge.site.get('selector') or channel, step))
        operating = source_condition(edge.site.get('operating_guard') or 'TRUE')
        symbols = {s for s in operands(gate) if s.casefold() != channel.casefold()} - set(operands(operating))
        conditions.append((gate, symbols))
        refs[edge.id] = dict(to=edge.end, guard=edge.site['guard'], source=source_location(edge.site))
    # An identically wired enable is not a branch selector. Also retain variables
    # compared with different constants even when every branch reads them.
    uses = Counter(s for _, symbols in conditions for s in symbols)
    varying = {s for s, n in uses.items() if n < len(edges)}
    atoms = [{k:a for k,a in required(gate).items()} for gate,_ in conditions]
    shared = set.intersection(*(set(a) for a in atoms))
    for items in atoms:
        varying.update(s for k,a in items.items() if k not in shared for s in operands(a) if s in uses)
    if not varying:
        return None
    symbols = sorted(varying, key=lambda s: (-uses[s], s.casefold()))
    names = '、'.join(symbols[:3]) + ('等' if len(symbols) > 3 else '')
    destinations = '、'.join(str(n) for n in sorted({e.end for e in edges}))
    summary = f'依据{names}的分支条件选择步{destinations}'
    selectors = []
    for edge, (gate, _) in zip(edges, conditions):
        unique = [test[0] for atom in required(gate).values() if (test := bool_test(atom)) and test[1] and uses[test[0]] == 1]
        if len(unique) != 1:
            break
        selectors.append((edge.end, unique[0]))
    if len(selectors) != len(edges) or len({e.end for e in edges}) != len(edges) or len(edges) > 8:
        selectors = []
    if selectors:
        summary = '按出口条件分流，' + '，'.join(f'步{end}需{signal}' for end, signal in sorted(selectors))
    return dict(rule='source_routes', text=summary, symbols=symbols, selectors=sorted(selectors),
                basis='同一起始步在同一程序体内有不同的条件写点', routes=refs,
                source=source_location(edges[0].site))


def outlet_description(edge, info, duty, siblings):
    """A literal description when the branch itself carries the process evidence."""
    if (not duty or info.get('description') or edge.site.get('write_conflict') or
            set(info.get('source_issues', ())) - {'unresolved_guard'}):
        return None
    selector = edge.site.get('selector') or edge.channel
    gate = factor(substitute(source_condition(edge.site['guard']), selector, edge.start))
    linked = info.get('linked_commands', ())
    writes = []
    for command in linked:
        # Commands in another arm or assigned after the step write are not a
        # description of what this exit did. A wired MOVE.ENO identifies the producer.
        if (command.get('command') != 'move_write' or not command.get('guard_complete')
                or command.get('network') != edge.site.get('network') or command.get('scope') != edge.site['scope']
                or command.get('source_line', 0) >= edge.site['source_line']):
            continue
        token = f"@wired_output(MOVE#{command.get('node')}.ENO)"
        atoms = required_atoms(gate, {'opaque_cmp'})
        if any(a.args[0].casefold() in (token.casefold(), f'@condition({token})'.casefold()) for a in atoms.values()):
            writes.append(command)
    if writes:
        phrase = '，'.join(f"将{c['arguments']}置为{c['write_value']}" for c in writes)
        return dict(rule='source_write', kind=duty['kind'], text=f'{phrase}，转步{edge.end}',
                    basis='该数据写入的执行输出直接参与本出口的串联放行', source=source_location(edge.site),
                    data_writes=[dict(target=c['arguments'], value=c['write_value'], source=source_location(c)) for c in writes])
    if not edge.guard_known or linked:
        return None
    if gate == TRUE:
        return None
    terms = list(gate.args) if gate.kind == 'and' else [gate]
    # Prefer the conditions that distinguish this outlet from sibling writes.
    other = [factor(substitute(source_condition(e.site['guard']), e.site.get('selector') or e.channel, e.start))
             for e in siblings if e.id != edge.id]
    common = set.intersection(*(set(required(g)) for g in other)) if other else set()
    selected = [t for t in terms if t.key() not in common and list(operands(t))] or terms
    selected.sort(key=lambda t: len(t.text()))
    shown = [t for t in selected if len(t.text()) <= 75][:3]
    if not shown:
        return None
    checks = ' 且 '.join(t.text() if t.kind != 'or' else f'（{t.text()}）' for t in shown)
    whole = {t.key() for t in shown} == {t.key() for t in terms}
    phrase = f'{checks} 时转步{edge.end}' if whole else f'转步{edge.end}的放行条件含{checks}'
    return dict(rule='source_exit_gate', kind=duty['kind'], text=phrase,
                basis='按本出口实际写步使能和触点极性描述', guard=edge.site['guard'], source=source_location(edge.site))
