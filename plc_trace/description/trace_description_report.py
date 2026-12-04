"""Format source-backed details for the Trace description report."""

import re
from unicodedata import normalize


_STEP_NUMBER = re.compile(r'^\s*(?:步\s*)?[+-]?\d+\s*[-—:>]\s*')
_STEP_HEADING = re.compile(r'^(?:[^\w\s]|_){2,}\s*[\u3400-\u9fff]{1,3}步\s*(?:[^\w\s]|_){2,}$')
_END_PHASE = re.compile(r'([\u3400-\u9fff]{1,3})(?:完成|结束)')


def _location(data, ref='', *, include_scope=True):
    scope = data.get('scope') or data.get('source_unit') or ''
    routine = data.get('callee_scope') or scope.rsplit('::', 1)[-1]
    line = data.get('callee_line') or data.get('source_line')
    parts = [routine] if routine and include_scope else []
    for label, value in (('网络', data.get('network')), ('XML行', line), ('ST行', data.get('st_line')),
                         ('节点', data.get('callee_node') or data.get('node'))):
        if value:
            parts.append(f'{label}{value}')
    if ref:
        parts.append(ref)
    return f'〔{"，".join(parts)}〕' if parts else ''


def _transition(data):
    target = data.get('to')
    write = data.get('write_value')
    if target is None:
        return f'写步表达式 {write}' if write else '写步目标待核'
    suffix = f'（源码写入 {write}）' if write and str(write) != str(target) else ''
    return f'写入步 {target}{suffix}'


def annotation_supplement(info):
    """Add detail only for short phase notes with a known source scope."""
    text = _STEP_NUMBER.sub('', normalize('NFKC', info['description']).strip())
    heading = _STEP_HEADING.fullmatch(text)
    phase = _END_PHASE.fullmatch(text)
    if not heading and not phase:
        return ''
    refs = set(info.get('description_refs', ()))
    direct = info.get('direct', [])
    origins = [n for n in info.get('start_notes', ()) if n['id'] in refs]
    origins.extend(e for e in direct if e.get('source_id') in refs)
    scopes = {origin.get('scope') for origin in origins}
    if not scopes or None in scopes or '' in scopes:
        return ''
    if phase:
        # The source routine must add a qualifier to the phase's subject.
        # A numbered step or a generic verb by itself gives no such evidence.
        topic = phase[1]
        names = [''.join(re.findall(r'[\u3400-\u9fff]+', scope.rsplit('::', 1)[-1])) for scope in scopes]
        if not any(name.endswith(topic) and len(name) > len(topic) for name in names):
            return ''
    if len(scopes) != 1 or info.get('relation') == 'ambiguous_scope':
        return '例程归属待核'
    scope, = scopes
    routine = scope.rsplit('::', 1)[-1]
    label = f'例程 {routine}'
    path = info.get('candidate_path', []) if not direct else []
    edges = direct or path[:1] or info.get('start_state_writes', [])
    source_ids = {origin.get('source_id') for origin in origins} - {None, ''}
    branches = [edge for edge in edges if edge['scope'] == scope and edge.get('source_id') in source_ids]
    if len(branches) != 1:
        return label + _location(origins[0], origins[0].get('id', ''), include_scope=False)
    branch, = branches
    if path:
        steps = ' → '.join(str(step) for step in [branch['from'], *(edge['to'] for edge in path)])
        label += f'。源码候选路径 {steps}，起始分支{_transition(branch)}'
    else:
        label += f'。本步{_transition(branch)}'
    if guard := branch.get('guard'):
        label += f'。条件 {guard}'
    if branch.get('guard_complete') is False:
        label += '。门控待核'
    return label + _location(branch, include_scope=False)


def _command_text(command, arguments, value=None):
    if value is not None and value != '':
        return f'指令写入 {arguments} := {value}'
    operations = {'coil_set': '置位', 'coil_reset': '复位', 'coil_write': '写入', 'coil_connected': '关联线圈'}
    if command in operations:
        return f'{operations[command]} {arguments}'
    return f'调用 {command}({arguments})'


