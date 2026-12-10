"""Trace description evidence and checks independent of process vocabulary."""
from __future__ import annotations

import csv
import hashlib
import json
import re
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path

from plc_trace.analysis.atomic_boundaries import stable_id
from plc_trace.analysis.boundary_logic import IDENT, symbol as normalize_symbol
from plc_trace.description.condition_language import (
    contact_issue, name_issue, release_phrase, route_phrase, single_contact, write_phrase,
)
from plc_trace.description.dispatch_annotations import branch_selectors as _branch_selectors
from plc_trace.description.variable_names import VariableNames
from plc_trace.source.variable_terms import TERMS_FILE
from plc_trace.trace.trace_call_evidence import action_details, action_specs, named_arguments
from plc_trace.trace.trace_source_evidence import _comment_text

MEMORY_FILE = 'trace_semantic_memory.json'
SCHEMA = 'trace-description-context-v4'
LEGACY_CLAUSE_SCHEMA = 'trace-description-context-v3'
_SYMBOL = re.compile(IDENT)
_NUMBER = r'[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?'
_EXPRESSION_WORDS = {'and', 'or', 'xor', 'not', 'true', 'false', 'mod'}
_CONDITION_USES = {'wait': '等待', 'check': '判断'}


def _read(path):
    if path.is_file():
        with path.open(encoding='utf-8-sig', newline='') as stream:
            yield from csv.DictReader(stream)


def _json(path, default):
    if path.is_file():
        return json.loads(path.read_text(encoding='utf-8-sig'))
    return default


def _clean(text):
    text = str(text or '')
    match = re.search(r'<GrpComment_zh-cn>(.*?)</GrpComment_zh-cn>', text, re.S)
    if match:
        text = match[1]
    text = re.split(r'<Sub\s*/?>', text)[0]
    return re.sub(r'<[^>]+>', '', text).strip()


def _family(symbol):
    """Keep the namespace intact; generalize digits in the last member only."""
    parent, dot, member = symbol.rpartition('.')
    changed = re.sub(r'\d+', '#', member)
    return (parent + dot + changed).casefold() if changed != member else ''


def _symbols(text):
    out = set()
    text = re.sub(r'\b(?:T|TIME|LTIME)#[\w.]+', '', text or '', flags=re.I)
    text = re.sub(r'@wired_output\([^)]*\)|@condition\(', '', text)
    text = re.sub(r'''"(?:""|[^"])*"|'(?:''|[^'])*' ''', '', text, flags=re.X)
    for match in _SYMBOL.finditer(text or ''):
        parts = normalize_symbol(match[0]).split('.')
        out.update('.'.join(parts[:i]) for i in range(1, len(parts) + 1))
    return out


def _compact_command(command):
    fields = ('id', 'scope', 'network', 'source_line', 'node', 'command', 'arguments',
              'guard', 'guard_complete', 'comment', 'issue', 'role', 'kind', 'operation')
    return {**{key: command.get(key, '') for key in fields},
            **{key: command[key] for key in
               ('write_value', 'st_line', 'instance_path', 'output_dependencies') if key in command}}


def _subject_symbols(category, data):
    if category in ('step_condition', 'branch_selector'):
        return data['condition_symbols']
    if category in ('bound_write', 'timer_alarm'):
        return [name for name in (data.get('actual'), data['target']) if name]
    if category == 'current_command':
        arguments = data['arguments']
        return sorted({normalize_symbol(match[0]) for value in named_arguments(arguments).values() or [arguments]
                       for match in _SYMBOL.finditer(value)})
    if category == 'direct_control' and data.get('guard_complete'):
        return sorted({normalize_symbol(m[0]) for m in _SYMBOL.finditer(data['guard'])})
    return []


def _numeric_predicate(data, symbol):
    return next((terms for name, terms in data.get('numeric_conditions', {}).items()
                 if name.casefold() == normalize_symbol(symbol).casefold()), [])


