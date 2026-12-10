"""Bind process names in a dispatch note to writes of the same cursor on that rung."""
from collections import defaultdict
import re

from plc_trace.analysis.boundary_logic import TRUE, combine, compatible
from plc_trace.source.source_expressions import required_atoms, source_condition


NUMBER = r'[+-]?[0-9]+'
ENTRY = re.compile(rf'^\s*(?:(?:步|step\b|\#)\s*)?({NUMBER})'
                   r'(?:\s*(?:[-—:：>]+|→)\s*|\s+|(?=[\u3400-\u9fff]))(.+?)\s*$', re.I)
DECISION = re.compile(r'判断|选择|分支|分流|跳转|\b(?:select\w*|dispatch\w*|branch\w*|route|decide)\b', re.I)
JUMP = re.compile(rf'(?:跳转(?:到|至)?|转入|转至|转到|go\s+to\s+(?:step\s+)?|→)\s*({NUMBER})\s*(?:步)?', re.I)
VALUE_LEGEND = re.compile(r'状态码|结果码|故障码|状态字|取值说明|编码说明|枚举|\b(?:legend|status codes?)\b', re.I)
INLINE_ENTRY = re.compile(rf'\s{{2,}}(?=(?:步\s*|step\s+)?{NUMBER}(?:\s+|[-—:：]))', re.I)


def branch_selectors(writes, *, integers=False):
    """Find a shared operand that every exit requires with a branch-specific value."""
    if len(writes) < 2 or not all(w.get('guard_complete') for w in writes):
        return
    kinds = {'signal', 'not', 'eq'} if integers else {'signal', 'not'}
    alternatives = []
    for write in writes:
        terms, conflicting = {}, set()
        for atom in required_atoms(source_condition(write['guard']), kinds).values():
            if atom.kind == 'signal':
                name, value = atom.args[0], True
            elif atom.kind == 'not' and atom.args[0].kind == 'signal':
                name, value = atom.args[0].args[0], False
            elif atom.kind == 'eq' and type(atom.args[1]) is int:
                name, value = atom.args
            else:
                continue
            if name.startswith('__source_predicate_'):
                continue
            key = name.casefold()
            if key in terms and (type(terms[key][1]) is not type(value) or terms[key][1] != value):
                conflicting.add(key)
            terms[key] = (name, value)
        alternatives.append({k: v for k, v in terms.items() if k not in conflicting})
    for key in sorted(set.intersection(*(set(terms) for terms in alternatives))):
        values = [terms[key][1] for terms in alternatives]
        if len(set(values)) > 1 and len({type(v) for v in values}) == 1:
            yield {'condition_symbols': [alternatives[0][key][0]], 'scope': writes[0]['scope'],
                   'from': writes[0]['from'],
                   'exits': [{'to': w['to'], 'source_id': w['source_id'], 'source_line': w['source_line'],
                              'required_value': value} for w, value in zip(writes, values)]}


def _distinct_boolean_guards(writes):
    """Remove universally required contacts, preserving series and parallel paths."""
    guards = [source_condition(w['guard']) for w in writes]
    common = set.intersection(*(set(required_atoms(g, {'eq', 'signal', 'not'})) for g in guards))

    def residual(expr):
        if expr.key() in common:
            return TRUE
        if expr.kind in ('and', 'or'):
            return combine(expr.kind, *(residual(term) for term in expr.args))
        return expr

    def contact_count(expr):
        if expr.kind in ('and', 'or'):
            return sum(contact_count(term) for term in expr.args)
        valid = expr.kind == 'signal' or (expr.kind == 'not' and expr.args[0].kind == 'signal')
        return 1 if valid else float('inf')

    remainders = [residual(g) for g in guards]
    if (not all(1 <= contact_count(g) <= 3 and len(g.text()) <= 140 for g in remainders)
            or len({g.key() for g in remainders}) < 2):
        return {}
    values = {}
    for w, g in zip(writes, remainders):
        if g.kind == 'signal':
            text = g.text() + '=TRUE'
        elif g.kind == 'not':
            text = g.args[0].text() + '=FALSE'
        else:
            text = g.text()
        values[w['source_id']] = [text]
    return values