def _fact_text(item):
    category, data = item['category'], item['data']
    guard = ''
    if category in {'current_command', 'guarded_call', 'related_call'}:
        detail = _command_text(data['command'], data['arguments'], data.get('write_value'))
        if category == 'related_call':
            detail = '关联调用上下文，' + detail
        guard = data.get('guard')
    elif category == 'bound_write':
        detail = f'实参绑定 {data["formal"]} = {data["actual"]}。' + _command_text(data['write'], data['target'])
        guard = data.get('bound_guard')
    elif category in {'step_condition', 'direct_control', 'candidate_path', 'control_context'}:
        role = {'step_condition': '本步条件', 'direct_control': '源码直跳',
                'candidate_path': '源码候选分支', 'control_context': '相邻控制上下文'}[category]
        detail = f'{role}，步 {data["from"]} {_transition(data)}'
        guard = data.get('guard')
    elif category == 'action_anchor':
        detail = f'动作对象 {data["object"]} = {data["actual"]}'
        if doc := data.get('object_documentation'):
            detail += f'。名称依据 {doc}'
    elif category in {'annotated_mapping', 'naming_analogy'}:
        role = '命名类比' if category == 'naming_analogy' else '同对象注释'
        detail = f'{role}，{data["target"]} 参考 {data["example_symbol"]}'
        if example := data.get('example_text') or '、'.join(data.get('mechanism_classes', ())):
            detail += f'「{example}」'
    elif category in {'exact_mapping', 'object_binding'}:
        detail = f'名称依据 {data["symbol"]}「{data["text"]}」'
    elif category in {'start_comment', 'neighbor_comment'}:
        role = '本步注释' if item['local'] else '注释上下文'
        detail = f'{role}「{data["text"]}」'
    elif category == 'timer_alarm':
        detail = f'定时器输出关联报警 {data["target"]}'
    elif category == 'branch_selector':
        signal, = data['condition_symbols']
        paths = [f"{signal}={int(e['required_value'])} 对应出口 {e['to']}"
                 + _location(e, e['source_id'], include_scope=False) for e in data['exits']]
        detail = '本步分支选择条件。' + '。'.join(paths)
    elif category == 'source_step':
        detail = f"起始步 {data['variable']}={data['from']}"
    elif category in ('observed_pair', 'source_branch'):
        return ''  # The Trace pair is already in the report's two label cells.
    else:
        detail = f'源码上下文 {category}'
    if guard:
        detail += f'。条件 {guard}'
    if data.get('guard_complete') is False:
        detail += '。门控待核'
    if item.get('truncated_fields'):
        detail += '。完整字段见源码'
    return detail + _location(data, item['id'])


def action_evidence_text(info, candidate):
    """Resolve each validated clause's references without extending its claims."""
    catalog = {item['id']: item for item in info.get('description_context', {}).get('evidence', ())}
    catalog.update((c['id'], {'id': c['id'], 'category': 'current_command', 'data': c})
                   for c in info.get('b_evidence', ()) if c['id'] not in catalog)
    lines = []
    # Early batches have row-level references only.
    for phrase, refs in candidate.get('clause_evidence') or [('', candidate['refs'])]:
        if phrase:
            lines.append(f'【{phrase}】')
        ordered = {}
        for ref in refs:
            item = catalog.get(ref)
            if item is None:
                continue
            data = item['data']
            dependencies = ('call_ref',) if item['category'] == 'bound_write' else ()
            if item['category'] == 'timer_alarm':
                dependencies = ('timer_ref', 'alarm_ref')
            for key in dependencies:
                if data.get(key) in catalog:
                    ordered[data[key]] = catalog[data[key]]
            ordered[ref] = item
        lines.extend(text for item in ordered.values() if (text := _fact_text(item)))
    return '\n'.join(lines)


