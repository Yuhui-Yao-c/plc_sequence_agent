"""Operational readings proved by the wiring of one concrete sequence write."""
import re
from collections import defaultdict

from plc_trace.analysis.boundary_logic import Expr, TRUE, negate
from plc_trace.analysis.branch_semantics import position, same_block, source_location, symbol_reading
from plc_trace.analysis.feedback_successor import implies_at
from plc_trace.analysis.permission_proofs import forwarded_permission, monitored_input
from plc_trace.analysis.wait_conditions import bool_test, leaves, required
from plc_trace.capture.step_discovery import fixed_path
from plc_trace.description.trace_description_report import action_text
from plc_trace.trace.trace_call_evidence import action_specs, device_label, named_arguments


def terms(expr, op):
    return expr.args if expr.kind == op else (expr,)


def reading(rule, kind, text, basis, **evidence):
    return dict(rule=rule, kind=kind, text=text, basis=basis, **evidence)


def scoped_title(edge, effects):
    raw = [edge.site.get('comment', '')]
    raw.extend(site.get('comment', '') for site, _, _ in effects if same_block(site, edge.site))
    titles = set()
    for line in raw:
        text = (line or '').strip().splitlines()
        if len(text) != 1:
            continue
        match = re.fullmatch(r'(?:步\s*|#\s*)?([+-]?\d+)\s*[-—:：>]*\s*(.+)', text[0])
        if match and int(match[1]) == edge.start:
            titles.add(match[2].strip())
    return titles.pop() if len(titles) == 1 else ''


def checked_jump(note, edge):
    title = action_text(note or '', f'{edge.channel}={edge.start}').strip()
    jump = re.fullmatch(r'(?:跳转(?:到|至)?\s*步?\s*|(?:go\s*to|jump\s*to)\s+(?:step\s+)?)([+-]?\d+)', title, re.I)
    if jump and int(jump[1]) != edge.end:
        return reading('literal_destination', '动作', f'跳转步{edge.end}', '按该出口的步号写入值核对原注',
                       original=note, write=edge.end, source=source_location(edge.site))


def bound_axis_reading(index, edge, note, plan):
    if len(plan['phases']) != 1 or len(plan['commands']) != 1 or not note:
        return None
    command = plan['commands'][0]
    if command['call'].casefold() != 'axismove':
        return None
    declaration = symbol_reading(index, command['instance'], edge.site)
    slot = named_arguments(command['target']).get('_position', '')
    if not declaration.get('declaration_line') or not slot.isdecimal():
        return None
    subject = re.split(r'定位|移动|移至|前往|走|下降|上升', note, maxsplit=1)[0]
    def sides(text):
        return set(re.findall(r'(?<![A-Za-z0-9])[A-D](?![A-Za-z0-9])|[左右](?=[侧轴手])', text))
    actual, stated = sides(declaration['text']), sides(subject)
    if len(actual) != 1 or len(stated) != 1 or actual == stated:
        return None
    text = f"{device_label(declaration['text'])}定位至{slot}号位，确认本轴到位"
    plan['phases'][0]['description'] = text
    return reading('bound_axis_identity', '动作', text, '轴调用实参、实例声明和本轴到位反馈确定执行机构',
                   original=note, instance=declaration, feedback=command['feedback'], source=command['source'])


def data_handoff(index, edge, gate, effects):
    if gate != TRUE or not edge.complete or edge.site.get('binding') or index.scan.units.get('clear'):
        return None
    if len(effects) != 1:
        return None
    call, control, data = effects[0]
    if (data['kind'].casefold() != 'clear' or not call.get('guard_complete') or not same_block(call, edge.site)
            or not implies_at(TRUE, control, edge.channel, edge.start)):
        return None
    value = named_arguments(data['target']).get('inout', '')
    matches = [c for c in index.data_copies[edge.site['scope'], edge.site.get('network')]
               if c['copy_from'].casefold() == value.casefold() and c['variable'].casefold() != value.casefold()
               and position(c) < position(call) < position(edge.site)
               and fixed_path(c['variable']) and implies_at(TRUE, index.bound(c, edge.channel), edge.channel, edge.start)]
    if len(matches) == 1:
        copy = matches[0]
        return reading('data_handoff', '动作', f"将{value}移交至{copy['variable']}，清理源记录",
                       '步号比较分别使能数据复制、清理及写步，出口没有额外放行触点',
                       copy=source_location(copy), clear=source_location(call), source=source_location(edge.site))


