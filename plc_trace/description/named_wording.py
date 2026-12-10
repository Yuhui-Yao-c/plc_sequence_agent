"""Name operands after selection of a source write. Never rewrite free-form PLC prose."""
from collections import Counter
import re

from plc_trace.analysis.wait_conditions import bool_test, operands
from plc_trace.description.condition_language import render
from plc_trace.description.dispatch_annotations import annotated_description
from plc_trace.source.source_expressions import source_condition
from plc_trace.trace.trace_call_evidence import named_arguments


def _unique(terms):
    by_tag = {t['symbol']:t for t in terms if t}
    counts = Counter(t['label'].casefold() for t in by_tag.values())
    return {key:t for key,t in by_tag.items() if counts[t['label'].casefold()] == 1}


def _permissions(expr, labels):
    """Compress a symmetric two-side permit only with identical subject and polarity."""
    if expr.kind not in ('and', 'or') or len(expr.args) != 2:
        return
    tests = [bool_test(a) for a in expr.args]
    if not all(tests) or tests[0][1] != tests[1][1]:
        return
    matches = [re.fullmatch(r'(.+?)([AB])允许(.+)', labels.get(t[0], '')) for t in tests]
    if not all(matches) or {m[2] for m in matches} != {'A','B'} or len({(m[1],m[3]) for m in matches}) != 1:
        return
    a = matches[0]
    both = '两侧均' if expr.kind == 'and' else '至少一侧'
    verb = '给出' if tests[0][1] else '未给出'
    return f'{a[1]}A、B{both}{verb}{a[3]}许可'


def _predicates(note, lookup):
    exprs = [source_condition(p) for p in note['predicates']]
    terms = _unique(lookup(k) for expr in exprs for k in operands(expr))
    if not terms:
        return
    labels = {k:'“' + v['label'] + '”' + ('' if v['label'].endswith('信号') else '信号') for k,v in terms.items()}
    if len(exprs) == 1 and (pair := _permissions(exprs[0], {k:v['label'] for k,v in terms.items()})):
        return pair, list(terms.values())
    parts = []
    for expr in exprs:
        if (expr.kind in ('veq','vne') and expr.args[0] in labels and
                expr.args[1].upper() in ('TRUE', 'FALSE')):
            high = (expr.args[1].upper() == 'TRUE') == (expr.kind == 'veq')
            phrase = labels[expr.args[0]] + ('置位' if high else '未置位')
        else:
            phrase = render(expr, labels)
        if not phrase:
            return
        parts.append('（' + phrase + '）' if len(exprs)>1 and expr.kind in ('or','xor') else phrase)
    body = '且'.join(parts)
    return note['heading'] + '（' + body + '）', list(terms.values())


def _mode(fact, lookup):
    direct = bool_test(source_condition(fact['direct']))
    mode, start = lookup(fact['selector']), lookup(fact['trigger'])
    if not mode or not start or not direct or direct[0] != fact['selector'] or mode['label'] == start['label']:
        return
    trigger = fact['trigger']
    if fact['condition'] == trigger:
        edge = '接通'
    elif fact['condition'].casefold() in {f'rising({trigger})'.casefold(), f'@condition(rising({trigger}))'.casefold()}:
        edge = '上升沿'
    else:
        return
    on, off = ('启用', '未启用') if direct[1] else ('未启用', '启用')
    a, b = mode['label'], start['label']
    prefix = ''
    if mode['source'] == start['source'] == '数组总注释':
        left, _, ma = a.rpartition('（通道')
        right, _, mb = b.rpartition('（通道')
        if ma and ma == mb:
            prefix, a, b = '通道' + ma[:-1] + '，', left, right
    return f'{prefix}“{a}”{on}时直接转步，{off}时检查“{b}”信号{edge}', [mode, start]


