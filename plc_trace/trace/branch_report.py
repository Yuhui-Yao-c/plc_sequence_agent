"""Create the action-scoped delivery ledger while retaining the measured endpoint ledger."""
import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

from plc_trace.analysis.atomic_boundaries import stable_id
from plc_trace.analysis.branch_semantics import audit_writes
from plc_trace.analysis.external_tasks import shared_task_reading
from plc_trace.description.description_review import prepare_descriptions
from plc_trace.description.source_readings import outlet_description, routing_description
from plc_trace.description.branch_readings import branch_reading, common_reading
from plc_trace.trace.branch_visits import BranchVisits, route_difference
from plc_trace.analysis.phase_coverage import COVERAGE_FILE, FIELDS as COVERAGE_FIELDS, UNPAIRED_FILE, UNPAIRED_FIELDS
from plc_trace.analysis.feedback_successor import implies_at
from plc_trace.capture.write_index import write_index
from plc_trace.description.dispatch_annotations import annotated_description, dispatch_annotations
from plc_trace.description.trace_description_report import action_text
from plc_trace.source.plcopen_trace_control import _conditions, _numeric_conditions, step_comment_text
from plc_trace.source.source_expressions import source_condition
from plc_trace.trace.action_branches import BranchIndex, Write
from plc_trace.trace.phase_replay import build_phase_report
from plc_trace.trace.process_visits import build_process_report

BRANCH_FILE = 'trace_action_branches.csv'
EVIDENCE_FILE = 'trace_branch_evidence.json'
STEP_KINDS_FILE = 'trace_step_kinds.json'
OBSERVATIONS_FILE = 'trace_branch_observations.csv'
EVENTS_FILE = 'trace_branch_events.csv'
BRANCH_FIELDS = ['分支ID', '本次状态', '关联实测', '收录依据', '源码位置', '适用工况']
TIME_FIELDS = ('发生次数', '有效计时次数', '中位数时长ms', '最小时长ms', '最大时长ms',
               '首次时间ms', '末次时间ms', '所属周期数', '样例跳变索引', '样例采集ID',
               '采集首段未计时次数', '缺口后未计时次数', '估算时长次数')


def dump_rows(path, fields, records):
    with path.open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fields, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(records)


def step_id(label):
    return 'STEP:' + label.casefold()


def observation_id(start, end):
    return stable_id('OBS', [start.casefold(), end.casefold()])


def row_key(row):
    return row.get('描述ID') or row.get('分支ID') or f"{row['开始标签']}|||{row['结束标签']}"


def observation_display_rows(observations):
    """Keep each measured pair once. An assigned branch already carries that measurement."""
    fields = ('构成要素', '控制器', '证据POU', '开始标签', '结束标签', '分支判定', '跳变来源',
              '源码步序路径', '所属程序段', '其他写入来源', '首个源码分支', '分支核对', '同端点候选分支', '端点唯一源码写点',
              '同端点工序写点', '采样归属分支', *TIME_FIELDS)
    for row in observations:
        if not row['分支ID']:
            branch = row.get('出口注释分支')
            key = branch if branch and branch == row.get('首个源码分支') else step_id(row['开始标签'])
            if row.get('采样描述分支') and not row.get('首个源码分支'):
                key = row['采样描述分支']
            if row.get('观测描述ID') == observation_id(row['开始标签'], row['结束标签']):
                key = row['观测描述ID']
            yield {**{field: row.get(field, '') for field in fields}, '描述ID': key,
                   '状态': 'trace_observation', '本次状态': '实测跳变'}


def read_observations(run):
    with (Path(run) / OBSERVATIONS_FILE).open(encoding='utf-8-sig', newline='') as stream:
        return list(csv.DictReader(stream))


def documented_start(notes, label):
    """Select one start-state annotation in one scope, without consulting the sampled destination."""
    applicable = [n for n in notes if n.get('applies_to_step', True) and n.get('text')]
    scopes = {n.get('scope') for n in applicable}
    if len(scopes) != 1 or not all(scopes) or not all(n.get('id') for n in applicable):
        return {}
    rank = max(n.get('priority', 0) for n in applicable)
    best = [n for n in applicable if n.get('priority', 0) == rank]
    if len({action_text(n['text'], label) for n in best}) != 1:
        return {}
    return dict(relation='start_step', description=best[0]['text'], description_source='A档(起始步源码注释)',
                description_refs=list(dict.fromkeys(n['id'] for n in best)), start_notes=best)