def conditional_commands(index, edge, effects):
    calls = [e for e in effects if e['role'] == 'actuator_command']
    if not calls:
        return None
    labels = []
    for call in calls:
        operation = {'command': call['kind']}
        actuals = named_arguments(call['target'])
        writes = index.contracts.calls.effects(operation, actuals)
        objects = [actual for actual, *_ in action_specs(operation, actuals, writes)]
        labels.append(call['kind'] + ('（' + '、'.join(objects) + '）' if objects else ''))
    text = '按使能条件调用' + '、'.join(dict.fromkeys(labels)) + f'，核对转步{edge.end}的条件'
    return reading('conditional_command', '动作', text, '本出口的调用有独立使能，实际执行情况待核',
                   source=source_location(edge.site), commands=calls)


def _range_pair(arm):
    """Two directed comparisons around one subject, in either operand order."""
    parts = terms(arm, 'and')
    if len(parts) != 2:
        return None
    sides = []
    for part in parts:
        if part.kind in ('lt', 'gt', 'le', 'ge'):
            a, b = part.args
            op = {'lt':'<', 'le':'<=', 'gt':'>', 'ge':'>='}[part.kind]
        elif part.kind == 'opaque_cmp':
            match = re.fullmatch(r'@condition\(([^<>=()]+?)\s*(<=|>=|<|>)\s*([^<>=()]+?)\)', part.args[0])
            if not match:
                return None
            a, op, b = (v.strip() for v in match.groups())
        else:
            return None
        sides.append((str(a), op, str(b)))
    subjects = {v.casefold() for v in sides[0][::2] if fixed_path(v)} & {
        v.casefold() for v in sides[1][::2] if fixed_path(v)}
    if len(subjects) != 1:
        return None
    subject, = subjects
    bounds = {}
    for a, op, b in sides:
        if a.casefold() == subject:
            name, limit = a, b
            lower = op.startswith('>')
        else:
            name, limit = b, a
            lower = op.startswith('<')
        bounds['lower' if lower else 'upper'] = (limit, '=' in op)
    if len(bounds) == 2:
        return dict(subject=name, **bounds)


def range_checks(gate):
    """A disabled limit belongs only to its own parallel range arm."""
    checks = []
    for term in terms(gate, 'and'):
        if term.kind != 'or' or len(term.args) != 2:
            continue
        for within, bypass in (term.args, term.args[::-1]):
            pair = _range_pair(within)
            if not pair:
                continue
            zeros = terms(bypass, 'and')
            if len(zeros) != 2 or any(a.kind not in ('eq','veq') or str(a.args[1]) not in ('0','0.0') for a in zeros):
                continue
            if {a.args[0].casefold() for a in zeros} == {pair[k][0].casefold() for k in ('lower','upper')}:
                checks.append(dict(pair, predicate=term.text(), key=term.key()))
    return checks


def guarded_requests(edge, gate, effects):
    """Bind the request coil before filtering effects compatible with positive feedback."""
    feedbacks = {test[0].casefold(): test[0] for a in required(gate).values() if (test := bool_test(a)) and test[1]}
    pairs = defaultdict(list)
    for site, control, data in effects:
        if (data['kind'].casefold() != 'coil_set' or not site.get('guard_complete')
                or not same_block(edge.site, site)):
            continue
        command = data['target']
        parts = command.rsplit('.', 2)
        if len(parts) != 3:
            continue
        for atom in required(control).values():
            test = bool_test(atom)
            if not test or test[1] or test[0].casefold() not in feedbacks:
                continue
            response = feedbacks[test[0].casefold()]
            reply = response.rsplit('.', 2)
            # Match distinct command and status substructures of one instance
            # and the same indexed operation. A different device or slot is unrelated.
            slot = re.search(r'\[(\d+)\]$', parts[2])
            answer = re.search(r'\[(\d+)\]$', reply[-1])
            if (len(reply) == 3 and slot and answer and slot[1] == answer[1]
                    and reply[0].casefold() == parts[0].casefold() and reply[1].casefold() != parts[1].casefold()):
                pairs[response].append(dict(instance=parts[0], request=command, feedback=response,
                                             control=control.text(), source=source_location(site)))
    if (pairs and all(len(items) == 1 for items in pairs.values())
            and len({items[0]['request'] for items in pairs.values()}) == len(pairs)):
        return [items[0] for items in pairs.values()]
    return []