def _conditional_descriptions(edges, raw):
    heading = ENTRY.fullmatch(raw.strip())
    if not heading or int(heading[1]) != edges[0].start or not DECISION.search(heading[2]):
        return {}
    if not all(e.guard_known and compatible(source_condition(e.site['guard']), e.site.get('selector', e.channel),
                                         e.start, check_remaining=True) for e in edges):
        return {}
    writes = [{**e.site, 'from': e.start, 'to': e.end, 'source_id': e.id} for e in edges]
    selectors = list(branch_selectors(writes, integers=True))
    readings = defaultdict(list)
    if 1 <= len(selectors) <= 2:
        for selector in selectors:
            name, = selector['condition_symbols']
            for arm in selector['exits']:
                value = arm['required_value']
                value = ('TRUE' if value else 'FALSE') if isinstance(value, bool) else str(value)
                readings[arm['source_id']].append(f'{name}={value}')
    if len({tuple(p) for p in readings.values()}) < len(edges):
        readings = _distinct_boolean_guards(writes) or readings
    return {ident: dict(mode='condition', heading=heading[2].strip(), predicates=terms)
            for ident, terms in readings.items()}


def _options(raw, start, targets):
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    head = ENTRY.fullmatch(lines[0]) if lines else None
    if not head or int(head[1]) != start:
        return None
    labels = {}
    for line in lines[1:]:
        transfers = list(JUMP.finditer(line))
        if transfers:
            if len(transfers) != 1:
                return None
            jump, = transfers
            suffix = line[jump.end():].strip()
            if suffix and not re.match(r'^[-—:：]', suffix):
                # Without a delimiter only an attached process name is safe to read.
                named = (jump[0].rstrip().endswith('步') and re.search(r'(流程|动作|工艺|分支)$', suffix)
                         and not re.match(r'后|之后|然后|前|时|若|如果|再|并', suffix))
                if not named:
                    return None
            entries = [(int(jump[1]), suffix.lstrip('-—:：').strip())]
        else:
            # Numbered process names are meaningful under a decision heading.
            # A register value legend or a note for several sequential steps is different.
            if not DECISION.search(head[2]) or VALUE_LEGEND.search(head[2]):
                return None
            matches = [ENTRY.fullmatch(s) for s in INLINE_ENTRY.split(line)]
            if not all(matches):
                return None
            entries = [(int(m[1]), m[2].strip()) for m in matches]
        for target, label in entries:
            if target == start or (target in labels and labels[target][0] != label):
                return None
            labels[target] = label, line
    matched = {n: item for n, item in labels.items() if n in targets and any(c.isalpha() for c in item[0])}
    if len({v[0] for v in matched.values()}) >= 2:
        return head[2].strip(), matched, set(labels) == set(matched) == targets
    return None


def dispatch_annotations(graph):
    """Return per-write and whole-start readings. Associate before Trace admission."""
    networks = defaultdict(list)
    for edge in graph.writes.values():
        site = edge.site
        raw = site.get('network_comment') or site.get('comment', '')
        if raw and site.get('network') not in (None, ''):
            networks[edge.body[1:], site['network'], raw].append(edge)
    branches, starts = {}, {}
    for (_, _, raw), edges in networks.items():
        owners = {(edge.channel, edge.start) for edge in edges}
        if len(owners) != 1 or len(edges) < 2:
            continue
        state, = owners
        if '\n' not in raw:
            branches.update(_conditional_descriptions(edges, raw))
            continue
        parsed = _options(raw, state[1], {edge.end for edge in edges})
        if not parsed:
            continue
        heading, labels, complete_menu = parsed
        options = []
        for edge in edges:
            if edge.end not in labels:
                if '\n' in edge.site.get('comment', ''):
                    branches[edge.id] = dict(mode='heading', heading=heading)
                continue
            label, quote = labels[edge.end]
            option = dict(to=edge.end, label=label, quote=quote, write=edge.id,
                          scope=edge.site['scope'], network=edge.site['network'], source_line=edge.site['source_line'])
            branches[edge.id] = dict(mode='exit', heading=heading, options=[option])
            options.append(option)
        # A summary represents the entire sampled start. An unlisted writer,
        # unknown destination or separate routine can change its choices.
        if (len(edges) == len(graph.outgoing[state]) and not graph.unresolved.get(state)
                and not graph.unresolved.get((state[0], None))):
            if complete_menu:
                starts[state] = dict(mode='start', heading=heading, options=sorted(options, key=lambda o: (o['to'], o['write'])))
            elif any('\n' in e.site.get('comment', '') for e in edges):
                starts[state] = dict(mode='heading', heading=heading)
    return branches, starts


def annotated_description(info):
    if wording := info.get('named_wording'):
        return wording['text']
    note = info.get('dispatch_annotation')
    if not note:
        return info.get('description', '')
    if note['mode'] in ('branch', 'observation'):
        return note['text']
    if note['mode'] == 'heading':
        return note['heading']
    if note['mode'] == 'condition':
        return note['heading'] + '（' + ' 且 '.join(note['predicates']) + '）'
    labels = list(dict.fromkeys(o['label'] for o in note['options']))
    if note['mode'] == 'exit':
        return f'选择“{labels[0]}”分支'
    return note['heading'] + '（' + '、'.join(labels) + '）'
