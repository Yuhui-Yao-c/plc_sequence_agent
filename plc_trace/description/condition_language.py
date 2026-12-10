"""Render predicates from PLC expressions. A language model may name operands, never operators."""
import re

from plc_trace.analysis.boundary_logic import TRUE, FALSE, negate
from plc_trace.analysis.wait_conditions import bool_test, operands, required, variable_rhs, without
from plc_trace.source.source_expressions import source_condition

_OPERATORS = {'eq': '=', 'ne': '≠', 'veq': '=', 'vne': '≠', 'gt': '>', 'ge': '≥', 'lt': '<', 'le': '≤'}
_JOINS = {'and': '且', 'or': '或', 'xor': '异或'}


def _exclusive_pair(expr, names):
    """Two fully complementary conjunctions, not just two parallel branches."""
    if expr.kind != 'or' or len(expr.args) != 2:
        return
    a, b = expr.args
    if any(t.kind != 'and' or len(t.args) != 2 for t in (a, b)):
        return
    if {negate(t).key() for t in a.args} != {t.key() for t in b.args}:
        return
    yes = [t for t in (*a.args, *b.args) if t.kind == 'eq']
    if (len(yes) != 2 or sum(t.kind == 'eq' for t in a.args) != 1 or
            yes[0].args[1] != yes[1].args[1] or yes[0].args[0].casefold() == yes[1].args[0].casefold()):
        return
    labels = [names.get(t.args[0], t.args[0]) for t in yes]
    return '、'.join(labels) + f'恰有一项等于{yes[0].args[1]}'


def _group(terms, op, names):
    """Compact only actual contiguous members with the same operator and label stem."""
    if op not in ('and', 'or') or len(terms) < 2:
        return
    templates, indices = set(), []
    for term in terms:
        if test := bool_test(term):
            if not any(operands(term)):
                return
            key, high = test
            suffix = '置位' if high else '未置位'
        elif term.kind in _OPERATORS and not variable_rhs(term):
            key, val = term.args
            suffix = _OPERATORS[term.kind] + str(val)
        else:
            return
        # Exactly one numeric part in each rendered operand. Also check the
        # underlying tag family, so aliases cannot merge unrelated devices.
        label = names.get(key, key)
        digits = re.findall(r'\d+', label)
        if len(digits) != 1 or len(digits[0]) > 12 or digits != re.findall(r'\d+', key):
            return
        if digits[0].startswith('0') and len(digits[0]) > 1:
            return
        templates.add((re.sub(r'\d+', '#', key), *label.split(digits[0]), suffix))
        indices.append(int(digits[0]))
    # Sparse controller addresses can be very far apart. Never allocate the gap.
    if len(templates) != 1 or len(set(indices)) != len(indices) or max(indices) - min(indices) + 1 != len(indices):
        return
    _, left, right, suffix = templates.pop()
    quantifier = '均' if op == 'and' else '至少一项'
    return f'{left}{min(indices)}～{max(indices)}{right}{quantifier}{suffix}'


def render(expr, names=None):
    """None means the entire condition cannot be expressed. Never drop an unknown arm."""
    names = names or {}
    if test := bool_test(expr):
        symbol, high = test
        if not any(operands(expr)):
            return None
        return names.get(symbol, symbol) + ('置位' if high else '未置位')
    if expr.kind in _OPERATORS:
        left, right = expr.args
        rhs = names.get(right, right) if variable_rhs(expr) else right
        return f'{names.get(left, left)}{_OPERATORS[expr.kind]}{rhs}'
    if expr.kind == 'not':
        inner = render(expr.args[0], names)
        return f'非（{inner}）' if inner else None
    if expr.kind not in _JOINS:
        return None
    if brief := _exclusive_pair(expr, names) or _group(expr.args, expr.kind, names):
        return brief
    parts = []
    for term in expr.args:
        phrase = render(term, names)
        if not phrase:
            return None
        bracket = term.kind in _JOINS and term.kind != expr.kind
        parts.append(f'（{phrase}）' if bracket else phrase)
    return _JOINS[expr.kind].join(parts)


# Preserve the narrow, previously documented single-contact answers. A new answer
# can omit the verb altogether. Neither a valid reference nor a name proves polarity.
def single_contact(data, symbol):
    # A series contact remains necessary when a different conjunct is opaque.
    # required() intersects all alternatives and never promotes an optional arm.
    if not data.get('guard'):
        return None
    expr = source_condition(data['guard'])
    levels = {test[1] for atom in required(expr).values()
              if (test := bool_test(atom)) and any(operands(atom)) and test[0].casefold() == symbol.casefold()}
    return next(iter(levels)) if len(levels) == 1 else None


def contact_issue(data, symbol, action, target):
    level = single_contact(data, symbol)
    if level is None:
        return '该触点不是本出口必需的单一电平，请引用完整放行条件'
    verbs = ('置位', '为真', '接通', '稳定') if level else ('复位', '未置位', '为假', '断开')
    if target or (action and action.removeprefix('是否') not in verbs):
        return '触点极性由源码确定，请省略action和target'
    return ''


