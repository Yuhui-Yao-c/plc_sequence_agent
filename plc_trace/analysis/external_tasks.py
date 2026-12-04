"""Bind external device work to its request, normal reply and alternative releases."""
from collections import defaultdict
import re

from plc_trace.analysis.boundary_logic import FALSE, TRUE, combine, compatible, integer, negate, substitute
from plc_trace.analysis.branch_semantics import position, source_location, symbol_reading
from plc_trace.analysis.decision_checks import fault_target
from plc_trace.analysis.device_interfaces import DeviceInterfaces, paired, words
from plc_trace.analysis.device_stages import effective_gate, powered_contacts, predecessors, staged_request, system_flags
from plc_trace.analysis.feedback_successor import implies_at
from plc_trace.analysis.phase_releases import positive_preset
from plc_trace.analysis.wait_conditions import bool_test, factor, leaves, replace_atoms, required
from plc_trace.description.trace_description_report import action_text
from plc_trace.source.plcopen_trace_control import step_comment_text
from plc_trace.source.source_expressions import source_condition


KIND = '第三方动作'
BYPASS = re.compile(r'空跑|屏蔽|旁路|无料|有料|有无产品|have\s*product|dry\s*run|bypass|mask|simulate|skip|hmi\s*close', re.I)


def task_name(reply, edge, accepted):
    if reply['mapping'] and re.search(r'目标到位字|in position', words(reply['label']), re.I):
        text = action_text(step_comment_text(edge.site.get('comment', ''), edge.start, single_step=True),
                           f'{edge.channel}={edge.start}')
        lines = text.splitlines()
        if accepted.kind == 'eq':
            literal = r'\s*=\s*' + re.escape(str(accepted.args[1])) + r'\s*$'
            exact = re.compile(re.escape(reply['signal']) + literal, re.I)
            linked = [exact.sub('', line).strip() for line in lines if exact.search(line)]
            if len(linked) == 1:
                lines = linked
            elif lines:
                lines = [re.sub(literal, '', lines[0])]
        if lines:
            title = re.sub(rf'^\s*(?:步\s*)?{edge.start}(?=\W)\s*[- *:=—]*', '', lines[0]).strip()
            if title and len(title) < 65:
                return re.sub(r'^等待(?!位|点)', '', title)
        return '确认设备到位回执（'+accepted.text()+'）'
    return re.sub(r'完成\s*$', '', reply['label']).strip() or reply['label']


def same_invocation(a, b):
    return a['scope'] == b['scope'] and a.get('binding', ()) == b.get('binding', ())


def writes_value(atom, port, value):
    if test := bool_test(atom):
        return type(value) is bool and test[0].casefold() == port['signal'].casefold() and test[1] == value
    return (atom.kind == 'eq' and atom.args[0].casefold() == port['signal'].casefold()
            and atom.args[1] == value)