def annotation_evidence_text(info):
    """Resolve only the references actually selected for the starting annotation."""
    if fact := info.get('outlet_reading'):
        lines = [fact['basis'] + _location(fact['source'], '、'.join(info['description_refs']))]
        for task in fact.get('tasks', ()):
            request, reply = task['request'], task['reply']
            send = request['port']
            lines.append(f"发令步 {request['step']} 写 {send['signal']} = {request['value']}，设备回执 {task['accepted']}" + _location(request['source']))
            for stage in request.get('preparation', ()):
                lines.append(f"准备回执步 {stage['step']}，{stage['signal']}（{stage['label']}），写点 {stage['write']}" + _location(stage['source']))
            for port in (send, reply):
                route = [p.get('address') or p['signal'] for p in port['mapping']]
                declaration = port.get('declaration_line') or port.get('direction_line')
                lines.append(f"{port['signal']}（{port['label']}）" + (f" XML行{declaration}" if declaration else '') +
                             ('，通讯映射 '+ '、'.join(route) if route else ''))
        for route in fact.get('timers', ()) if fact.get('rule') == 'external_task' else ():
            timer = route['timer']
            lines.append(f"{timer['signal']}，预置 {timer['preset']}，输入 {timer['input']}" + _location(timer['source']))
            lines.extend(f"{a['target']} 受 {a['guard']} 控制" + _location(a['source']) for a in route['alarms'])
        if flags := fact.get('system_flags'):
            constants = '、'.join(f'{name}={str(level).upper()}' for name, level in flags.items())
            lines.append(f"系统触点 {constants}，写步原条件 {fact['guard']}，有效条件 {fact['effective_guard']}")
            for timer in fact.get('release_timers', ()):
                lines.append(f"{timer['signal']}，预置 {timer['preset']}，输入 {timer['input']}" + _location(timer['source']))
        if earlier := fact.get('normal_bypass_writes'):
            lines.append('在前的正常写点可直接放行 '+ '、'.join(earlier))
        if fact.get('without_feedback') and fact.get('route') != 'fixed_bypass':
            lines.append('回执未满足时的旁路条件 '+fact['without_feedback'])
        for route in fact.get('alternatives', ()) if fact.get('rule') == 'external_task' else ():
            lines.append(f"候选写点 {route['write']}，{route['guard']}" + _location(route['source']))
        if original := fact.get('original'):
            if 'write' in fact:
                lines.append(f"原注「{original}」，该出口实际写入 {fact['write']}")
            elif fact.get('instance'):
                lines.append(f"原注「{original}」，轴实例 {fact['instance']['symbol']}，到位反馈 {fact['feedback']}")
        for tag, proof in fact.get('inputs', {}).items():
            endpoint = proof['mapping'][-1]
            lines.append(f"{tag} ← {proof['input']} ← {endpoint['address']}（XML行{endpoint['line']}）")
        for path in fact.get('paths', ()):
            grants = '、'.join(f"{w['controller']}={w['step']}" for w in path['grants'])
            lines.append(f"{grants} 供给 {path['permission']}，本步据此置位 {path['relay']}")
        for x in fact.get('exchanges', ()):
            for w in (x['request'], x['response']):
                lines.append(f"{w['controller']}={w['step']} {'置位' if w['level'] else '复位'} {x['signal']}" + _location(w['source']))
        for path in fact.get('fault_paths', ()):
            for alarm in path['alarms']:
                monitor = alarm.get('monitor')
                delay = f"{monitor['signal']}（预置 {monitor['preset']}）且 " if monitor else ''
                lines.append(f"{delay}{alarm['condition']} 时报警 {alarm['target']}" + _location(alarm['source']))
        for record in info.get('direct', ()) or info.get('start_state_writes', ()):
            lines.append('源码门控 ' + record['guard'] + _location(record))
        return '\n'.join(lines)
    references = info.get('description_refs', ())
    records = {e.get('source_id'): e for e in (*info.get('start_state_writes', ()), *info.get('direct', ()))}
    records.update((n.get('id'), n) for n in info.get('start_notes', ()))
    lines = []
    for ref in references:
        record = records.get(ref, {})
        text = info['description']  # A multi-step source note can contain other branches.
        lines.append(f'起始步原注「{text}」' + _location(record, ref))
    note = info.get('dispatch_annotation', {})
    if note.get('mode') == 'condition':
        for edge in info.get('direct', ()):
            lines.append('本写点的必要条件含 ' + ' 且 '.join(note['predicates']) + _location(edge, edge.get('source_id', '')))
    for option in note.get('options', ()):
        lines.append(f"出口原注「{option['quote']}」对应写步 {option['to']}" + _location(option, option['write']))
    lines.extend(semantic_evidence(info))
    return '\n'.join(dict.fromkeys(lines))


def semantic_evidence(info):
    lines = []
    if candidates := info.get('semantic_candidates'):
        lines.append('起始步描述对应的候选写点 ' + '、'.join(candidates))
    p = info.get('branch_semantic')
    if not p:
        return lines
    lines.append('本写点放行条件 ' + p['guard'] + _location(p['source']))
    for c in p['commands']:
        state = {'enabled':'使能','bypassed':'使能互斥','conditional':'有条件使能','unknown':'使能归属待核'}[c['relation']]
        lines.append(f"{c['instruction']} {state}，指令条件 {c['enable']}，实参 {c['target']}" + _location(c['source']))
    for t in p['timers']:
        lines.append(f"定时输出 {t['signal']}，预置 {t['preset']}，输入 {t['input']}" + _location(t['source']))
    for v in p['symbols'].values():
        if v.get('declaration_line'):
            lines.append(f"变量 {v['symbol']} 原注「{v['text']}」〔XML行{v['declaration_line']}〕")
    if p['completion']:
        lines.append('本步命令的完成反馈 ' + p['completion'])
    return lines