class DescriptionContext:
    def __init__(self, run, index, wanted):
        self.run, self.index = Path(run), index
        self.run_id = _json(self.run / 'workflow_manifest.json', {}).get('run_id')
        docs = _json(self.run / 'variable_documentation.json', {})
        self.docs = {key.casefold(): (key, _clean(value))
                     for key, value in (docs.get('all') or {}).items() if _clean(value)}
        self.names = VariableNames.load(self.run)
        self.control = index.control is not None
        used_symbols = set()
        for commands in index.commands.values():
            for command in commands:
                used_symbols.update(_symbols(command.get('arguments', '')))
        families = set()
        if self.control:
            for _, edge in index.control.edges:
                for name in edge['condition_symbols']:
                    used_symbols.update(_symbols(name))
            families = {_family(name) for name in used_symbols} - {''}
        self.families = defaultdict(list)
        entries = []
        for symbol, text in (() if self.names else self.docs.values()):
            family = _family(symbol)
            if not family or (self.control and family not in families):
                continue
            item = {'symbol': symbol, 'text': text, 'source': 'variable_documentation.json'}
            item['id'] = stable_id('TM', item)
            entries.append(item)
            self.families[family].append(item)
        # Find family examples by parameter binding or an observed source
        # write. Keep the annotation as context, without extracting a noun class.
        for commands in index.commands.values():
            for command in commands:
                if not command.get('comment'):
                    continue
                actuals = named_arguments(command['arguments'])
                effects = list(index.call_evidence.effects(command, actuals))
                objects = {effect['actual'] for effect in effects}
                objects.update(spec[0] for spec in action_specs(command, actuals, effects))
                for symbol in sorted(objects):
                    family = _family(symbol)
                    if not family:
                        continue
                    item = {'symbol': symbol, 'text': command['comment'],
                            'source': 'annotated_call', 'source_ref': command['id'], 'scope': command['scope']}
                    item['id'] = stable_id('TM', item)
                    entries.append(item)
                    self.families[family].append(item)
        self.calls = defaultdict(list)
        self.related = defaultdict(list)
        used_symbols = {s.casefold() for s in used_symbols
                        if ('.' in s or '[' in s or len(s) >= 6) and s.casefold() not in wanted}
        pattern = re.compile(r'(?<![\w.\[\]])(' + '|'.join(
            re.escape(name) for name in sorted(wanted, key=lambda name: (-len(name), name))) + r')\s*=\s*([+-]?\d+)', re.I)
        events = () if self.control else _read(self.run / 'indexed_events.csv')
        for event in events:
            guard = event.get('guard', '')
            starts = {(m[1].casefold(), int(m[2])) for m in pattern.finditer(guard)}
            item = {key: event.get(key, '') for key in
                    ('source_unit', 'network', 'guard', 'command', 'arguments', 'feedback', 'next_state', 'comment', 'relation')}
            item['id'] = stable_id('TF', item)
            for state in starts:
                self.calls[state].append(item)
            # One source-backed hop through an actual bound/shared symbol.
            # Common enables and bare station roots do not create a call graph.
            event_symbols = {normalize_symbol(m[0]).casefold() for m in _SYMBOL.finditer(' '.join(
                item.get(key, '') for key in ('arguments', 'guard', 'feedback', 'next_state')))}
            for symbol in event_symbols & used_symbols:
                if len(self.related[symbol]) < 24:
                    self.related[symbol].append(item)
        annotated = []
        for state, commands in index.commands.items():
            for command in commands:
                if command.get('comment'):
                    annotated.append({'state': [state[0], state[1]], **_compact_command(command)})
        # Hash source evidence, not run paths, timestamps or previous LLM results.
        digest = hashlib.sha256()
        names = ('variable_documentation.json',) + ((TERMS_FILE,) if self.names else ())
        if not self.control:
            names += ('native_command_evidence.csv', 'source_stage_candidates.csv',
                      'indexed_candidates.csv', 'indexed_events.csv', 'step_comments.json')
        for name in names:
            path = self.run / name
            digest.update(name.encode())
            if path.is_file():
                digest.update(path.read_bytes())
        self.fingerprint = digest.hexdigest()
        memory = {'schema': 2, 'source_fingerprint': self.fingerprint,
                  'policy': '同工程源码命名及注释示例。名称类比仅作对象识别提示。动作、目标及完成状态须有独立本步证据。',
                  'naming_examples': entries, 'annotated_commands': annotated}
        (self.run / MEMORY_FILE).write_text(json.dumps(memory, ensure_ascii=False, indent=1), encoding='utf-8')

    def packet(self, start, end, relation, direct, path, commands, notes, issues=(), *, writes=(), blockers=(), branch=None, alternatives=(), semantic=None):
        variable, number = start
        step_only = end is None
        scoped = self.control or branch or step_only
        evidence, seen = [], set()
        owners = {d.get('program') or d['scope'].rsplit('::', 1)[0]
                  for d in (*direct, *writes, *commands) if d.get('scope') or d.get('program')}
        owner = next(iter(owners)) if len(owners) == 1 else ''

        def term_for(symbol, scope=owner):
            if self.names and (scope or len(owners) <= 1):
                return self.names.resolve(symbol, scope)[1]

        def add(kind, data, *, local=False, **extra):
            item = {'category': kind, 'local': local, 'data': data, **extra}
            if scoped and local:
                subjects = []
                for name in _subject_symbols(kind, data):
                    if name.casefold() in _EXPRESSION_WORDS or name.casefold() == variable:
                        continue
                    choice = {'symbol': name}
                    if term := term_for(name):
                        choice['label'] = term['label']
                    elif not self.names and (found := self.docs.get(name.casefold())):
                        choice['label'] = found[1]
                    if terms := _numeric_predicate(data, name):
                        choice['numeric_predicate'] = terms
                    subjects.append(choice)
                if subjects:
                    item['subjects'] = subjects
            item['id'] = stable_id('TX', item)
            truncated = [key for key, value in data.items() if isinstance(value, str) and len(value) > 1600]
            if truncated:
                item['data'] = {key: value[:1600] + '…' if key in truncated else value
                                for key, value in data.items()}
                item['truncated_fields'] = truncated
                item['full_source'] = 'trace_source_evidence.json中的本行start_commands或原始源码证据CSV'
            if item['id'] not in seen:
                seen.add(item['id']); evidence.append(item)
            return item['id']

        if step_only:
            add('source_step', {'variable': variable, 'from': number}, local=True)
            for decision in _branch_selectors(alternatives):
                add('branch_selector', decision, local=True)
        elif branch:
            add('source_branch', {**branch, 'variable': variable, 'from': number, 'to': end[1]}, local=True)
        else:
            add('observed_pair', {'variable': variable, 'from': number, 'to': end[1]}, local=True)
        command_refs, action_keys, required = {}, set(), []
        for command in commands:
            c = _compact_command(command)
            actuals = named_arguments(c['arguments'])
            effects = list(self.index.call_evidence.effects(c, actuals)) if actuals else []
            specs = list(action_specs(c, actuals, effects)) if relation != 'ambiguous_scope' else []
            if len(command_refs) >= 24 and not specs:
                continue
            prefix = re.match(r'^\s*(?:步\s*)?(\d+)\s*[-—:：>]', c['comment'])
            usable_comment = not prefix or int(prefix[1]) == number
            if self.control:
                from plc_trace.source.plcopen_trace_control import step_comment_text
                c['comment'] = (step_comment_text(c['comment'], number)
                                if 'conflicting_comments' not in issues else '')
                usable_comment = bool(c['comment'])
            ref = add('current_command', c, local=True, comment_matches_step=usable_comment)
            command_refs[command['id']] = ref
            effect_refs = {}
            for effect in effects:
                effect_refs[effect['target'], effect['callee_node']] = add(
                    'bound_write', {'call_ref': ref, **effect}, local=True,
                    caveat='实参代入后的源码条件写入，保留门控，不能证明现场输出或到位')
            for actual, mechanism, operation, target, request_writes in specs:
                binding = self.index.call_evidence.binding(c['scope'], actual)
                term = term_for(actual, c['scope'].rsplit('::', 1)[0])
                doc = (term['label'] if term else '') if self.names else self.docs.get(actual.casefold(), ('', ''))[1]
                label, operation, phrase = action_details(actual, mechanism, operation, target, doc, binding)
                if not label:
                    continue
                key = (c['scope'], actual.casefold(), operation, target)
                if key in action_keys:
                    continue
                action_keys.add(key)
                if term:
                    label_ref = add('exact_mapping', dict(term, text=doc))
                else:
                    label_ref = add('object_binding', binding) if binding else ''
                required.append(add('action_anchor', {
                    'call_ref': ref, 'actual': actual, 'object': label, 'operation': operation,
                    'target': target, 'phrase': phrase, 'object_documentation': doc or (binding or {}).get('text', ''),
                    'label_ref': label_ref,
                    'write_refs': [effect_refs[e['target'], e['callee_node']] for e in request_writes],
                }, local=True))
        # A timer that drives an alarm coil is evidence of monitoring. Its
        # preset must not become the observed dwell or a normal branch delay.
        included = [c for c in commands if c['id'] in command_refs]
        for timer in included:
            if timer['role'] != 'timer' or not timer['node']:
                continue
            for coil in included:
                if (coil['command'] == 'coil_set' and coil['scope'] == timer['scope']
                        and coil['network'] == timer['network']
                        and re.search(r'alarm|timeout', coil['arguments'], re.I)
                        and (';' + timer['node'] + ';') in (';' + coil['path'] + ';')):
                    add('timer_alarm', {'timer_ref': command_refs[timer['id']], 'alarm_ref': command_refs[coil['id']],
                                        'target': coil['arguments'], 'operation': '超时监控'}, local=True)
        local = not (self.control and relation == 'ambiguous_scope')
        for note in notes[:12]:
            applicable = not self.control or (note['applies_to_step'] and 'conflicting_comments' not in issues)
            add('start_comment', note, local=local and applicable)
        for edge in direct[:12]:
            add('direct_control', edge, local=local and not self.control)
        for edge in path[:16]:
            add('candidate_path', edge, local=edge['from'] == number,
                caveat='静态候选路径，不证明本次采样间实际逐条执行')
        neighbors = []
        for graph in (() if branch or step_only else self.index.graphs.get(variable, {}).values()):
            neighbors.extend(graph.get(number, []))
            neighbors.extend(edge for edges in graph.values() for edge in edges if edge['to'] == number)
        if scoped and local:
            # A real outgoing source guard belongs to this step even when the
            # next sample spans multiple source transitions. Later path edges
            # cannot authorize a clause about the observed starting step.
            conditions = direct or writes
            for edge in conditions[:12]:
                if edge['condition_symbols']:
                    add('step_condition', edge, local=True,
                        caveat='本步写步条件。用于描述等待、判断或联锁，保留条件极性和门控待核项。')
        for blocker in blockers:
            add('source_blocker', blocker, caveat='XML 取证受阻位置，需检查原始接线。')
        for edge in neighbors[:16]:
            add('control_context', edge, local=edge['from'] == number)
            neighbor = edge['to'] if edge['from'] == number else edge['from']
            for note in self.index.notes.get((variable, neighbor), [])[:2]:
                add('neighbor_comment', note, caveat='相邻源码状态的注释，不能当成本步注释')
        for call in (() if branch or step_only else self.calls.get(start, [])[:12]):
            add('guarded_call', call, local=True,
                caveat='保留原始门控和调用实参，门控中的否定和分支必须由LLM检查')

        local_scopes = {c.get('scope', '') for c in commands} | {e['scope'] for e in direct + path[:1]}
        related = {}
        for command in commands:
            for match in _SYMBOL.finditer(command.get('arguments', '')):
                actual = normalize_symbol(match[0])
                for call in self.related.get(actual.casefold(), []):
                    if '.' not in actual and call['source_unit'] not in local_scopes:
                        continue
                    if call not in self.calls.get(start, []):
                        related.setdefault(call['id'], (actual, call))
        for actual, call in list(related.values())[:8]:
            add('related_call', {'shared_symbol': actual, **call},
                caveat='调用实参或门控共用同一符号的一跳关联，需LLM结合作用域判断，不能直接当成本步动作')

        symbols = set()
        for item in evidence:
            data = item['data']
            for name in data.get('condition_symbols', ()):
                symbols.update(_symbols(name))
            for key in ('arguments', 'guard', 'feedback', 'next_state', 'target'):
                symbols.update(_symbols(data.get(key, '')))
        local_symbols = set()
        for command in commands:
            local_symbols.update(_symbols(command.get('arguments', '')))
            local_symbols.update(_symbols(command.get('guard', '')))
        def rank(symbol):
            documented = (symbol.casefold() in self.docs
                          or re.sub(r'\[\d+\]', '', symbol).casefold() in self.docs)
            return (not documented, symbol)
        ordered = sorted(local_symbols, key=rank) + sorted(symbols - local_symbols, key=rank)
        hints = []
        for symbol in ordered:
            if self.names:
                if term := term_for(symbol):
                    add('exact_mapping', dict(term, text=term['label']),
                        caveat='仅用于本作用域对象命名，数组总注释仅表示角色')
                elif len(hints) < 8 and len(owners) <= 1 and (hint := self.names.hint(symbol, owner)):
                    hints.append(hint)
                if len(evidence) >= 100:
                    break
                continue
            found = self.docs.get(symbol.casefold()) or self.docs.get(re.sub(r'\[\d+\]', '', symbol).casefold())
            if found:
                name, text = found
                add('exact_mapping', {'symbol': symbol, 'declared_symbol': name, 'text': text,
                                      'source': 'variable_documentation.json'},
                    caveat='数组声明文档适用于类型，不证明某个数组项的独有方向或用途' if symbol.casefold() != name.casefold() else '')
            if (not found or not re.search(r'[\u4e00-\u9fff]', found[1])) and (family := _family(symbol)):
                examples = self.families.get(family, [])
                examples = [item for item in examples if item.get('source') != 'annotated_call'
                            or item.get('scope') in local_scopes]
                same_object = [item for item in examples if item['symbol'].casefold() == symbol.casefold()]
                for example in (same_object or examples)[:2]:
                    add('annotated_mapping' if same_object else 'naming_analogy',
                        {'target': symbol, 'example_symbol': example['symbol'],
                         'example_text': example['text'], 'source_ref': example['id']},
                        caveat='名称提示。动作、方向、目标及反馈须引用本步证据。')
            if len(evidence) >= 100:
                break
        packet = {'schema': SCHEMA, 'relation': relation,
                  'memory_file': MEMORY_FILE,
                  'source_fingerprint': self.fingerprint, 'evidence': evidence,
                  'required_actions': required,
                  'limitations': ['描述起始步；结束步注释和静态路径只作上下文',
                                 '调用实参、门控和映射可共同支持推断；机构同类命名只支持类别推断',
                                 '不得仅按步号大小、0值、工位名或相邻展示行猜动作']}
        if hints:
            packet['name_hints'] = hints
            packet['limitations'].append('name_hints 只供回查同类型实例或信号，不能用于确定动作、用途、方向和归属。')
        if step_only:
            packet['limitations'].append('只描述该起始步本身。出口未唯一确认，保留命令的适用条件。')
            packet['source_issues'] = list(issues)
        if self.control:
            packet['source_policy'] = self.index.control.policy
            packet['source_issues'] = list(issues)
        if self.run_id:
            packet['run_id'] = self.run_id
        if semantic:
            packet['branch_semantic'] = semantic
        packet['basis'] = stable_id('TB4', [start, end, packet])
        return packet