class ExternalTasks:
    def __init__(self, index):
        self.index = index
        self.ports = DeviceInterfaces(index)
        self.writes = defaultdict(dict)
        self.unbound_commands = set()
        self.alarms = defaultdict(list)
        for state, effects in index.effects.items():
            for site, gate, effect in effects:
                if effect['role'] != 'signal_write':
                    continue
                port = self.ports.port(effect['target'], 'send')
                raw = str(site.get('value', '')).upper().removeprefix('BOOL#')
                command = site['kind'].casefold()
                value = True if command == 'coil_set' or raw == 'TRUE' else (
                    False if command == 'coil_reset' or raw == 'FALSE' else integer(raw))
                if not site.get('guard_complete'):
                    if port and value is not False:
                        self.unbound_commands.add((site['scope'], site.get('network')))
                    continue
                if port:
                    self.add_write(state, port, site, gate, value)
                elif value is True and not command.startswith('coil_'):
                    self.add_alarm(state, effect['target'], site, gate)
        # A request may follow a string comparison or a conversion. Its wire
        # can still prove the controlling step even when other terms are opaque.
        for rows in index.releases.coils.values():
            for site, gate in rows:
                if site['command'] not in ('coil_set', 'coil_reset') or site.get('negated'):
                    continue
                if gate is None and site.get('protocol_guard'):
                    gate = index.bound(dict(site, guard=site['protocol_guard']), '')
                signal = index.address(site['arguments'], site)
                port = self.ports.port(signal, 'send')
                if gate is None:
                    if port and site['command'] == 'coil_set':
                        self.unbound_commands.add((site['scope'], site.get('network')))
                    continue
                for atom in required(factor(gate)).values():
                    if atom.kind != 'eq' or atom.args[0].casefold() not in index.channels:
                        continue
                    state = atom.args[0].casefold(), atom.args[1]
                    if port:
                        self.add_write(state, port, site, gate, site['command'] == 'coil_set')
                    elif site['command'] == 'coil_set':
                        self.add_alarm(state, signal, site, gate)

    def add_alarm(self, state, signal, site, gate):
        if (any(a.kind == 'signal' and a.args[0].casefold() in self.index.releases.timers for a in leaves(gate))
                and fault_target(self.index, signal, site)):
            self.alarms[state].append((signal, site, factor(substitute(gate, *state))))

    def add_write(self, state, port, site, gate, value):
        key = (site['scope'], position(site), site.get('node'), port['signal'].casefold())
        self.writes[state][key] = dict(port=port, value=value, step=state[1],
                                      source=source_location(site), guard=gate.text())

    def request(self, edge, reply, accepted):
        index = self.index
        step, seen, outlets = edge.start, set(), [edge]
        while step not in seen:
            seen.add(step)
            state = edge.channel, step
            candidates = [w for w in self.writes.get(state, {}).values()
                          if same_invocation(w['source'], edge.site) and paired(w['port'], reply)]
            if step == edge.start:
                candidates = [w for w in candidates if position(w['source']) < position(edge.site) and not (
                    w['value'] == 0 and implies_at(source_condition(w['guard']), accepted, *state))]
            if candidates:
                if len(candidates) != 1:
                    return None
                w, = candidates
                if w['value'] in (None, False):
                    return None
                control = source_condition(w['guard'])
                for e in outlets:
                    if position(w['source']) >= position(e.site):
                        continue
                    gate = index.guards[e.id]
                    readback = any(writes_value(a, w['port'], w['value']) for a in leaves(gate))
                    if step == edge.start:
                        if implies_at(control, accepted, *state):
                            continue
                        gate = replace_atoms(gate, {accepted.key(): True})
                    if (implies_at(gate, control, *state) or
                            (readback and compatible(combine('and', gate, control), *state, check_remaining=True))):
                        return w
                return None
            incoming = predecessors(index, edge, state)
            if not incoming:
                return None
            step = incoming[0].start
            outlets = incoming
            earlier = edge.channel, step
            # A direct request stops at intervening work or a previous acknowledgement.
            if (any(effect['role'] in ('actuator_command','source_call') for _, _, effect in index.effects.get(earlier, ()))
                    or any(self.reply(a) for e in incoming for a in leaves(index.guards[e.id]))):
                return None
        return None

    def reply(self, atom):
        if atom.kind == 'signal' or (atom.kind == 'eq' and type(atom.args[1]) is int):
            return self.ports.port(atom.args[0], 'reply')

    def normal(self, edge, common):
        if edge.end == edge.start or not (edge.guard_known or edge.site.get('phase_timer_guard')):
            return None
        index = self.index
        gate = index.guards[edge.id]
        if not any(self.reply(a) for a in leaves(gate)):
            return None
        state = edge.channel, edge.start
        flags = system_flags(index, edge.site)
        effective = effective_gate(gate, flags, state)
        operating = set(common)
        for key in ('selector_enable', 'operating_guard'):
            operating.update(required(index.bound(dict(edge.site, guard=edge.site.get(key) or 'TRUE'), edge.channel)))
        contacts = powered_contacts(gate, flags, state) if flags else leaves(gate)
        matches, overrides, timers = {}, [], []
        for atom in {a.key(): a for a in contacts}.values():
            if reply := self.reply(atom):
                if atom.key() in common:
                    return None
                request = self.request(edge, reply, atom) or staged_request(self, edge, reply)
                if not request:
                    return None
                matches[atom.key()] = dict(reply=reply, request=request, accepted=atom.text(), task=task_name(reply, edge, atom))
            elif atom.key() not in operating:
                test = bool_test(atom)
                if not test:
                    return None
                name, level = test
                if ('signal', name.casefold()) in flags:
                    continue
                if level and flags and name.casefold() in index.releases.timers:
                    candidates = [timer for timer, _ in index.releases.watchdogs.get(state, ())
                                  if timer['signal'].casefold() == name.casefold() and positive_preset(timer['preset'])]
                    if len(candidates) != 1 or len(index.releases.timers[name.casefold()]) != 1:
                        return None
                    timers.extend(candidates)
                    continue
                label = symbol_reading(index, name, edge.site)['text']
                if not BYPASS.search(words(name)+' '+label):
                    return None
                overrides.append(atom)
        if not matches:
            return None
        without = replace_atoms(effective, dict.fromkeys(matches, False))
        bypass = without != FALSE and compatible(without, *state, check_remaining=True)
        route = 'feedback_or_bypass' if bypass else 'feedback'
        detail = {}
        if flags:
            # Only record a contact as bridged when changing its value can no
            # longer affect release, and it was effective before folding the flags.
            bridged = []
            for key, task in matches.items():
                high, low = {key: True}, {key: False}
                if (implies_at(replace_atoms(effective, high), replace_atoms(effective, low), *state)
                        and not implies_at(replace_atoms(gate, high), replace_atoms(gate, low), *state)):
                    bridged.append(task['accepted'])
            detail.update(system_flags=dict(flags.values()), effective_guard=effective.text(), bypassed_replies=bridged)
            if len(bridged) == len(matches):
                route = 'fixed_bypass'
        if (timers or not edge.guard_known) and not (timers and route == 'fixed_bypass'):
            return None
        if timers:
            detail['release_timers'] = timers
        return dict(tasks=list(matches.values()), route=route, guard=gate.text(),
                    without_feedback=without.text() if bypass else '',
                    mode_conditions=list(dict.fromkeys(a.text() for a in overrides)), **detail)

    def timed(self, edge, known):
        if not (edge.guard_known or edge.site.get('phase_timer_guard')) or edge.end == edge.start:
            return None
        index = self.index
        state = edge.channel, edge.start
        gate = index.guards[edge.id]
        outputs = {a.args[0].casefold(): a for a in leaves(gate) if a.kind == 'signal'}
        routes, matched = [], {}
        for timer, control in index.releases.watchdogs.get(state, ()):
            tag = timer['signal'].casefold()
            if tag not in outputs or not positive_preset(timer['preset']) or len(index.releases.timers[tag]) != 1:
                continue
            missing = [k for k in known if negate(source_condition(k)).key() in required(control)]
            if not missing:
                continue
            enable = combine('and', substitute(control,*state), outputs[tag])
            if not compatible(combine('and', gate, enable), *state, check_remaining=True):
                continue
            alarms = []
            for target, site, alarm in self.alarms.get(state, ()):
                atoms = {a.key() for a in leaves(alarm)}
                if (same_invocation(site, edge.site) and outputs[tag].key() in atoms and
                        compatible(combine('and', alarm, enable), *state, check_remaining=True)):
                    alarms.append(dict(target=target, source=source_location(site), guard=alarm.text(),
                                       required=implies_at(enable, alarm, *state)))
            modes = [a.text() for a in required(control).values() if a.kind == 'signal'
                     and BYPASS.search(words(a.args[0]))]
            routes.append(dict(timer=timer, missing=missing, alarms=alarms, modes=modes, condition=enable.text()))
            matched.update((k,known[k]) for k in missing)
        if not routes or not implies_at(gate, combine('or', *(outputs[r['timer']['signal'].casefold()] for r in routes)), *state):
            return None
        allowed = {a.key() for r in routes for a in leaves(source_condition(r['condition']))}
        alarms = {a['target'].casefold() for r in routes for a in r['alarms']}
        if any(a.key() not in allowed and not (a.kind == 'signal' and a.args[0].casefold() in alarms)
               for a in leaves(gate)):
            return None
        return dict(tasks=list(matched.values()), route='timed', timers=routes, guard=gate.text())

    def readings(self, edges, common):
        normal, known = {}, defaultdict(dict)
        for e in edges:
            if result := self.normal(e, common):
                normal[e.id] = result
                known[e.body].update((t['accepted'], t) for t in result['tasks'])
        for e in edges:
            if e.id not in normal and known.get(e.body) and (result := self.timed(e, known[e.body])):
                earlier = [other.id for other in edges if other.body == e.body and other.end == e.end
                           and position(other.site) < position(e.site)
                           and normal.get(other.id, {}).get('route') == 'fixed_bypass'
                           and normal[other.id].get('effective_guard') == 'TRUE']
                normal[e.id] = dict(result, normal_bypass_writes=earlier) if earlier else result
        for e in edges:
            if detail := normal.get(e.id):
                normal[e.id] = dict(detail, rule='external_task', kind=KIND, text=description(detail,e.end),
                                    basis='本步回执对应同一设备的上游任务请求，按实际写步支路归属',
                                    source=source_location(e.site))
        return normal