def _external_mode(index, edge, gate, title, common):
    if len(title.splitlines()) != 1 or edge.site.get('write_conflict'):
        return None
    for term in terms(gate, 'and'):
        if term.kind != 'or' or len(term.args) != 2:
            continue
        if any(t.key() != term.key() and t.key() not in common for t in terms(gate, 'and')):
            continue
        for normal, bypass in (term.args, term.args[::-1]):
            if not bool_test(bypass):
                continue
            release = [bool_test(a) for a in terms(normal, 'and')]
            if not release or not all(release):
                continue
            mode = negate(bypass)
            trails = {n: index.releases.provenance(n, mode, retained=True) for n, _ in release}
            # A mode-dependent field copy and the opposite bypass must correspond.
            # Also require a source annotation naming a completion/permission.
            if (not all(trail and trail[0].get('when') == mode.text() for trail in trails.values())
                    or not re.search(r'完成|到位|允许|许可|complete|acknowledge', title, re.I)):
                continue
            label = title.removeprefix('等待')
            return reading('mapped_response', '等待', f'等待{label}（{bypass.text()} 时旁路）',
                           '正常放行条件来自设备输入映射，另一并联支路可旁路',
                           normal=normal.text(), bypass=bypass.text(), mappings=trails, source=source_location(edge.site))


def _received_result(index, edge, gate, title):
    deps = edge.site.get('dependencies', ())
    conversions = [d for d in deps if d['kind'] == 'data_eno']
    if not conversions:
        return None
    waiters = {}
    for atom in required(gate).values():
        test = bool_test(atom)
        if not test or not test[1]:
            continue
        name = test[0]
        writes = index.writers.get(name.casefold(), ())
        peers = [w for w in writes if w['level'] is True and w['guard_complete'] and w['controller'].casefold() != edge.channel]
        monitors = [t for t,g in index.releases.watchdogs[edge.channel,edge.start]
                    if negate(atom).key() in required(g)]
        if peers and monitors and not any(w['controller'].casefold() == edge.channel and w['level'] is True for w in writes):
            waiters[name] = dict(producers=peers, monitors=monitors)
    if not waiters:
        return None
    checks = [a for a in required(gate).values() if a.kind in ('lt','le','gt','ge')]
    detail = '、'.join(dict.fromkeys(symbol_reading(index, a.args[0], edge.site)['text'] for a in checks))
    text = '等待' + ('两路' if len(waiters) == 2 and title else '') + ((title or '、'.join(waiters)).removeprefix('等待'))
    if detail:
        text += '并校验' + detail
    return reading('received_result', '等待', text, '出口要求通讯步序完成反馈及结果处理指令的有效输出',
                   feedback=waiters, checks=[a.text() for a in checks], instructions=conversions, source=source_location(edge.site))