def use_reading(info, reading, refs):
    info['original_annotation'] = {k:info.get(k) for k in ('description', 'description_refs', 'description_source')}
    info['outlet_reading'] = reading
    info['description'] = reading['text']
    info['description_source'] = 'A档(注释与分支条件)' if reading.get('wording_refs') else 'A档(源码逻辑)'
    info['description_refs'] = refs
    original = info['original_annotation']
    if reading.get('rule') == 'device_command' and original['description_refs'] and original['description']:
        cmd = reading['command']
        title = action_text(original['description'], f"step={cmd['step']}").strip()
        if len(title.splitlines()) == 1 and title.endswith(('位', '位置', '点位', 'position', 'pose')):
            info['description'] = f"{title}（下发{cmd['port']['label']} {cmd['value']}）"
            info['description_source'] = 'A档(注释与分支条件)'
            info['description_refs'] = list(dict.fromkeys([*refs, *original['description_refs']]))
    info['description_context'] = {}
    info.pop('dispatch_annotation', None)


def bind_description_duty(info, duty):
    packet = info.get('description_context')
    if packet and duty:
        packet['source_duty'] = duty
        packet['basis'] = stable_id('TB4', [packet['basis'], duty])
        info['basis'] = packet['basis']


def delivery_evidence(run):
    from plc_trace.trace.trace_source_evidence import read_trace_evidence
    path = Path(run) / EVIDENCE_FILE
    if not path.is_file():
        return read_trace_evidence(run)
    data = json.loads(path.read_text(encoding='utf-8'))
    if 'start_steps' in data:
        from plc_trace.description.hmi_delivery import attach_context
        attach_context(run, data['branches'])
        return {**data['branches'], **data['start_steps'], **data.get('observation_descriptions', {})}
    # Re-render a saved branch run. Its exact-start notes can still support an A description.
    # Require agreement across the old branch writes too, even when only one row was measured.
    by_start = defaultdict(dict)
    ambiguous = set()
    for key, info in (read_trace_evidence(run) or {}).items():
        label = step_id(key.split('|||', 1)[0])
        if info.get('relation') == 'ambiguous_scope' or 'conflicting_comments' in info.get('source_issues', ()):
            ambiguous.add(label)
        for note in info.get('start_notes', ()):
            by_start[label][note.get('id')] = note
    for info in data['branches'].values():
        site = info.get('site', {})
        direct = info.get('direct', ())
        if not direct or 'from' not in direct[0] or not site.get('selector'):
            continue
        label = f"{site['selector']}={direct[0]['from']}"
        key = step_id(label)
        note = documented_start(by_start.get(key, {}).values(), label)
        if note and (not info.get('description') or
                     action_text(info['description'], label) != action_text(note['description'], label)):
            ambiguous.add(key)
    archived = {key: info for key, notes in by_start.items()
                if key not in ambiguous and (info := documented_start(notes.values(), key))}
    return {**data['branches'], **archived}


def save_step_kinds(run, source_kinds, rows):
    """Snapshot only the source verdicts used by this delivery, including observation-only starts."""
    labels = {r['开始标签'].casefold() for r in rows}
    selected = {key: source_kinds[key] for key in sorted(labels) if key in source_kinds}
    (Path(run) / STEP_KINDS_FILE).write_text(json.dumps(selected, ensure_ascii=False), encoding='utf-8')


def location(site):
    pos = f"XML {site['source_line']}"
    if site.get('st_line'):
        pos += f" / ST {site['st_line']}"
    elif site.get('node'):
        pos += ' / ' + site['node']
    return f"{site['scope']} · {pos}"


