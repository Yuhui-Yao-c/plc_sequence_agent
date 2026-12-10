"""Derive phases from the exact source exit, call instance and handshake ownership."""
import re

from plc_trace.analysis.boundary_logic import TRUE, Expr, combine, compatible, negate, substitute
from plc_trace.analysis.feedback_successor import implies_at
from plc_trace.analysis.process_holds import process_hold
from plc_trace.analysis.wait_conditions import bool_test, factor, leaves, required, operands, without
from plc_trace.description.trace_description_report import action_text
from plc_trace.source.source_expressions import source_condition
from plc_trace.trace.trace_call_evidence import action_details, action_specs, device_label, named_arguments


def capture_boundaries(plan, start, end):
    """Pair each stage with field collection labels; keep its effective scan predicates intact."""
    active = source_condition(start)
    phases = plan['phases']
    for index, phase in enumerate(phases):
        if index == len(phases) - 1:
            yield {**phase, 'capture_start': active.text(), 'capture_end': end}
        else:
            milestone = source_condition(plan[{'before': 'before', 'action': 'done'}[phase['role']]])
            yield {**phase, 'capture_start': active.text(), 'capture_end': milestone.text()}
            active = combine('and', active, milestone)


def command_text(index, c):
    if 'drive' in c:
        return c['drive']['text']
    obj = c['instance']
    def object_note(name):
        root = re.split(r'[.\[]', name, 1)[0]
        scope = c['source']['scope'].partition('::')[0]
        unit = index.scan.programs.get(scope.casefold())
        owner = unit if (unit, root.casefold()) in index.scan.declarations else None
        definition = index.scan.declaration_sites.get(('variable', owner, root.casefold()))
        if definition:
            suffix = name[len(root):].casefold()
            if not suffix:
                return definition[0]['text']
            notes = {v['text'] for v in definition[1].get(suffix, ()) if v['text']}
            if len(notes) == 1:
                return notes.pop()
        return ''
    if c['method'] == 'selected_request_sensor':
        call = {'command': c['call']}
        actuals = named_arguments(c['target'])
        writes = index.contracts.calls.effects(call, actuals)
        phrases = [action_details(actual, mechanism, operation, target, object_note(actual), None)[2]
                   for actual, mechanism, operation, target, _ in action_specs(call, actuals, writes)]
        if phrases:
            return '、'.join(phrases)
    obj = device_label(object_note(obj)) or obj
    position = named_arguments(c['target']).get('_position', '')
    if c['call'].casefold()=='axismove' and re.fullmatch(r'\d+',position):
        return f'{obj}定位至{position}号位'
    if c['method']=='selected_request_sensor':
        return f"{obj}执行换向并确认到位"
    return f"{obj}执行{c['call']}"