def _drives(fact, names):
    drives = fact['drives']
    if not all('binding' in d and 'operation' in d for d in drives):
        return
    choices = [names.drive(d) for d in drives]
    eligible = _unique(t for t,_ in choices)
    feedback_names = {}
    terms, messages, before, after = [], [], [], []
    for d, (term, direction) in zip(drives, choices):
        prefix = '未到位时' if d['when_incomplete'] else '' if d['enabled'] else '按支路条件'
        before.append(prefix + d['text'])
        text = d['text']
        if term:
            # Avoid losing two distinct actuators when the original template de-duplicated labels.
            if term['symbol'] not in eligible:
                # Distinguish duplicate object labels without trusting a copied suffix.
                member = term['symbol'].rsplit('.',1)[-1]
                stem = re.sub(r'\d+$', '', term['label'])
                term = dict(term, label=f"{stem}（{member}）")
                messages.append(f"{term['symbol']} 与本步其它机构同名，保留成员号")
            operation = d['operation']
            if direction:
                operation = f"发出{direction['label']}指令"
                terms.append(direction)
            elif d['binding'].get('family') == 'valve' and operation in ('执行R向指令','执行V向指令'):
                messages.append(f"{d['request']} 的方向缺少一致的接线证据，保留端口代号")
            elif d['feedback'] and operation == f"换向至 {d['feedback']} 对应位置":
                # Feedback pin is known, mechanical direction is not.
                pin = d['feedback']
                feedback = names.resolve(pin, d['source'].get('program', ''))[1]
                position = re.fullmatch(r'在(.{1,10}位)(?:（[^）]*）)?', feedback['label']) if feedback else None
                if position:
                    terms.append(feedback)
                    operation = '换向至' + position[1]
                else:
                    operation = f"换向至 {pin.rsplit('.',1)[-1]} 对应位置"
            text = term['label'] + operation
            terms.append(term)
            if d['feedback']:
                feedback_names[d['feedback']] = term['label'] + (direction['label'] if direction else '')
        if parameter := names.parameter(d):
            if text.endswith(d['operation']):
                # The declaration identifies a position parameter. Its prose may have
                # been copied from a different station and cannot prove the destination.
                text = text.removesuffix(d['operation']) + '按目标位置参数定位'
                terms.append(parameter)
        if d['feedback'] and d['feedback'] in fact.get('done', []) and d['feedback'] not in feedback_names:
            # The retained feedback must be bound to this same command and position.
            match = re.fullmatch(r'(.+?)(?:请求)?定位至(\d+)号位', text)
            if match and re.search(r'[\u3400-\u9fff]', match[1]) and d['feedback'].endswith(f'[{match[2]}]'):
                label = f'{match[1]}{match[2]}号位'
                feedback_names[d['feedback']] = label
                terms.append(dict(symbol=d['feedback'], label=label, source='本步定位请求与反馈',
                                  lines=[d['source']['source_line'],d['binding']['line']]))
        after.append(prefix + text)
    old = '，'.join(dict.fromkeys(before))
    new = '，'.join(dict.fromkeys(after))
    if terms and old and len(set(before)) <= len(set(after)) and fact['text'].count(old) == 1:
        text = fact['text'].replace(old, new, 1)
        done = fact.get('done', [])
        if done and len(done) < len(drives) and all(k in feedback_names for k in done):
            original = '确认' + '、'.join(done) + '到位'
            summary = '确认第' + '、'.join(str(i) for i,d in enumerate(drives,1) if d['feedback'] in done) + '项到位'
            if len(set(after)) == len(drives) and len(done) >= 3:
                text = text.replace(original, summary, 1)
            else:
                text = text.replace(original, '确认' + '、'.join(feedback_names[k] for k in done) + '到位', 1)
        return text, terms, messages