def name_issue(text):
    if (not isinstance(text, str) or not text.strip() or len(text) > 50 or not re.fullmatch(r'[\w .\-\[\]（）()]+', text) or
            re.search(r'[\n\r=<>≠≤≥，。；、]|(?:置位|复位|为真|为假|等待|时放行|转步|执行|启动|发出|判定|已完成|未完成|且|或|大于|小于|等于|为零|有效时|无效时)'
                      r'|\b(?:AND|OR|NOT|XOR|FALSE|TRUE)\b', text, re.I)):
        return '工艺名称只能填写对象，判据和操作由程序生成'
    return ''


def validate_names(names, tags, *, verified=None):
    if not isinstance(names, dict) or set(names) - tags:
        return '名称没有绑定本写点的条件或指令对象'
    for key, value in names.items():
        if issue := name_issue(value):
            return issue
        # A station or device number can differ from the PLC array index. Only
        # the exact scoped XML label may introduce that additional number.
        if value != (verified or {}).get(key) and set(re.findall(r'\d+', value)) - set(re.findall(r'\d+', key)):
            return '工艺名称的编号须与引用对象一致'
    if len({names.get(tag, tag).strip().casefold() for tag in tags}) != len(tags):
        return '不同信号不能合并为同一名称'
    return ''


def route_phrase(route, clause, *, verified=None):
    if set(clause) - {'route_ref', 'names', 'evidence_refs'}:
        return '', '未确定的出口只可描述分流依据'
    names = clause.get('names', {})
    if issue := validate_names(names, set(route['symbols']), verified=verified):
        return '', issue
    if route['selectors']:
        return '按条件分流，' + '，'.join(f'步{end}需{names.get(tag,tag)}' for end, tag in route['selectors']), ''
    objects = '、'.join(names.get(k,k) for k in route['symbols'][:3])
    more = '等' if len(route['symbols']) > 3 else ''
    if len(route['destinations']) == 1:
        return f"核对步{route['destinations'][0]}的候选条件（{objects}{more}）", ''
    return '根据' + objects + more + '选择步' + '、'.join(map(str,route['destinations'])), ''


def release_phrase(fact, clause, *, verified=None):
    """The cited tree belongs to one source write; labels cannot select a different path."""
    if set(clause) - {'release_ref', 'names', 'group_name', 'focus', 'evidence_refs'}:
        return '', '放行分句不能指定操作或改写判据'
    names = clause.get('names', {})
    expr = source_condition(fact['condition'])
    if expr in (TRUE, FALSE) or not fact['complete']:
        return '', '本出口放行条件未完整解析'
    tags = set(operands(expr))
    latch = fact.get('latch')
    if latch:
        tags.add(latch['target'])
    if issue := validate_names(names, tags, verified=verified):
        return '', issue
    if 'group_name' in clause:
        group = clause['group_name']
        tests = [bool_test(t) for t in expr.args] if expr.kind == 'and' else []
        if (names or latch or 'focus' in clause or not tests or not all(tests)
                or len({t[1] for t in tests}) != 1 or name_issue(group) or re.search(r'\d', group)):
            return '', '合并名称仅适用于同极性、全部必需的触点组'
        level = '置位' if tests[0][1] else '未置位'
        count = '两' if len(tests) == 2 else str(len(tests))
        return f'确认{count}路{group}信号均{level}', ''
    body = render(expr, names)
    if not body:
        return '', '无法完整渲染本出口条件'
    # A long series chain may be summarized by naming entire conjuncts. Never
    # use a single arm of an OR, or describe a subset as sufficient to advance.
    if 'focus' in clause:
        focus = clause['focus']
        if (latch or fact.get('producers') or expr.kind != 'and' or not isinstance(focus, list)
                or not focus or any(not isinstance(tag, str) or tag not in tags for tag in focus)):
            return '', '摘要只可选用本出口完整的串联条件'
        keep = [t for t in expr.args if set(operands(t)).intersection(focus)]
        if len(keep) < len(expr.args):
            body = '且'.join(f'（{render(t, names)}）' if t.kind in _JOINS else render(t, names) for t in keep)
            return '核对' + body + '等条件', ''
    if latch:
        target = names.get(latch['target'], latch['target'])
        start = render(source_condition(latch['start']), names)
        stop = source_condition(latch['stop'])
        feedback = render(without(expr, set(required(stop))), names)
        suffix = f'，核对{feedback}' if feedback else ''
        return f'{start}时发出{target}指令，{render(stop, names)}时撤销{suffix}', ''
    return '核对' + body, ''


def write_phrase(data, clause, *, verified=None):
    if set(clause) - {'write_ref', 'name', 'evidence_refs'}:
        return '', '写入分句只能提供name及辅助引用'
    name = clause.get('name', data['target'])
    if name != data['target'] and (issue := validate_names({data['target']:name}, {data['target']}, verified=verified)):
        return '', issue
    verb = {'coil_set':'置位', 'coil_reset':'复位'}[data['operation']]
    return '按条件' + verb + name, ''