def _clause_refs(refs, catalog):
    if not isinstance(refs, list) or any(not isinstance(ref, str) or ref not in catalog for ref in refs):
        return None
    return [catalog[ref] for ref in dict.fromkeys(refs)]


def _target_supported(target, parameter, arguments, comment):
    if not parameter:
        return target in comment
    value = named_arguments(arguments).get(parameter.casefold(), '')
    if not value:
        return False
    literal = re.fullmatch(rf'(?:[A-Za-z]+#)?({_NUMBER})', value)
    if literal:
        try:
            return {Decimal(n) for n in re.findall(_NUMBER, target)} == {Decimal(literal[1])}
        except InvalidOperation:
            return False
    value = value.strip("'\"")
    return bool(value and value in target)


def _ground_clause(clause, subject, action, target, catalog, reserved, observed):
    ref = clause.get('source_ref')
    fact = catalog.get(ref) if isinstance(ref, str) else None
    if not fact or not fact['local']:
        return '分句须引用本步指令效果、控制条件或适用注释作为source_ref', []
    if ref in reserved:
        return '该指令已由动作锚点覆盖，补充分句须引用另一项本步证据', []

    category, data = fact['category'], fact['data']
    comment = _comment_text(data.get('comment', ''), observed['from'])
    if category == 'start_comment':
        comment = data['text']
    symbols = _subject_symbols(category, data)
    arguments = ''
    parent = None
    if category in ('bound_write', 'timer_alarm'):
        parent = catalog[data['call_ref']] if category == 'bound_write' else None
    elif category == 'direct_control' and data.get('guard_complete'):
        return '控制条件须引用step_condition或完整放行条件', []
    elif category == 'branch_selector':
        if clause.get('condition_use') != 'check' or action or target:
            return '分支选择信号仅支持判断，省略action和target以保留未知出口', []
    elif category == 'step_condition':
        use = clause.get('condition_use')
        if not isinstance(use, str) or use not in _CONDITION_USES:
            return '本步条件只支持等待或判断，须填写condition_use为wait或check', []
    elif category == 'current_command' and (comment or data.get('role') in {
            'actuator_command', 'signal_write', 'connected_signal', 'source_write'}):
        arguments = data['arguments']
    elif category != 'start_comment':
        return '此引用仅可作上下文，缺少本步动作效果或条件依据', []
    if parent:
        arguments = parent['data']['arguments']
    bound = {s.casefold() for s in symbols} - _EXPRESSION_WORDS - {observed['variable'].casefold(), ''}
    actual = clause.get('subject_symbol', '')
    if not isinstance(actual, str):
        return 'subject_symbol须为引用证据中的完整PLC对象或条件符号', []
    if category in ('step_condition', 'branch_selector') and (issue := name_issue(subject)):
        return issue, []
    if actual.strip() and normalize_symbol(actual).casefold() not in bound:
        return 'subject_symbol与所引用的本步对象或条件不匹配', []
    numeric = category == 'step_condition' and _numeric_predicate(data, actual)
    if numeric:
        if action or target:
            return '该条件的数值判据由源码渲染，请省略action和target', []
    elif category == 'step_condition':
        if 'guard' in fact.get('truncated_fields', ()):
            return '条件已截断，不能从片段推断极性', []
        if issue := contact_issue(data, actual, action, target):
            return issue, []
    elif category != 'branch_selector' and (not action or subject == action):
        return '分句须分别填写具体对象和动作', []
    if not subject:
        return '分句须填写具体对象', []
    if not actual.strip() and (not comment or subject not in comment or action not in comment):
        return '分句须绑定本步对象或条件符号，或引用包含该对象和动作的本步注释', []
    if category == 'current_command':
        op = data.get('command', '').casefold()
        verb = {'coil_set':'置位', 'coil_reset':'复位'}.get(op)
        if verb and (action != verb or target or name_issue(subject)):
            return '线圈置位或复位必须与本步写入指令一致', []
        if op in ('move_write','st_assignment','st_write','expression_write') and data.get('write_value'):
            if action not in ('写入','赋值为','置为') or target != str(data['write_value']):
                return '赋值目标和写入值必须与本步指令一致', []
            return '', [ref]
    parameter = clause.get('target_parameter', '')
    if not isinstance(parameter, str) or (target and not _target_supported(target, parameter.strip(), arguments, comment)):
        return f'目标“{target}”缺少本步注释或调用实参支持', []
    return '', [ref] + ([parent['id']] if parent else [])