def _generated(fact, frame, names, lookup, original):
    rule = fact.get('rule')
    if rule == 'mode_dispatch':
        return _mode(fact, lookup)
    if rule == 'structured_actuation' and original == fact['text']:
        return _drives(fact, names)
    if rule == 'timed_release' and len(fact['delays']) == 1:
        delay, = fact['delays']
        literal = re.fullmatch(r'(?:T|TIME)#(\d+(?:\.\d+)?)(MS|S|M|H)', delay['preset'], re.I)
        if literal and delay.get('required') and original == fact['text']:
            unit = {'MS':'毫秒', 'S':'秒', 'M':'分钟', 'H':'小时'}[literal[2].upper()]
            term = dict(symbol=delay['signal'], label='定时放行', source='必要定时输出，预置' + delay['preset'],
                        lines=[delay['source']['source_line']])
            return f'等待定时器达到预置时间（{literal[1]}{unit}）', [term]
    if rule == 'data_handoff' and not fact.get('member') and original == fact['text']:
        pair = re.fullmatch(r'将(\S+?)移交至(\S+?)，清理源记录', original)
        if pair and (a := lookup(pair[1])) and (b := lookup(pair[2])) and a['label'] != b['label']:
            return f"将“{a['label']}”的记录移交至“{b['label']}”，清理源记录", [a,b]
    if rule == 'shared_enable' and frame:
        if test := bool_test(source_condition(frame['guard'])):
            tag, high = test
            if tag not in original:
                return
            term = lookup(tag)
            if not term:
                term = dict(symbol=tag, label='本步共用使能信号', source='前后写点共用触点',
                            lines=[fact['source']['source_line']])
            level = '接通' if high else '断开'
            return f"确认{term['label']}{level}，转步{frame['end']}", [term]
    if rule not in ('conditional_command','signal_handoff','retained_release','pending_peer_level',
                    'operator_bypass','boolean_inspection','peer_ack','same_step_exchange','publish_permission','peer_change'):
        return
    tags = set()
    if frame:
        tags.update(operands(source_condition(frame['guard'])))
        tags.update(c['instance'] for c in frame['commands'] if c.get('instance'))
        tags.update(w['target'] for w in frame['writes'] if w.get('target'))
    tags.update(w['signal'] for w in fact.get('writes', ()) if w.get('signal'))
    tags.update(c['signal'] for c in fact.get('changes', ()) if c.get('signal'))
    if rule == 'conditional_command':
        for command in fact['commands']:
            tags.update(named_arguments(command['target']).values())
    if fact.get('selector'):
        tags.add(fact['selector'])
    if rule in ('publish_permission', 'signal_handoff'):
        writes = fact.get('writes', ())
        if len(writes) == 1 and (tag := writes[0].get('signal')):
            term = lookup(tag)
            verb = '置位' if writes[0].get('level') else '复位'
            if term and original == verb + tag:
                return verb + '“' + term['label'] + '”信号', [term]
    matches = [t for k in sorted(tags) if '[' in k and k in original and (t := lookup(k))]
    terms = _unique(matches)
    if rule in ('peer_ack', 'same_step_exchange'):
        writers = [w for v in fact.get('acknowledgements', {}).values() for w in v]
        writers.extend(e['request'] for e in fact.get('exchanges', ()) if e.get('request'))
        writers = [w for w in writers if w.get('controller') and w.get('source', {}).get('source_line')]
        channels = {w['controller'] for w in writers}
        roots = {k.partition('[')[0] for k in channels}
        for w in writers:
            tag = w['controller']
            if len(roots) == 1 and (m := re.fullmatch(r'\w+\[(\d+)\]', tag)):
                lines = [p['source']['source_line'] for p in writers if p['controller'] == tag]
                terms[tag] = dict(symbol=tag, label=f'步序通道{m[1]}', source='对端写入步序', lines=lines)
    for t in matches:
        if t['symbol'] not in terms:
            related = [v['symbol'] for v in matches if v['label'].casefold() == t['label'].casefold()]
            suffix = t['symbol']
            if len({re.sub(r'\[\d+\]', '[]', s) for s in related}) == 1:
                suffix = '下标' + '、'.join(re.findall(r'\[(\d+)\]', t['symbol']))
            terms[t['symbol']] = dict(t, label=t['label'] + '（' + suffix + '）')
    if not terms:
        return
    used = []
    def target(m):
        if item := terms.get(m[0]):
            used.append(item)
            return item['label'] if item['source'] == '对端写入步序' else '“' + item['label'] + '”'
        return m[0]
    # Match complete addresses, never a prefix of a larger member or a nested subscript.
    out = _ADDRESS.sub(target, original)
    if used and rule == 'conditional_command':
        for command in fact.get('commands', ()):
            if command.get('role') == 'actuator_command' and command.get('kind'):
                block = command['kind'] + '（“'
                out = out.replace('调用' + block, '控制（“').replace('、' + block, '、（“')
    if used:
        return out, used


_ADDRESS = re.compile(r'(?<![a-zA-Z0-9_.\[])[A-Za-z_]\w*?(?:\[-?\d+\])(?:\.\w+?\[-?\d+\])*(?![a-zA-Z0-9_.\[\]])')


def name_description(info, names, frame):
    if not names or info.get('named_wording') or not (original := annotated_description(info)):
        return
    note = info.get('dispatch_annotation', {})
    fact = info.get('outlet_reading', {})
    source = (frame or {}).get('source') or fact.get('source', {})
    scope = source.get('program','')
    def lookup(tag):
        return names.resolve(tag, scope)[1]
    result = None
    if note.get('mode') == 'condition':
        result = _predicates(note, lookup)
    elif note.get('mode') == 'branch' and (profile := info.get('branch_semantic')):
        display = profile.get('display')
        if display and profile.get('symbols') and original.count(display) == 1:
            terms = _unique(lookup(k) for k in profile['symbols'] if k in display and '[' in k)
            used = [terms[m[0]] for m in _ADDRESS.finditer(display) if m[0] in terms]
            if used:
                named = _ADDRESS.sub(lambda m: '“'+terms[m[0]]['label']+'”' if m[0] in terms else m[0], display)
                result = original.replace(display,named,1), used
    elif not note and fact:
        result = _generated(fact, frame, names, lookup, original)
    if result and result[0] != original and len(result[0]) <= max(180, len(original) + 60):
        text, used, *issues = result
        info['named_wording'] = dict(text=text, original=original, terms=used, issues=issues[0] if issues else [])


def naming_evidence(wording):
    lines = [f"名称 {v['symbol']} → {v['label']}（{v['source']}，XML行{'、'.join(map(str,v['lines']))}）"
             for v in wording.get('terms', ())]
    return '\n'.join(dict.fromkeys([*lines, *wording.get('issues', ())]))