def action_text(text, start):
    """Drop only an explicit heading for this exact step. Keep parallel actions and equipment numbers."""
    heading = re.match(r'^\s*(?:#\s*|步\s*)?([+-]?\d+)\s*(?:[-—:：]|>+)\s*|^\s*步\s*([+-]?\d+)\s*(?=[^\d\s])', text)
    number = start.rpartition('=')[2].strip()
    if heading and re.fullmatch(r'[+-]?\d+', number) and int(heading[1] or heading[2]) == int(number):
        return text[heading.end():].strip() or text
    return text


def _comment_wait(text, start):
    # A complete state label denotes its role. A mention inside a command,
    # alarm, alternative or target position carries no such assertion.
    text = normalize('NFKC', text).strip()
    prefix = re.match(r'^(?:步\s*)?([+-]?\d+)(?:\s*[:—-]\s*|\s+)', text)
    if prefix:
        if prefix[1] != start.rpartition('=')[2].strip():
            return ''
        text = text[prefix.end():].strip()
    text = text.strip('= \t。')
    role = re.fullmatch(r'(待料|堵料)(?:步|状态)?', text)
    if role:
        return role[1]
    if text in ('等待来料', '等待上游供料'):
        return '待料'
    if text == '等待下游接料':
        return '堵料'
    if re.fullmatch(r'等待(?!位|时间|步|状态)[^，,;；。\n！？?]+', text):
        return '等待'
    return ''


def _material_gate(fact, clause, start):
    """Accept a single positive release signal whose own declaration identifies material flow."""
    data = fact['data']
    symbol = clause.get('subject_symbol', '').casefold()
    choices = [x for x in fact.get('subjects', ()) if x['symbol'].casefold() == symbol]
    if len(choices) != 1 or not choices[0].get('label'):
        return '', ''
    guard = data.get('guard', '').casefold()
    terms = [re.sub(r'[()\s]', '', part) for part in re.split(r'\band\b', guard)]
    state = re.sub(r'\s', '', start.casefold())
    if sorted(terms) not in (sorted([state, symbol]), sorted([state, symbol + '=true'])):
        return '', ''
    # The agent interprets the declaration. Validate its two literal citations
    # against this exact signal instead of maintaining equipment or phrase lists.
    flow = clause.get('material_flow')
    if not isinstance(flow, dict) or flow.get('side') not in ('upstream', 'downstream'):
        return '', ''
    label = choices[0]['label']
    peer, transfer = flow.get('peer_quote'), flow.get('handoff_quote')
    if not all(isinstance(q, str) and len(q.strip()) >= 2 and q in label for q in (peer, transfer)):
        return '', ''
    if peer in transfer or transfer in peer:
        return '', ''
    role = '待料' if flow['side'] == 'upstream' else '堵料'
    return role, (f'LLM 判读待核：本步放行条件 {data["guard"]}〔{fact["id"]}〕，'
                  f'变量原注 {choices[0]["symbol"]}「{label}」，交接方「{peer}」，物料交接「{transfer}」')


def waiting_role(info, start, candidate=None, result=None):
    """Return a documented waiting role and its row-local reference."""
    if fact := info.get('outlet_reading'):
        return ('等待', fact['basis']) if fact['kind'] == '等待' else ('', '')
    if info.get('relation') == 'ambiguous_scope' or 'conflicting_comments' in info.get('source_issues', ()):
        return '', ''
    if info.get('description'):
        refs = info.get('description_refs', ())
        role = _comment_wait(info['description'], start) if refs else ''
        return (role, '起始步原注 ' + '、'.join(refs)) if role else ('', '')
    if not candidate or not candidate.get('clause_evidence'):
        return '', ''
    # Only accepted v4 wait clauses about the observed branch qualify.
    # A typed condition check, parallel action or alternate branch is different.
    catalog = {e['id']: e for e in info.get('description_context', {}).get('evidence', ())}
    actions = (result or {}).get('actions') or []
    wait_refs, material = [], []
    for action in actions:
        ref = action.get('source_ref')
        fact = catalog.get(ref, {})
        data = fact.get('data', {})
        if (action.get('condition_use') != 'wait' or not fact.get('local') or
                fact.get('category') != 'step_condition' or not data.get('guard_complete') or
                info.get('relation') != 'direct' or len(info.get('direct', ())) != 1):
            return '', ''
        wait_refs.append(ref)
        material.append(_material_gate(fact, action, start))
    if material and len(set(material)) == 1 and material[0][0]:
        return material[0]
    return ('等待', '已校验的本步等待条件 ' + '、'.join(dict.fromkeys(wait_refs))) if wait_refs else ('', '')