def describe(index, edge, status, profile=None):
    site = edge.site
    state = (edge.channel, edge.start)
    source_id = site.get('source_id', edge.id)
    selector = site.get('selector', edge.channel).casefold()
    guard = source_condition(site['guard'])
    direct = {**site, 'source_id': source_id, 'instance_path': site.get('binding', ()),
              'from': edge.start, 'to': edge.end, 'grade': site['kind'], 'path': '',
              'condition_symbols': sorted(_conditions(guard, selector)), 'numeric_conditions': _numeric_conditions(guard, selector)}
    commands, notes, issues = [], [], []
    description = step_comment_text(site.get('comment', ''), edge.start)
    refs = [source_id] if description else []
    if index.control is not None:
        matches = [e for e in index.control.state_writes.get(state, ()) if e['source_id'] == source_id]
        if len(matches) == 1:
            desc, exact_refs, commands, source_notes, issues = index._control_description(
                state, 'direct', matches, index.commands.get(state, ()))
            notes = [n for n in source_notes if n['source_id'] == source_id]
            commands = [c for c in commands if c.get('instance_path', ()) == matches[0].get('instance_path', ())]
            if desc:
                description, refs = desc, exact_refs
    elif not site.get('frames'):
        # Native commands carry a real rung locator. Reusing commands across ST arms
        # needs instruction-level membership, which this older command ledger lacks.
        commands = [c for c in index.commands.get(state, ()) if c['scope'] == site['scope']
                    and c['network'] == site.get('network') and c.get('guard_complete')
                and not site.get('binding')]
    if profile:
        excluded = [c for c in profile['commands'] if c['relation'] != 'enabled']
        def same_call(command, fact):
            site = fact['source']
            return (str(command.get('source_line')) == str(site['source_line']) and command.get('scope') == site['scope']
                    and command.get('command','').casefold() == fact['instruction'].casefold()
                    and (site.get('offset') is None or command.get('offset') == site['offset'])
                    and (not site.get('node') or command.get('node') == site['node']))
        commands = [c for c in commands if not any(same_call(c, fact) for fact in excluded)]
    context = {} if description else index.context.packet(
        state, (edge.channel, edge.end), 'direct', [direct], [], commands, notes, issues,
        branch={'id': edge.id, 'status': status}, semantic=profile)
    return {'relation': 'direct', 'direct': [direct], 'candidate_path': [], 'start_commands': commands,
            'linked_commands': commands, 'start_notes': notes, 'start_state_writes': [direct],
            'description': description, 'description_source': 'A档(源码控制注释)' if description else '',
            'description_refs': refs, 'source_issues': issues, 'description_context': context,
            'basis': context.get('basis', '')}


def describe_start(source, graph, state, label, existing):
    """Describe a sampled starting state across its possible exits, including unadmitted writes."""
    edges = graph.outgoing.get(state, ())
    unknown = graph.unresolved.get(state, ()) or graph.unresolved.get((state[0], None), ())
    owners = {e.body[:4] for e in edges}  # channel, owning program/routine, bound call path
    notes = source.notes.get(state, ())
    scopes = {e.site['scope'] for e in edges} or {n['scope'] for n in notes}
    issues = []
    if len(owners) > 1 or len(scopes) > 1 or len(source.bindings.get(state[0], ())) > 1:
        issues.append('ambiguous_scope')
    if unknown:
        issues.append('dynamic_state_write')
    facts = [] if issues else [existing.get(e.id) or describe(source, e, '源码出口') for e in edges]
    facts = [{**f, **f['original_annotation']} if 'original_annotation' in f else f for f in facts]
    titles = {f.get('description', '') for f in facts}
    writes = [w for f in facts for w in f['direct']]
    if titles and '' not in titles and len({action_text(t, label) for t in titles}) == 1:
        selected = {n['id']: n for f in facts for n in f.get('start_notes', ())}
        return dict(relation='start_step', description=facts[0]['description'], description_source='A档(起始步源码注释)',
                    description_refs=list(dict.fromkeys(ref for f in facts for ref in f['description_refs'])),
                    start_notes=list(selected.values()), start_state_writes=writes)
    if not issues and not (titles - {''}) and len(facts) <= 1:
        annotation = documented_start((n for n in notes if not scopes or n['scope'] in scopes), label)
        if annotation:
            # A note supplies wording only. Keep the structural owner even
            # when this observation cannot select one destination.
            return dict(annotation, start_state_writes=writes)
    if len(titles) > 1:
        issues.append('conflicting_comments')
    # The same instruction must belong to every possible exit. Commands on later steps
    # and commands private to one competing branch cannot describe this measurement.
    commands = []
    if facts:
        common = set.intersection(*({c['id'] for c in f['linked_commands']} for f in facts))
        commands = [c for c in facts[0]['linked_commands'] if c['id'] in common]
        if len(facts) > 1:
            # A native rung can list sibling commands under mutually exclusive enables.
            commands = [c for c in commands if c.get('guard_complete') and all(
                w['guard_complete'] and implies_at(source_condition(w['guard']), source_condition(c['guard']), *state)
                for w in writes)]
    shared_guard = writes[:1] if writes and all(w['guard_complete'] for w in writes) and len({
        w['guard'] for w in writes}) == 1 else []
    packet = source.context.packet(state, None, 'start_step', [], [], commands, [], issues, writes=shared_guard,
                                   alternatives=writes if not shared_guard else ())
    return dict(relation='start_step', description='', description_refs=[], source_issues=issues,
                start_commands=commands, start_state_writes=writes, description_context=packet, basis=packet['basis'])