def source_plan(index, edge, gate, report, effects):
    channel = index.channels[edge.channel]
    step = edge.start
    selector = Expr('eq', (channel, step))
    base = dict(branch=edge.id, channel=channel, step=step, to=edge.end, source=report['source'],
                exit_guard=combine('and', selector, gate).text())
    calls = [(site, control, data) for site, control, data in effects
             if data['role'] in ('actuator_command', 'source_call')]
    if not calls:
        return None
    contacts = {a.args[0].casefold() for a in leaves(gate) if a.kind == 'signal'}
    required_gate = required(gate)
    resolved, unbound = [], []
    review = []
    for site, control, data in calls:
        drive = data.get('drive')
        if drive:
            feedback = drive['feedback']
            matches = [dict(method='structured_drive', instance=drive['binding']['instance'], target=data['target'],
                            feedback=feedback, ready_when=feedback, requests=[drive['request']], drive=drive,
                            proof=[drive['binding']])] if feedback and feedback.casefold() in contacts else []
        elif data.get('native_bindings'):
            matches = [c for c in data['native_bindings'] if c['feedback'].casefold() in contacts]
        else:
            matches = list(index.contracts.resolve(site, lambda n: index.address(n, site), contacts))
        if len(matches) > 1 and all(c['method'] == 'selected_request_sensor' for c in matches):
            # A ganged actuator may copy one sensor expression to several outputs.
            # Keep every alias the exit explicitly requires for this same command.
            expressions = {source_condition(c['ready_when']).key() for c in matches}
            if len(expressions) == 1:
                matches = [c for c in matches if Expr('signal', (c['feedback'],)).key() in required_gate]
            else:
                matches = []
        elif len(matches) != 1:
            matches = []
        if not matches:
            unbound.append(data)
            continue
        activation = factor(substitute(control, channel, step))
        if not site.get('guard_complete'):
            review.append('命令使能条件不完整')
        for contract in matches:
            done = Expr('signal', (contract['feedback'],))
            resolved.append(({**contract, 'call': data['kind'], 'source': data['source'],
                              'activation': activation.text()}, activation, done))
    if not resolved:
        if report['classification'] == 'mixed':
            return dict(base, review=['本步命令与出口反馈的归属待核'], phases=[])
        return None
    if unbound:
        review.append('同一路径还有未绑定完成反馈的调用')
    if not (report['guard_complete'] or edge.site.get('phase_timer_guard')) or report['competing_write']:
        review.append('出口控制不完整或有竞争写入')
    # An optional parallel command contributes a feedback obligation only while enabled.
    # At least one command must run on every path, with one common activation boundary.
    enables = {a.key(): a for _,a,_ in resolved}
    common = [a for a in enables.values() if implies_at(gate,a,channel,step)
              and all(implies_at(other,a,channel,step) for other in enables.values())]
    if len(common)!=1 or len({d.key() for _,_,d in resolved}) != len(resolved):
        review.append('多个命令的启动边界或反馈归属待核')
    activation = common[0] if common else resolved[0][1]
    # A mode can itself be an OR. When that identical expression is a
    # conjunct of the exit, it is already accounted for by command activation.
    active_terms = activation.args if activation.kind == 'and' else (activation,)
    active_keys = set(required(activation)) | {t.key() for t in active_terms} | {activation.key()}
    completions = []
    local_feedback = {d.args[0].casefold() for _,_,d in resolved}
    for contract, enabled, feedback in resolved:
        when = TRUE if enabled.key()==activation.key() else without(enabled, active_keys)
        contract['when'] = when.text()
        obligation = feedback if when==TRUE else combine('or',negate(when),feedback)
        if any(n.casefold() in local_feedback for n in operands(when)):
            review.append('命令依赖另一个动作反馈，启动顺序待核')
        if not implies_at(gate,obligation,channel,step):
            review.append('完成反馈有并联旁路')
        completions.append(obligation)
    protocol, writers, releases, bypassed = {}, {}, {}, set()
    for item in report['conditions']:
        expr = source_condition(item['condition'])
        peers = item['handshake_peers'] or ([item['peer_step_controller']] if item['peer_step_controller'] else [])
        # A positive write at every possible entry does not prove it stays latched.
        # Recheck the protocol and any intervening opposite writes before dismissing it.
        if not peers and item['at_known_entry'] and expr.kind in ('signal','not'):
            literal = bool_test(expr)
            if literal:
                names = index.handshake(edge, *literal)
                writes = index.writers[literal[0].casefold()]
                revocable = any(w['level'] is not literal[1] and (w['controller'].casefold() != edge.channel
                                or w['step'] == step) for w in writes)
                if revocable:
                    peers = names
        incoming = index.releases.external(edge, expr, item['at_known_entry']) if not peers else None
        if not peers and not incoming:
            continue
        if not item['required']:
            bypassed.add(expr.key())
            continue
        if incoming:
            releases[expr.text()] = incoming
        protocol[expr.key()] = expr
        names = list(operands(expr))
        writers[item['condition']] = [w for n in names for w in index.writers.get(n.casefold(), ())
                                      if w['guard_complete']]
    pre = {k: v for k, v in protocol.items() if k in active_keys}
    post = {k: v for k, v in protocol.items() if k not in pre}
    done = combine('and', *completions)
    mode = without(activation, pre)
    full_active = combine('and', selector, activation)
    boundary = combine('and', full_active, done)
    all_keys = set(active_keys) | set(protocol) | {d.key() for d in completions}
    residual = without(gate, all_keys)
    for term, timer in index.releases.after_timer(residual, done, edge):
        post[term.key()] = term
        releases[term.text()] = timer
    supported = {a.key() for term in post.values() for a in leaves(term)}
    if bypassed - supported:
        review.append('外部许可有并联旁路')
    residual = without(residual, set(post))
    if report['classification'] == 'mixed' and not (post or pre):
        review.append('等待条件缺少独立生产方或尚有替代路径')
    if any(a.kind == 'opaque_cmp' for a in leaves(gate)):
        review.append('出口含未展开条件')
    contracts = [c for c, _, _ in resolved]
    for c, enabled, _ in resolved:
        alternatives = []
        for source, guard, complete in index.feedback_writers[c['feedback'].casefold()].values():
            here = c['source']
            if all(source.get(k) == here.get(k) for k in ('scope','source_line','node','offset','binding')):
                continue
            if complete and not compatible(combine('and', selector, enabled, guard), channel, step, check_remaining=True):
                continue
            alternatives.append(dict(source=source, guard=guard.text(), complete=complete))
        c['other_writers'] = alternatives
    plan = dict(base, commands=contracts, mode=mode.text(), activation=activation.text(), done=done.text(),
                before=combine('and', *pre.values()).text(), after=combine('and', *post.values()).text(),
                remaining=residual.text(), writers=writers, releases=releases, review=sorted(set(review)), phases=[])
    if review:
        return plan

    if not pre and len(post) == 1 and residual == TRUE:
        term, = post.values()
        timer = releases.get(term.text(), {})
        if timer.get('kind') == 'on_delay':
            hold = process_hold(index, edge, activation, boundary, term, timer, contracts)
            if hold:
                plan['process_hold'] = hold
                plan['done'] = combine('and', done, term).text()
                plan['after'] = 'TRUE'
                boundary = combine('and', boundary, term)
                post.clear()

    def add(kind, role, description, start, end):
        plan['phases'].append(dict(id=f'{edge.id}/{role}', kind=kind, role=role, description=description,
                                   start=start, end=end))

    def permit_text(expressions):
        notes = []
        for expr in expressions.values():
            release = releases.get(expr.text(), {})
            if release.get('kind') == 'on_delay':
                delay = release['preset'].split('#', 1)[-1].lower()
                notes.append(f'旁路放行或 {delay} 延时完成' if release['conditional'] else f'{delay} 延时完成')
                continue
            if release.get('kind') == 'input_response':
                label = release['mapping'][0].get('label')
                notes.append(f'设备{label}为{expr.args[1]}' if label else '设备反馈 '+expr.text())
                continue
            entries = writers.get(expr.text(), ())
            # The immediate consuming step may name the granting device more precisely.
            consumed = [w for w in entries if w['controller'].casefold() == edge.channel
                        and w['step'] == edge.end and w['level'] is not None and w.get('comment')]
            for w in consumed or entries:
                if w in consumed or (w['controller'].casefold() != edge.channel and w['level'] is not None):
                    note = action_text(w.get('comment',''), str(w['step'])).strip()
                    if note.startswith(('置位', '复位')):
                        note = note[2:].strip()
                    if note and note not in notes:
                        notes.append(note)
        return '、'.join(notes) if notes else '、'.join(x.text() for x in expressions.values())

    if pre:
        add('等待', 'before', '等待'+permit_text(pre), combine('and', selector, mode).text(), full_active.text())
    desc = action_text(report['comment'], f'{channel}={step}') if report['comment'] else ''
    if not desc or desc.startswith(('等待', '等待位')):
        desc = '，'.join(dict.fromkeys((f"在{c['when']}使能时" if c['when']!='TRUE' else '')
                                     + command_text(index, c) for c in contracts))
    elif len(contracts)==1 and contracts[0]['call'].casefold()=='axismove':
        position = named_arguments(contracts[0]['target']).get('_position', '')
        if re.fullmatch(r'\d+', position) and f'{position}号位' not in desc:
            desc += f'（{position}号位）'
    add('动作', 'action', desc, full_active.text(), boundary.text())
    if post:
        prefix = '轴到位后等待' if all(c['call'].casefold() == 'axismove' for c in contracts) else '动作完成后等待'
        add('等待', 'after', prefix+permit_text(post), boundary.text(),
            combine('and', boundary, *post.values()).text())
    return plan