def outlet_reading(index, edge, gate, roles, effects, common, note, has_action):
    title = scoped_title(edge, effects) or action_text(note or '', str(edge.start))
    if jump := checked_jump(note or title, edge):
        return jump
    if gate == TRUE and not effects and edge.guard_known and title.startswith('等待'):
        return reading('direct_transition', '动作', f'转步{edge.end}', '该出口在起步选择条件后直接写入下一步',
                       original=note, write=edge.end, source=source_location(edge.site))
    if has_action:
        return None
    if result := data_handoff(index, edge, gate, effects):
        return result
    if result := _received_result(index, edge, gate, title):
        return result
    reads = [d for d in edge.site.get('dependencies', ()) if d['kind'] == 'contact_at_read']
    delays = [t for atom in required(gate).values() if atom.kind == 'signal'
              for t in index.releases.timers.get(atom.args[0].casefold(), ())]
    if reads and len(delays) == 1:
        signals = '、'.join(dict.fromkeys(n for d in reads for n in d['reads']))
        return reading('timed_recheck', '等待', f"定时放行后复核{signals}，转步{edge.end}",
                       '本出口串联定时输出和同网可能改写的触点，采样未区分两次读取',
                       timer=delays[0], reads=reads, source=source_location(edge.site))
    checks = range_checks(gate)
    if checks and all(t.key() in common or t.key() in {a['key'] for a in checks} for t in terms(gate,'and')):
        for a in checks:
            a.pop('key')
            a['declaration'] = symbol_reading(index, index.address(a['subject'], edge.site), edge.site)
        names = '、'.join(a['declaration']['text'] for a in checks)
        return reading('range_with_bypass', '动作', f'核对{names}是否在各自设定范围内（各组上下限均为零时，该组免检）',
                       '出口比较测量值与上下限，每组有独立的零设定旁路', ranges=checks, source=source_location(edge.site))
    if not edge.guard_known:
        return None
    if not any(data['role'] == 'source_call' for _, _, data in effects):
        exchanges = [r['exchange'] for r in roles if r.get('exchange')]
        if exchanges:
            labels = ['等待' + x['peer'] + ('置位' if x['level'] else '复位')
                      + symbol_reading(index, x['signal'], edge.site)['text'] for x in exchanges]
            return reading('same_step_exchange', '等待', '，'.join(labels),
                           '同一步发出的单次请求与对端的条件应答分别控制两侧写步',
                           exchanges=exchanges, source=source_location(edge.site))
        if result := monitored_input(index, edge, gate, common):
            return result
        if result := forwarded_permission(index, edge, gate, common, title):
            return result
    pairs = guarded_requests(edge, gate, effects)
    if pairs:
        rest = {a.key() for a in terms(gate, 'and')} - {Expr('signal',(p['feedback'],)).key() for p in pairs}
        run = required(index.bound(dict(edge.site, guard=edge.site.get('operating_guard') or 'TRUE'), edge.channel))
        # Other necessary signals may be an independent release. Only claim an
        # action-only outlet when the remainder is a shared entry/operating check.
        shared = set.intersection(*(set(required(control)) for site, control, data in effects
                                    if any(source_location(site) == p['source'] for p in pairs)))
        if rest <= (common | set(run) | shared) and not any(
                r['handshake_peers'] or r['peer_step_controller'] for r in roles):
            text = title or '向' + '、'.join(p['instance'] for p in pairs) + '发出请求'
            feedback = ('各组到位' if len(pairs)>1 else '到位') if re.search(r'定位|走.*位|移.*位', text) else '对应反馈'
            return reading('request_feedback', '动作', text + '，确认' + feedback,
                           '本步在反馈未满足时置位同实例同索引的请求，出口要求对应反馈', pairs=pairs, source=source_location(edge.site))
    # A reset downstream of the release is housekeeping. An independent write
    # or opaque call can give the same step an additional responsibility.
    local_writes = [(s, control) for s, control, data in effects if data['role'] == 'signal_write']
    cleanup_only = (not any(data['role'] == 'source_call' for _, _, data in effects)
                    and all(s.get('guard_complete') and implies_at(control, gate, edge.channel, edge.start)
                            for s, control in local_writes))
    if cleanup_only and (result := _external_mode(index, edge, gate, title, common)):
        return result
    acks = [r for r in roles if r['required'] and r.get('ack_release')]
    if acks and cleanup_only:
        acknowledgements = {r['condition']: r['ack_release'] for r in acks}
        peers = '、'.join(dict.fromkeys(w['controller'] for ws in acknowledgements.values() for w in ws))
        purpose = title.removeprefix('等待')
        text = ('等待' + purpose + '，' if purpose else '等待') + peers + '复位' + '、'.join(
            bool_test(a)[0] for a in required(gate).values() if a.text() in acknowledgements)
        return reading('peer_ack', '等待', text, '本线程在前步置位请求，对端有读取和复位写点，出口要求该请求复位',
                       acknowledgements=acknowledgements, source=source_location(edge.site))
    # The same conjunct can be necessary on both sides of a previous write,
    # even if a sibling operand (e.g. a rising contact) is symbolically retained.
    if bool_test(gate) and not title and not effects:
        predecessors = index.index.incoming[edge.channel, edge.start]
        if (predecessors and not index.index.entries.get((edge.channel, edge.start))
                and all(gate.key() in required(index.guards[p.id]) for p in predecessors)):
            text = symbol_reading(index, bool_test(gate)[0], edge.site)['text']
            level = '接通' if bool_test(gate)[1] else '断开'
            return reading('shared_enable', '动作', f'确认{text}{level}，转步{edge.end}',
                           '本出口与已定位的前一步写点共用该使能条件',
                           entries=[p.id for p in predecessors], source=source_location(edge.site))