def _validate_action_clauses(result, context):
    catalog = {item['id']: item for item in context['evidence']}
    required = set(context['required_actions'])
    actions = result.get('actions')
    if not isinstance(actions, list) or not actions:
        return None, 'B档须提交动作分句actions，逐项交代对象和动作'
    duty = context.get('source_duty', {})
    source_kind = duty.get('kind')
    if duty.get('level') == '待核' and any(isinstance(c, dict) and c.get('condition_use') == 'wait' for c in actions):
        return None, '职责待核时可描述源码所读条件，不能将其写成已确定的等待'
    if (source_kind in ('动作', '其它') and not (duty.get('level') == '暂定' and duty.get('flow_default')) and
            any(isinstance(c, dict) and c.get('condition_use') == 'wait' for c in actions)):
        return None, f'该出口的源码职责为{source_kind}，普通门控须按条件判断描述'
    reasoning, kind = result.get('reasoning'), result.get('kind')
    if not isinstance(kind, str) or not kind.strip() or not isinstance(reasoning, str) or not reasoning.strip():
        return None, '须回传行性质和基于引用的推断说明reasoning'
    if source_kind == '其它' and kind in ('工艺等待', '机械动作'):
        return None, '源码已证实该出口为纯判断，请按逻辑判断描述'
    if source_kind == '第三方动作' and kind in ('工艺等待', '机械动作'):
        return None, '源码已绑定外部设备请求及回执，请按外部设备任务描述'
    legacy = context.get('schema') == LEGACY_CLAUSE_SCHEMA
    if legacy:
        from plc_trace.description.trace_description_legacy import _KINDS, check_v3_phrase
        if kind not in _KINDS:
            return None, '须回传行性质和基于引用的推断说明reasoning'

    observed = next(item['data'] for item in catalog.values() if item['category'] in ('observed_pair', 'source_branch', 'source_step'))
    # A free clause may describe another source effect, but may not rewrite
    # the instruction already covered by a deterministic anchor.
    anchored = {(catalog[ref]['data']['call_ref'], catalog[ref]['data']['actual'].casefold())
                for ref in required}
    reserved = {call for call, _ in anchored}
    reserved.update(item['id'] for item in catalog.values() if item['category'] == 'bound_write'
                    and (item['data']['call_ref'], item['data']['actual'].casefold()) in anchored)
    used, refs, phrases, clause_evidence = set(), [], [], []
    frame = context.get('step_semantics', {})
    names_by_tag, conflicts = {}, set()
    for item in catalog.values():
        if item['category'] == 'exact_mapping' and item['data'].get('lines'):
            tag = item['data']['symbol']
            if tag in names_by_tag and names_by_tag[tag]['data'] != item['data']:
                conflicts.add(tag)
            names_by_tag[tag] = item
    for tag in conflicts:
        names_by_tag.pop(tag)
    verified = {k:v['data']['text'] for k,v in names_by_tag.items()}
    uses_release = False
    writes = {w['write_ref']:w for w in frame.get('writes', ()) if w.get('write_ref')}
    aliases = {}
    for clause in actions:
        if not isinstance(clause, dict):
            return None, '动作分句须为JSON对象'
        selected = _clause_refs(clause.get('evidence_refs', []), catalog)
        if selected is None:
            return None, '动作分句须引用本行证据包中的有效证据ID'
        first_ref = len(refs)
        anchor = clause.get('action_ref')
        if 'route_ref' in clause:
            route = context.get('routing')
            if not route or clause['route_ref'] != route['route_ref'] or len(actions) != 1 or context.get('required_release'):
                return None, '分流引用只适用于本起始步的共同选路说明'
            phrase, issue = route_phrase(route, clause, verified=verified)
            if issue:
                return None, issue
            aliases.update(clause.get('names', {}))
            refs.append(route['route_ref'])
            phrases.append(phrase)
        elif 'write_ref' in clause:
            ref = clause['write_ref']
            if not isinstance(ref, str) or ref not in writes or ref in refs:
                return None, '请引用本写点的唯一写入证据'
            phrase, issue = write_phrase(writes[ref], clause, verified=verified)
            if issue:
                return None, issue
            phrases.append(phrase)
            refs.append(ref)
            if clause.get('name'):
                tag = writes[ref]['target']
                if aliases.get(tag, clause['name']) != clause['name']:
                    return None, '同一证据对象有不同名称'
                aliases[tag] = clause['name']
        elif 'release_ref' in clause:
            release = clause['release_ref']
            if not release or release != frame.get('release_ref') or uses_release:
                return None, '请引用本出口唯一且未重复的release_ref'
            phrase, issue = release_phrase(frame, clause, verified=verified)
            if issue:
                return None, issue
            if any(k in aliases and aliases[k] != v for k,v in clause.get('names', {}).items()):
                return None, '同一证据对象有不同名称'
            aliases.update(clause.get('names', {}))
            uses_release = True
            phrases.append(phrase)
            refs.append(release)
        elif anchor is not None:
            if not isinstance(anchor, str) or anchor not in required or anchor in used:
                return None, 'action_ref须为本行未重复的动作锚点'
            used.add(anchor)
            data = catalog[anchor]['data']
            phrases.append(data['phrase'])
            refs.extend([anchor, data['call_ref'], *data['write_refs']])
            if data['label_ref']:
                refs.append(data['label_ref'])
        else:
            if context.get('required_release'):
                return None, '本写点需要按完整放行条件复核，不能用自由分句代替'
            values = [clause.get(key, '') for key in ('subject', 'action', 'target')]
            if any(not isinstance(v, str) or len(v) > 80 or '\n' in v or '\r' in v for v in values):
                return None, '对象、动作、目标字段须为单行短语'
            subject, action, target = (v.strip() for v in values)
            if legacy:
                issue = check_v3_phrase(subject, action, target, selected, observed['from'], _symbols)
            else:
                issue, grounding = _ground_clause(clause, subject, action, target, catalog, reserved, observed)
                refs.extend(grounding)
            if issue:
                return None, issue
            if not legacy and catalog[clause['source_ref']]['category'] == 'branch_selector':
                subject = f'根据{subject}状态选择分支'
            if not legacy and catalog[clause['source_ref']]['category'] == 'step_condition':
                fact = catalog[clause['source_ref']]
                if terms := _numeric_predicate(fact['data'], clause.get('subject_symbol', '')):
                    choice = next((item for item in fact.get('subjects', [])
                                   if item['symbol'].casefold() == normalize_symbol(clause['subject_symbol']).casefold()), {})
                    subject = choice.get('label') or subject
                    predicate = ' 且 '.join(term['operator'] + term['value'] for term in terms)
                    action = ('是否满足 ' if clause['condition_use'] == 'check' else '满足 ') + predicate
                else:
                    high = single_contact(fact['data'], clause['subject_symbol'])
                    positive = '稳定' if action == '稳定' else '置位'
                    action = ('是否' if clause['condition_use'] == 'check' else '') + (positive if high else '未置位')
                subject = _CONDITION_USES[clause['condition_use']] + subject
            phrases.append(subject + action + target)
        for tag, label in aliases.items():
            if label == verified.get(tag) and label in phrases[-1]:
                refs.append(names_by_tag[tag]['id'])
        refs.extend(item['id'] for item in selected)
        clause_evidence.append((phrases[-1], list(dict.fromkeys(refs[first_ref:]))))
    if context.get('required_release') and not uses_release:
        return None, '遗漏本出口必需的放行条件'
    if missing := required - used:
        labels = [catalog[ref]['data']['object'] for ref in context['required_actions'] if ref in missing]
        return None, '遗漏本步已绑定的动作对象 ' + '、'.join(dict.fromkeys(labels))

    # The same actuator may have alternative commands under different guards.
    # Keep those phrases conditional instead of implying a sequence of moves.
    objects = [catalog[ref]['data']['actual'].casefold() for ref in used]
    prefix = '按分支条件执行，' if len(objects) != len(set(objects)) else ''
    level = ('同类命名推断' if any(catalog.get(ref, {}).get('category') == 'naming_analogy' for ref in refs)
             else '上下文证据推断')
    if len({v.strip().casefold() for v in aliases.values()}) != len(aliases):
        return None, '不同信号不能合并为同一名称'
    if duty.get('level') == '待核' and (kind in ('等待', '工艺等待') or any(p.startswith(('等待', '等候')) for p in phrases)):
        return None, '职责待核时不能以等待作为描述结论'
    return {'desc': prefix + '，'.join(phrases), 'kind': result['kind'], 'uses_release': uses_release,
            'aliases': aliases, 'refs': list(dict.fromkeys(refs)), 'reasoning': reasoning.strip(),
            'evidence_level': level, 'clause_evidence': clause_evidence}, ''


def validate_context_result(result, context):
    """Check provenance/format and unsupported specifics; semantics stay inferred."""
    if not isinstance(result, dict) or result.get('basis') != context.get('basis'):
        return None, 'B档证据版本不匹配'
    if result.get('ok') is not True:
        return None, str(result.get('reason') or 'B档证据不足')
    if context.get('schema') in {SCHEMA, LEGACY_CLAUSE_SCHEMA}:
        return _validate_action_clauses(result, context)
    from plc_trace.description.trace_description_legacy import validate_v2_result
    return validate_v2_result(result, context)