def description(detail, end):
    label = '、'.join(dict.fromkeys(t['task'] for t in detail['tasks']))
    if detail['route'] == 'timed':
        variants = []
        for r in detail['timers']:
            time = r['timer']['preset']
            if r['alarms']:
                phrase = f'回执超时（{time}）' + ('，报警' if any(a['required'] for a in r['alarms']) else '，满足报警条件时报警')
            else:
                mode = '、'.join(r['modes'])
                phrase = (mode+' 有效时' if mode else '回执未到，')+f'定时 {time} 放行'
            variants.append(phrase)
        role = '备用超时支路，' if detail.get('normal_bypass_writes') else ''
        return role+label+'，'+'。'.join(variants)+f'，转步{end}'
    if detail['route'] == 'fixed_bypass':
        base = label+'完成回执有常通旁路'
        if detail['effective_guard'] == 'TRUE':
            return base+f'，可直接转步{end}'
        tags = detail['effective_guard']
        for timer in detail.get('release_timers', ()):
            tags = tags.replace(timer['signal'], f"{timer['signal']}（{timer['preset']}）")
        return base+f'，满足 {tags} 时转步{end}'
    if detail.get('bypassed_replies'):
        return label+'，部分回执有常通旁路，有效放行条件为 '+detail['effective_guard']
    if detail['route'] == 'feedback_or_bypass':
        return label+'，按回执或旁路条件放行'
    return label


def shared_task_reading(readings):
    """Summarise only the common task. Keep every candidate outcome for audit."""
    if not readings or not all(r and r.get('rule') == 'external_task' for r in readings.values()):
        return None
    tasks = {t['accepted']: t for r in readings.values() for t in r['tasks']}
    names = '、'.join(dict.fromkeys(t['task'] for t in tasks.values()))
    outcomes = {'feedback': '设备回执', 'feedback_or_bypass': '设备回执或旁路', 'timed': '定时放行', 'fixed_bypass': '常通旁路'}
    labels = '、'.join(dict.fromkeys(outcomes[r['route']] for r in readings.values()))
    return dict(rule='external_task', kind=KIND, route='unresolved', text=names+f'（{labels}，实际路径待辨）',
                basis='候选写点同属外部设备任务，按起始步归属工时', tasks=list(tasks.values()),
                source=next(iter(readings.values()))['source'], alternatives=[
                    dict(write=k, source=r['source'], route=r['route'], guard=r['guard']) for k,r in readings.items()])