def number(s):
    try:
        return int(s)
    except ValueError:
        return float(s)


def origin_columns(origin):
    routes = origin['routes']
    scope = list(dict.fromkeys(s for r in routes for s in r['scopes']))
    entries = origin['entry_writers']
    paths = list(dict.fromkeys(' → '.join(map(str,r['steps'])) for r in routes))
    if origin['other_routes']:paths.append(f"另有 {origin['other_routes']} 条源码路径")
    if origin['local_search_limited']:paths.append('搜索达到上限')
    def writer(site):
        return location(site)+' '+(site.get('guard') or '使能条件待核')
    alternatives = [writer(s) for s in entries]
    for block in origin['intermediate_writers']:
        alternatives.extend(f"中间值 {block['value']} · {writer(s)}" for s in block['sites'])
    return {'跳变来源':origin['kind'], '源码步序路径':' / '.join(paths),
            '所属程序段':'、'.join(dict.fromkeys([*scope,*(s['scope'] for s in entries)])),
            '其他写入来源':'\n'.join(alternatives)}


def observation_reading(selected, supported, fact, base, label):
    """Keep the comment and references of the actual evidence used for the observed pair."""
    facts = [fact(ident) for ident in selected]
    if len(selected) > 1 and (base.get('outlet_reading') or {}).get('route') == 'unresolved':
        return None
    if len(selected) == 1:
        basis = facts[0]
        if not basis.get('description'):
            return None
        reading = annotated_description(basis)
    else:
        basis = base
        if not basis.get('description') or basis.get('source_issues'):
            return None
        reading = common_reading(facts, basis['description'], label)
    if not reading or (not supported and reading == annotated_description(base)):
        return None
    return {**basis, 'dispatch_annotation': dict(mode='observation', text=reading),
            'semantic_candidates': list(selected),
            'description_source': 'A档(注释与分支采样)' if supported else 'A档(注释与分支条件)'}


def production_writes(production, outcome, first, end):
    """Only direct, exhaustive routes may share a production accounting interval."""
    if not production or production['target'] != end or outcome.get('pending_exits') or outcome.get('unresolved'):
        return ()
    expected = production['normal'], production['bypass']
    origin = outcome['origin']
    if (set(first) != set(expected) or set(outcome['candidates']) != set(expected)
            or any(origin.get(k) for k in ('other_routes', 'local_search_limited', 'entry_writers', 'intermediate_writers'))
            or not origin['routes'] or any(len(r['hops']) != 1 for r in origin['routes'])):
        return ()
    return expected


def prepare(run, source, raw, jumps, source_index, sampled_names, reuse=None, source_writes=None, *, trace_path=None, sample_interval_ms=None,
            decision_reference=None, manual_decision_ends=None):
    from plc_trace.trace.trace_to_pairs import PAIR_FIELDS
    run = Path(run)
    observations = {}
    names = {name.casefold(): name for name in sampled_names}
    sampled = set(names)
    for row in raw:
        channel = row['控制器'].casefold()
        names[channel] = row['控制器']
        a, b = (row[k].rsplit('=', 1)[-1] for k in ('开始标签', '结束标签'))
        observations[channel, number(a), number(b)] = row
    writes = []
    unresolved = defaultdict(list)
    cached = source_writes if source_writes is not None else write_index(source, run, reuse)
    for name, start, site in cached['unresolved']:
        if name.casefold() in sampled:
            unresolved[name.casefold(), start].append(site)
    for name, start, end, site in cached['writes']:
        if name.casefold() in sampled or any(c.get('selector_ports') for c in site.get('binding', ())):
            names.setdefault(name.casefold(), name)
            writes.append(Write(name, start, end, site))
    entries = defaultdict(list)
    for name, value, site in cached['entries']:
        if name.casefold() in sampled:
            entries[name.casefold(),value].append(site)
    index = BranchIndex(writes, unresolved, entries)
    admitted, outcomes = index.project(observations)
    branch_notes, start_notes = dispatch_annotations(index)
    named_writes = defaultdict(list)
    for ident, note in branch_notes.items():
        edge = index.writes[ident]
        named_writes[edge.body, edge.start, annotated_description({'dispatch_annotation': note})].append(ident)
    repeated_notes = {ident for group in named_writes.values() if len(group) > 1 for ident in group}
    profiles = cached.get('branch_semantics', {})
    visits = BranchVisits(outcomes, profiles, cached.get('phase_aliases', {}), unresolved,
                          cached.get('step_kinds', {}), cached.get('program_analysis', {}).get('exits'))
    if trace_path and (visits.gates or visits.external or visits.exchanges or visits.peer_paths or visits.competitions.by_pair):
        visits.run(trace_path, sample_interval_ms)
    links = {}
    event_counts = Counter()
    def event_rows():
        for row in jumps:
            key = (row['变量'].casefold(), row['from值'], row['to值'])
            outcome = outcomes[key]
            event_counts[key] += 1
            yield {**row, **visits.event(key, row), '采集ID': row.get('采集ID') or '1', '分支判定': outcome['state'],
                   '分支ID': outcome.get('branch', '')}
    dump_rows(run / EVENTS_FILE, ['变量', 'from值', 'to值', '采集ID', '样本索引', '时间戳ms',
                                  '计时状态', '有效停留ms', '分支判定', '分支ID', '首写点依据', '首写点', '判别信号',
                                  '设备任务放行', '设备放行依据', '请求回执采样', '竞争写入采样'], event_rows())
    rows, evidence, states = [], {}, Counter()
    def source_info(edge, status):
        ident = edge.id
        profile = profiles.get(ident)
        info = describe(source_index, edge, status, profile)
        step = cached['step_kinds'].get(f'{edge.channel}={edge.start}', {})
        reading = step.get('exit_kinds', {}).get(ident, {}).get('reading')
        plan = cached.get('phase_plans', {}).get(ident, {})
        if len(plan.get('phases', ())) > 1:
            phases = plan['phases']
            reading = dict(rule='phase_sequence', kind=phases[0]['kind'],
                text='，'.join(p['description'] for p in phases), basis='本步各阶段按源码命令和放行条件排列',
                phases=[p['id'] for p in phases], source=plan['source'])
        if not reading and not info.get('description'):
            duty = step.get('exit_kinds', {}).get(ident, {}).get('duty')
            fact = outlet_description(edge, info, duty, index.outgoing.get((edge.channel, edge.start), ()))
            if fact and fact['rule'] == 'source_write':
                reading = fact
            elif fact:
                info['source_fallback'] = dict(reading=fact, refs=[ident])
        if reading:
            use_reading(info, reading, [ident])
            return info
        bind_description_duty(info, step.get('exit_kinds', {}).get(ident, {}).get('duty'))
        if profile:
            info['branch_semantic'] = profile
        if info['description'] and 'conflicting_comments' not in info['source_issues']:
            note = branch_notes.get(ident)
            note = branch_reading(profile, info['description'], note, repeated_note=ident in repeated_notes) or note
            if note:
                info['dispatch_annotation'] = note
                if note['mode'] in ('condition', 'branch'):
                    info['description_source'] = 'A档(注释与分支条件)'
        return info

    for ident, anchors in sorted(admitted.items()):
        edge = index.writes[ident]
        key = (edge.channel, edge.start, edge.end)
        raw_row = observations.get(key, {})
        own = outcomes.get(key, {})
        measured = own.get('branch') == ident
        if not measured and ident in own.get('candidates', ()):
            anchors.setdefault(key, {'reason': own['state'], 'seed': ident})
        if edge.channel not in sampled:
            status = '本次未采该通道'
        elif measured:
            status = '分支已观测' if raw_row['有效计时次数'] else '分支已观测，计时不全'
        elif any(ident in outcomes[a]['candidates'] for a in anchors):
            status = '端点已见，分支待辨' if any(outcomes[a]['state'] in ('端点已见，分支待辨', '端点间可能重试') for a in anchors) else '仅有路径证据'
        else:
            status = '本次未观测'
        states[status] += 1
        info = source_info(edge, status)
        basis = []
        for anchor, reason in sorted(anchors.items()):
            sample = observations[anchor]
            basis.append(dict(reason, channel=sample['控制器'], start=anchor[1], end=anchor[2],
                              recording=sample['样例采集ID'] or '1', sample_index=sample['样例跳变索引']))
        evidence[ident] = dict(info, witnesses=basis, site=edge.site)
        display = names[edge.channel]
        first = observations[next(iter(anchors))]
        row = {'分支ID': ident, '构成要素': first['构成要素'] if edge.channel in sampled else display, '控制器': display, '动作': '源码步序分支',
               '开始标签': f'{display}={edge.start}', '结束标签': f'{display}={edge.end}',
               '状态': 'action_branch', '本次状态': status, '源码关系': 'direct', '证据POU': edge.site['scope'],
               '证据节点': ident, '源码位置': location(edge.site), '原始条件': edge.site['guard'],
               '适用工况': edge.site.get('operating_guard', ''),
               '动作描述': annotated_description(info), '动作变量': '; '.join(dict.fromkeys(c['arguments'] for c in info['linked_commands'])),
               '关联实测': '、'.join(f"{v['start']} → {v['end']}" for v in basis),
               '收录依据': '、'.join(dict.fromkeys(v['reason'] for v in basis))}
        if measured:
            row.update({k: raw_row[k] for k in TIME_FIELDS})
        elif status == '本次未观测':
            row.update({'发生次数': 0, '有效计时次数': 0})
        rows.append(row)
    rows.sort(key=lambda r: (r['控制器'].casefold(), int(r['开始标签'].rsplit('=', 1)[1]),
                             int(r['结束标签'].rsplit('=', 1)[1]), r['分支ID']))
    comparison = []
    origins = []
    start_steps, observation_readings = {}, {}
    other_facts = {}

    def fact(ident):
        if ident in evidence:
            return evidence[ident]
        if ident not in other_facts:
            other_facts[ident] = source_info(index.writes[ident], '源码出口')
        return other_facts[ident]

    for key, row in observations.items():
        outcome = outcomes[key]
        label = row['开始标签']
        ident = step_id(label)
        if not outcome.get('branch') and ident not in start_steps:
            info = describe_start(source_index, index, key[:2], label, evidence)
            if key[:2] in start_notes and info.get('description') and not info.get('source_issues'):
                info['dispatch_annotation'] = start_notes[key[:2]]
            if info.get('description') and not info.get('source_issues') and key[:2] not in unresolved and (key[0], None) not in unresolved:
                group = [fact(e.id) for e in index.outgoing.get(key[:2], ())]
                if any(f.get('dispatch_annotation', {}).get('mode') == 'branch' for f in group):
                    common = common_reading(group, info['description'], label)
                    if common:
                        info['dispatch_annotation'] = dict(mode='observation', text=common)
                        info['description_source'] = 'A档(注释与分支条件)'
                        info['semantic_candidates'] = [e.id for e in index.outgoing[key[:2]]]
            possible = index.outgoing.get(key[:2], ())
            readings = [fact(e.id).get('outlet_reading') for e in possible]
            if (readings and all(readings) and not info.get('source_issues')
                    and key[:2] not in unresolved and (key[0], None) not in unresolved):
                refs = [e.id for e in possible]
                if len(refs) > 1 and (shared := shared_task_reading(dict(zip(refs, readings)))):
                    use_reading(info, shared, refs)
                elif len({r['text'] for r in readings}) == 1:
                    use_reading(info, readings[0], refs)
            duty = cached['step_kinds'].get(f'{key[0]}={key[1]}', {}).get('duty')
            if not info.get('description') and duty and not (set(info.get('source_issues', ())) - {'conflicting_comments'}) and (
                    key[:2] not in unresolved and (key[0], None) not in unresolved):
                route = routing_description(possible, *key[:2])
                if route:
                    info['source_fallback'] = dict(reading=dict(route, kind=duty['kind']), refs=list(route['routes']))
                elif len(possible) == 1 and (fallback := fact(possible[0].id).get('source_fallback')):
                    info['source_fallback'] = fallback
            bind_description_duty(info, duty)
            start_steps[ident] = info
        if event_counts[key] != row['发生次数']:
            raise ValueError(f'原始跳变与状态对计数不一致 {key}')
        for ident in (*outcome['candidates'], *outcome['pending_exits']):
            edge = index.writes[ident]
            links[ident] = {'channel': names[edge.channel], 'from': edge.start, 'to': edge.end,
                            'location': location(edge.site), 'guard': edge.site['guard'],
                            **{k:edge.site[k] for k in ('scope','source_line','network','rung_order',
                               'dependencies','invocation','binding','guard_complete') if k in edge.site}}
        detail = '、'.join(dict.fromkeys(location(s) + ' ' + s.get('write_value', '') for s in outcome['unresolved']))
        pending = [index.writes[i] for i in outcome['pending_exits']]
        modes = {index.writes[i].site.get('operating_guard', '') for i in outcome['candidates']}
        signals = sorted({v for mode in modes if mode and len(modes) > 1
                          for v in _conditions(source_condition(mode), key[0])})
        origins.append(dict(channel=names[key[0]],start=key[1],end=key[2],**outcome['origin']))
        first = visits.first[key]
        first_hop = first[0] if len(first) == 1 else ''
        first_info = evidence.get(first_hop, {})
        mode = first_info.get('dispatch_annotation', {}).get('mode')
        use_exit_note = mode == 'exit' or (mode in ('branch', 'condition') and not first_info['site'].get('write_conflict'))
        use_exit_note = use_exit_note or bool(first_info.get('outlet_reading'))
        counts = visits.counts[key]
        if counts.total() != event_counts[key]:
            raise ValueError(f'分支访问计数不守恒 {key}')
        supported = visits.support[key]
        audit = [f'{ident} 有 {count} 次退出窗口采样支持' for ident, count in sorted(supported.items())]
        if peer_summary := visits.peer_summary(key, int(row.get('有效计时次数') or 0)):
            audit.append(peer_summary)
        if len(first) > 1 and counts['分支待辨']:
            audit.append(f"{counts['分支待辨']} 次首个写点待辨")
        if first and (difference := route_difference(outcome['origin'])):
            audit.append(difference)
        reading_id, sampled_branch = '', ''
        production = cached['step_kinds'].get(f'{key[0]}={key[1]}', {}).get('production_route')
        group = production_writes(production, outcome, first, key[2])
        sampled_duty = ''
        if group:
            reading_id = observation_id(label, row['结束标签'])
            if len(supported) == 1 and supported.total() == counts.total():
                sampled_duty = next(iter(supported))
                observation_readings[reading_id] = dict(fact(sampled_duty), semantic_candidates=[sampled_duty])
            else:
                reading = dict(start_steps[step_id(label)], semantic_candidates=list(group))
                use_reading(reading, production, list(group))
                observation_readings[reading_id] = reading
        elif len(first) > 1:
            base = start_steps.get(step_id(label), {})
            selected = tuple(supported) if supported and not counts['分支待辨'] else first
            reading = observation_reading(selected, supported, fact, base, label)
            if reading:
                reading_id = observation_id(label, row['结束标签'])
                observation_readings[reading_id] = reading
            elif len(selected) == 1 and selected[0] in evidence and evidence[selected[0]].get('description_context'):
                sampled_branch = selected[0]
        direct = [e.id for e in index.outgoing.get(key[:2], ()) if e.end == key[2]]
        candidate = (direct[0] if len(direct) == 1 and not outcome.get('branch') and first_hop in ('', direct[0])
                     and direct[0] in outcome['candidates'] and direct[0] in evidence else '')
        origin = outcome['origin']
        sole_route = (candidate and not any(origin.get(k) for k in
                      ('other_routes', 'local_search_limited', 'entry_writers', 'intermediate_writers'))
                      and not outcome['unresolved'] and len(origin['routes']) == 1
                      and origin['routes'][0]['hops'] == [[candidate]])
        if candidate and not reading_id and not first_hop:
            local = fact(candidate)
            step = cached['step_kinds'].get(f'{key[0]}={key[1]}', {})
            candidate_duty = step.get('exit_kinds', {}).get(candidate, {}).get('duty')
            reading = local.get('outlet_reading')
            # Older caches may have a source reading but no separate business duty.
            if reading and (sole_route or (candidate_duty or reading)['kind'] == step.get('duty', {}).get('kind')):
                reading_id = observation_id(label, row['结束标签'])
                observation_readings[reading_id] = dict(local, relation='observation_candidate',
                    semantic_candidates=[candidate], endpoint_candidate=candidate)
        comparison.append({**row, **origin_columns(outcome['origin']), '待核写入': detail, '同端点候选分支': candidate, '端点唯一源码写点': candidate if sole_route else '',
                           '同端点工序写点': '、'.join(group), '采样归属分支': sampled_duty,
                           '待核出口': '、'.join(f"{e.start} → {e.end} {location(e.site)}" for e in pending),
                           '工况核对信号': '、'.join(signals), '分支判定': outcome['state'], '分支ID': outcome.get('branch', ''),
                           '首个源码分支': first_hop, '观测描述ID': reading_id, '采样描述分支': sampled_branch, '分支核对': '。'.join(audit),
                           '源码唯一次数': counts['源码唯一路径首写点'], '采样支持次数': supported.total(), '首写点待辨次数': counts['分支待辨'],
                           '出口注释分支': first_hop if use_exit_note else '',
                           '候选写点': '、'.join(outcome['candidates'])})
    dump_rows(run / OBSERVATIONS_FILE, [*PAIR_FIELDS, '分支判定', '分支ID', '候选写点', '待核写入', '待核出口', '工况核对信号', '首个源码分支', '出口注释分支', '观测描述ID', '采样描述分支', '分支核对', '同端点候选分支', '端点唯一源码写点', '源码唯一次数', '采样支持次数', '首写点待辨次数',
              '跳变来源','源码步序路径','所属程序段','其他写入来源','同端点工序写点','采样归属分支'], comparison)
    branch_audit = audit_writes(cached['writes'], profiles, evidence)
    (run / 'trace_branch_semantics.json').write_text(json.dumps(
        dict(schema=1, writes=branch_audit), ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
    prepare_descriptions(cached, source_index, index, evidence, start_steps, observation_readings, rows,
                         observation_display_rows(comparison))
    dump_rows(run / BRANCH_FILE, [*PAIR_FIELDS, *BRANCH_FIELDS], rows)
    save_step_kinds(run, cached['step_kinds'], [*rows, *comparison])
    (run / EVIDENCE_FILE).write_text(json.dumps({'schema': 4, 'branches': evidence, 'start_steps': start_steps, 'observation_descriptions': observation_readings,
                                                'candidates': links, 'observations': origins},
                                               ensure_ascii=False, indent=1), encoding='utf-8')
    phases = build_phase_report(run, cached.get('phase_plans', {}), admitted, outcomes,
                                cached.get('phase_aliases', {}), trace_path, sample_interval_ms)
    if 'phase_coverage' in cached:
        coverage = cached['phase_coverage']
        if not set(index.writes).issubset(coverage):
            raise ValueError('拆分核对没有覆盖源码索引中的每个出口')
        audit = [dict(row, 本次主表='是' if key in admitted else '否') for key,row in coverage.items()]
        audit.sort(key=lambda r:(r['控制器'].casefold(),r['起步'],r['目标步'],r['XML行'],r['分支ID']))
        dump_rows(run / COVERAGE_FILE, COVERAGE_FIELDS, audit)
        phases['coverage'] = {'source_exits': len(audit), 'delivery_exits': len(admitted),
                              'all': dict(Counter(r['拆分核对'] for r in audit)),
                              'delivery': dict(Counter(r['拆分核对'] for r in audit if r['本次主表'] == '是'))}
        if 'unpaired_writes' in cached:
            gaps = cached['unpaired_writes']
            dump_rows(run / UNPAIRED_FILE, UNPAIRED_FIELDS, gaps)
            phases['coverage']['other_write_sites'] = dict(Counter(r['写点核对'] for r in gaps))
    process = build_process_report(run, index, observations, cached, names, start_notes, outcomes,
                                   trace_path, sample_interval_ms, events_file=EVENTS_FILE, reference=decision_reference,
                                   manual_ends=manual_decision_ends)
    return {'process_stages': process, 'rows': len(rows), 'states': dict(states), 'observed_pairs': len(observations), 'step_phases': phases,
            'visit_attribution': dict(sum((Counter(v) for v in visits.counts.values()), Counter())),
            'origins':dict(Counter(o['kind'] for o in origins)),
            'observations_by_state': dict(Counter(v['state'] for v in outcomes.values())),
            'review_pairs': sum(v['state'] != '分支已观测' or bool(v['pending_exits']) for v in outcomes.values())}
