"""Resolve screen wording against storage declarations, then name operands of a single PLC write."""
from collections import defaultdict
import json
import re

from lxml import etree
from plc_trace.analysis.feedback_successor import implies_at
from plc_trace.analysis.successor_graph import tag
from plc_trace.capture.station_scope import declaration
from plc_trace.source.hmi_index import BINDINGS, load_project
from plc_trace.source.plcopen_trace_control import StateTypes
from plc_trace.source.source_expressions import source_condition
from plc_trace.trace.branch_report import EVIDENCE_FILE
from plc_trace.trace.phase_replay import PLAN_FILE

MEMBER = r'[^\W\d]\w*(?:\[\s*-?\d+(?:\s*,\s*-?\d+)*\s*\])*'
SYMBOL = re.compile(rf'{MEMBER}(?:\.{MEMBER})*')
EDGE = re.compile(rf'@condition\(({SYMBOL.pattern})\s+@wired_output\((falling|rising)#(\d+)\)\)', re.I)
HAN = re.compile(r'[\u3400-\u9fff]')
STATE_ROLES = {'direct', 'pointText', 'point'}


def canonical(value):
    return re.sub(r'\s+', '', value).casefold()


def caption(raw):
    text = ''.join(raw.strip().splitlines()).strip()
    return text if HAN.search(text) and len(text) <= 64 else ''


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


class TermResolver:
    def __init__(self, index, plc, digest, plcopen):
        self.enrolled = index.get('plc_sha256') == digest
        self.tags = defaultdict(list)
        self.review = {}
        self.device_anchors = {}
        self.types = None
        self.groups = defaultdict(set)
        self.cache = {}
        if index.get('plc_sha256') and not self.enrolled:
            self.review['project'] = '索引指定的 PLC 工程摘要不符'
            return
        if plcopen and index['connections']:
            root = etree.parse(str(plc), etree.XMLParser(huge_tree=True, resolve_entities=False, no_network=True)).getroot()
            self.types = StateTypes(root, root.iter('{*}pou'))
            for group in root.iter('{*}globalVars'):
                if any(tag(p) == 'globalVars' for p in group.iterancestors()):
                    continue
                for var in group.findall('{*}variable'):
                    self.groups[var.get('name', '').casefold()].add(group.get('name', '').casefold())
        if not self.types and not self.enrolled:
            if index['connections']:
                self.review['project'] = '该 PLC 格式需要带有工程摘要和程序作用域的通信映射'
            return
        for conn in index['connections']:
            anchors = {}
            entries = []
            for item in conn['tags']:
                parts = item['symbol'].split('.', 2)
                group = None
                if self.enrolled and item.get('plc_symbol'):
                    path = item['plc_symbol']
                elif len(parts) == 3 and parts[0].casefold() == 'application':
                    group, path = parts[1].casefold(), parts[2]
                else:
                    continue
                if SYMBOL.fullmatch(path):
                    path = canonical(path)
                    entries.append((path, group, item))
                    root = re.split(r'[.\[]', path)[0]
                    if (not self.enrolled and item['uses'] and self.types and group and self.groups[root] == {group}
                            and (root not in anchors or not anchors[root]['structured'])):
                        typ, decls = self.types.resolve(path, '')
                        if typ is not None and tag(typ) not in ('pou','array','struct'):
                            anchors[root] = dict(tag=item['symbol'], line=decls[0][1].sourceline,
                                                 structured=path != root)
            # A single common switch on a different machine is insufficient project identity.
            # Count independent storage roots, not 500 array indices of the same object.
            if self.enrolled or (len(anchors) >= 2 and any(a['structured'] for a in anchors.values())):
                self.device_anchors[conn['id']] = sorted(anchors.values(), key=lambda a:(not a['structured'],a['tag']))[:2]
            else:
                self.review['device/' + conn['id']] = '缺少独立的结构或数组声明与另一组变量互证'
            # Keep all candidates so that another PLC connection cannot inherit an ambiguous tag.
            for path, group, item in entries:
                self.tags[path].append((conn['id'], group, item))

    def lookup(self, symbol, scope):
        key = scope, canonical(symbol)
        if key not in self.cache:
            self.cache[key] = self._lookup(symbol, scope)
        return self.cache[key]

    def _lookup(self, symbol, scope):
        path = canonical(symbol)
        # An explicit GVL qualifier may appear on the PLC side as well.
        first, dot, rest = path.partition('.')
        qualified = bool(dot and self.groups.get(re.split(r'[.\[]', rest)[0]) == {first})
        if qualified:
            path = rest
        root = re.split(r'[.\[]', path)[0]
        candidates = []
        for device, group, item in self.tags.get(path, ()):
            if item.get('scope') and item['scope'] != scope:
                continue
            if group is not None:
                if not self.types or self.groups[root] != {group}:
                    continue
                if not qualified and root in self.types.locals.get(scope, {}):
                    continue
            elif not item.get('scope') and (not self.types or (not qualified and root in self.types.locals.get(scope, {}))):
                continue
            candidates.append((device, item))
        if not candidates:
            return None
        if len(candidates) != 1:
            self.review[scope + '/' + symbol] = '完整符号对应多个设备或标签'
            return None
        # A digest-bound external adapter can name storage in non-PLCopen exports.
        typ, decls = self.types.resolve(path, '' if qualified else scope) if self.types else (None, [])
        if self.types and (typ is None or tag(typ) in ('array', 'struct', 'pou')):
            return None
        device, item = candidates[0]
        if device not in self.device_anchors:
            return None
        note = ''
        if decls:
            declared, indexed = declaration(decls[-1][1])
            leaf = path.rsplit('.',1)[-1]
            if '[' in leaf:
                notes = {caption(row['text']) for row in indexed.get(leaf,())}
                note = next(iter(notes)) if len(notes) == 1 else ''
            else:
                note = caption(declared['text'])
        states, names, origins, screens = defaultdict(set), set(), [], []
        for use in item['uses']:
            role = use['role']
            if role == 'binding' and caption(use.get('title', '')):
                screens.append(use)
            if role not in STATE_ROLES:
                continue
            for state in use['states']:
                text = caption(state['text'])
                if role == 'pointText':
                    text = re.sub(r'^[XY]\d{6}\s*', '', text)
                if not text:
                    continue
                if role == 'direct':
                    if 'value' not in state:
                        continue
                    states[state['value']].add(text)
                else:
                    names.add(text)
                origins.append((use, state))
        conflicts = any(len(s) != 1 for s in states.values()) or len(names) > 1
        all_text = names.union(*(states.values()))
        if conflicts or (names and len(all_text) > 1):
            self.review[scope + '/' + symbol] = '同一状态或点名有不同画面文字'
            return None
        if not origins and not (note and screens and len({s['title'] for s in screens}) == 1):
            if item['uses']:
                self.review[scope + '/' + symbol] = '控件用途或状态不足以命名：' + '、'.join(sorted({u['role'] for u in item['uses']}))
            return None
        return dict(symbol=symbol, device=device, tag=item['symbol'], tag_offset=item['offset'], note=note,
                    plc_type=tag(typ).upper() if typ is not None else item.get('plc_type', ''),
                    states={v:next(iter(s)) for v,s in states.items()},
                    name=next(iter(all_text)) if len(all_text) == 1 and (names or {0, 1} <= states.keys()) else '',
                    origins=origins, screens=screens, declaration_line=decls[-1][1].sourceline if decls else None)

    def plc_name(self, symbol, scope):
        if not self.types or not SYMBOL.fullmatch(str(symbol)):
            return symbol
        typ, chain = self.types.resolve(symbol, scope)
        if typ is None or not chain or '[' in symbol.rsplit('.', 1)[-1]:
            return symbol
        return caption(declaration(chain[-1][1])[0]['text']) or symbol


def proof(term, use, state=None):
    fields = {k:use[k] for k in ('role','title','window','control','offset','fields','text_control','table','code','actions') if k in use}
    return {**fields, 'device':term['device'], 'tag':term['tag'], 'tag_offset':term['tag_offset'],
            'symbol':term['symbol'], 'declaration_line':term['declaration_line'], **({'state':state} if state is not None else {})}


def operand(term, value=None, relation='signal'):
    if not term or not term['origins']:
        return None
    state = value if relation in ('eq','ne','signal') else None
    label = term['states'].get(state)
    generic = term['name']
    if label and not generic:
        equality = ('≠' if relation == 'ne' else '=')
        text = (('非' if relation == 'ne' else '') if relation == 'signal' else term['symbol'] + equality) + '“' + label + '”'
        refs = [proof(term,u,s) for u,s in term['origins'] if s.get('value') == state]
    elif relation in ('rising','falling') and not generic and term['plc_type'].upper() == 'BOOL' and {0,1} <= term['states'].keys():
        a, b = (0,1) if relation == 'rising' else (1,0)
        text = f"{term['symbol']}由“{term['states'][a]}”变为“{term['states'][b]}”"
        refs = [proof(term,u,s) for u,s in term['origins'] if s.get('value') in (a,b)]
    elif generic:
        quoted = '“' + generic + '”'
        if relation == 'signal':
            text = quoted + ('置位' if value else '未置位')
        elif relation in ('falling','rising'):
            text = quoted + ('信号由1变为0' if relation == 'falling' else '信号由0变为1')
        elif relation == 'name':
            text = quoted
        else:
            op = {'eq':'=', 'ne':'≠', 'lt':'<', 'le':'≤', 'gt':'>', 'ge':'≥'}[relation]
            text = f'{quoted}{op}{value}'
        refs = [proof(term,u,s) for u,s in term['origins']]
    else:
        return None
    return text, refs


def guard_wording(raw, scope, resolver, selector='', *, whole=False):
    # A differentiated edge can be named only when its own contact and polarity are present.
    edges = {}
    def encode(match):
        key = 'HmiEdgeContact' + match[3]
        if re.search(r'\b' + key + r'\b', raw, re.I):
            return match[0]
        edges[key.casefold()] = (match[1],match[2].lower())
        return key

    expr = source_condition(EDGE.sub(encode, raw))
    def render(node, invert=False):
        kind, args = node.kind, node.args
        if kind in ('and','or','xor'):
            children = [render(child) for child in args]
            if any(not text for text,_ in children):
                return '', []
            if kind == 'or' and all(c.kind == 'eq' for c in args) and len({canonical(c.args[0]) for c in args}) == 1:
                sym = args[0].args[0]
                term = resolver.lookup(sym, scope)
                if term and not term['name'] and all(c.args[1] in term['states'] for c in args):
                    name = resolver.plc_name(sym,scope) if '[' not in sym else sym
                    name = re.sub(r'[（(]\s*-?\d+\s*[/：:=].*[）)]$', '', name).rstrip() or sym
                    return str(name) + '为' + '或'.join('“' + term['states'][c.args[1]] + '”' for c in args), [p for _,refs in children for p in refs]
            glue = {'and':'且','or':'或','xor':'异或'}[kind]
            words = ['（' + text + '）' if child.kind in ('and','or','xor') and child.kind != kind else text
                     for child,(text,_) in zip(args,children)]
            return glue.join(words), [p for _,refs in children for p in refs]
        if kind == 'not':
            if args[0].kind == 'signal':
                return render(args[0], True)
            val, refs = render(args[0])
            return ('非（' + val + '）', refs) if val else ('', [])
        if kind == 'signal':
            sym = args[0]
            if edge := edges.get(sym.casefold()):
                item = operand(resolver.lookup(edge[0],scope), relation=edge[1])
                return (('非' if invert else '') + item[0], item[1]) if item else ('', [])
            if not SYMBOL.fullmatch(sym):
                return '', []
            term = resolver.lookup(sym,scope)
            item = operand(term, int(not invert)) if term and term['plc_type'].upper() == 'BOOL' else None
            if item:
                return item
            name = resolver.plc_name(sym,scope)
            return str(name) + ('未置位' if invert else '置位'), []
        if kind in ('eq','ne','lt','le','gt','ge'):
            lhs, rhs = args
            if not SYMBOL.fullmatch(lhs):
                return '', []
            item = operand(resolver.lookup(lhs,scope), rhs, kind)
            return item or (node.text(), [])
        if kind in ('veq','vne','const'):
            return node.text(), []
        return '', []

    if whole:
        return render(expr)
    parts, refs = [], []
    for clause in (expr.args if expr.kind == 'and' else (expr,)):
        if clause.kind in ('eq','ne') and canonical(clause.args[0]) == canonical(selector):
            continue
        text, proof_rows = render(clause)
        if proof_rows and len(text) <= 180:
            parts.append((clause.kind, text))
            refs.extend(proof_rows)
    if len(parts) == 1:
        return parts[0][1], refs
    return '且'.join('（' + text + '）' if kind in ('or','xor') else text for kind,text in parts), refs


def conflicting_annotation(info, resolver):
    """Report a single named state asserted in a heading but excluded by a mandatory PLC contact."""
    heading = re.sub(r'^\s*\d+\s*[:：、-]\s*', '', info.get('description','')).strip(' 。')
    if not heading:
        return None
    site = info['site']
    expr = source_condition(site['guard'])
    for clause in (expr.args if expr.kind == 'and' else (expr,)):
        if clause.kind == 'signal':
            sym, value = clause.args[0], 1
        elif clause.kind == 'not' and clause.args[0].kind == 'signal':
            sym, value = clause.args[0].args[0], 0
        elif clause.kind == 'eq':
            sym, value = clause.args
        else:
            continue
        term = resolver.lookup(sym, site.get('program',''))
        if not term or value not in term['states'] or len(set(term['states'].values())) < 2:
            continue
        chosen = term['states'][value]
        for other in set(term['states'].values()) - {chosen}:
            if re.fullmatch(r'(?:等待|确认|选择|要求|切换至|设为|使用)?' + re.escape(other) + r'(?:模式|状态|方式)?', heading):
                return dict(annotation=heading,symbol=sym,value=value,screen=chosen)
    return None


def write_wording(info, resolver):
    site = info['site']
    direct = info.get('direct') or []
    if not direct or not site.get('guard_complete'):
        return '', []
    selector, step = site.get('selector'), direct[0].get('from')
    if not selector or not isinstance(step, int):
        return '', []
    guard = source_condition(site['guard'])
    conjuncts = guard.args if guard.kind == 'and' else (guard,)
    words, evidence = [], []
    for cmd in info.get('start_commands', ()):
        src, dest = str(cmd.get('write_value', '')), str(cmd.get('arguments', ''))
        if (cmd.get('command') not in {'move_write','coil_set','coil_reset','st_write'}
                or not cmd.get('guard_complete') or not SYMBOL.fullmatch(dest)
                or canonical(dest) == canonical(selector) or cmd.get('body') != site.get('body')
                or not cmd.get('network') or cmd['network'] != site.get('network')):
            continue
        scope = cmd.get('program', '')
        term = resolver.lookup(dest, scope)
        refs, text = [], ''
        scalar = {'TRUE':1,'FALSE':0}.get(src.upper())
        if scalar is None and re.fullmatch(r'-?\d+', src):
            scalar = int(src)
        if scalar is not None and term:
            item = operand(term, scalar, 'eq')
            if item:
                label = term['states'].get(scalar)
                if label and not term['name']:
                    text = f'将 {dest} 设为“{label}”（{scalar}）'
                else:
                    text = f'将“{term["name"]}”设为 {src}'
                refs = item[1]
        elif SYMBOL.fullmatch(src):
            parameter = resolver.lookup(src, scope)
            if (parameter and parameter['note'] and parameter['screens']
                    and len({u['title'] for u in parameter['screens']}) == 1):
                text = f"将“{parameter['note']}”写入 {dest}"
                refs = [{**proof(parameter,u), 'parameter_label':parameter['note']} for u in parameter['screens']]
                equal = {canonical(src),canonical(dest)}
                if any(c.kind == 'veq' and set(map(canonical,c.args)) == equal for c in conjuncts):
                    text += '，核对设定值一致'
        if refs and implies_at(guard, source_condition(cmd['guard']), selector, step):
            words.append(text)
            evidence.extend({**ref, 'write_id':cmd['id'], 'write_line':cmd['source_line'],
                             'from':src, 'to':dest} for ref in refs)
    return '，'.join(dict.fromkeys(words)), evidence


def prepare(selection, plc, run, digest, plcopen):
    index = load_project(selection, run)
    resolver = TermResolver(index, plc, digest, plcopen)
    branches = read_json(run / EVIDENCE_FILE)['branches']
    plans = read_json(run / PLAN_FILE)['branches'] if (run / PLAN_FILE).exists() else {}
    records = {}
    def save(key, wording, refs, site, expression):
        if not refs:
            return
        unique = {json.dumps(r, sort_keys=True, ensure_ascii=False):r for r in refs}
        records[key] = dict(text=wording, project_sha256=index['project_sha256'], adapter=index['adapter'],
                            evidence=list(unique.values()), scope=site.get('scope',''),
                            source_line=site.get('source_line'), expression=expression)
    if resolver.device_anchors:
        for key, info in branches.items():
            site = info.get('site') or {}
            guard = site.get('guard','')
            if not guard:
                continue
            phrase, refs = guard_wording(guard, site.get('program',''), resolver, site.get('selector',''))
            move, move_refs = write_wording(info, resolver)
            words = '，'.join(filter(None, (move, '放行条件含' + phrase if refs else '')))
            save(key, words, move_refs + refs, site, guard)
            profile = info.get('branch_semantic') or {}
            if key in records and not move and profile.get('display') and profile.get('difference') and not profile.get('partial_display'):
                translated, used = guard_wording(profile['difference'], site.get('program',''), resolver, whole=True)
                if used and len(translated) <= 180 and all(ref in refs for ref in used):
                    records[key]['outlet_display'] = {'source':profile['display'], 'text':translated}
            if key in records and (conflict := conflicting_annotation(info, resolver)):
                records[key]['annotation_conflict'] = conflict
                resolver.review[key] = '步注释与本出口的必要状态不一致'
        for plan in plans.values():
            if plan.get('review'):
                continue
            for phase in plan['phases']:
                expr = plan.get({'action':'done','before':'before','after':'after'}.get(phase['role'],''), '')
                if expr:
                    phrase, refs = guard_wording(expr, plan['source'].get('program',''), resolver)
                    save(phase['id'], ('完成条件含' if phase['kind'] == '动作' else '放行条件含') + phrase,
                         refs, plan['source'], expr)
    count_phases = sum('/' in k for k in records)
    stats = dict(status='matched' if records else 'no_match' if index['connections'] else 'unsupported',
                 adapter=index['adapter'], project_sha256=index['project_sha256'], plc_sha256=digest,
                 connections=len(index['connections']), tags=sum(len(c['tags']) for c in index['connections']),
                 branches=len(records)-count_phases, phases=count_phases, reviews=len(resolver.review), warnings=index.get('warnings',[]))
    (run / BINDINGS).write_text(json.dumps(dict(schema='plc.hmi-bindings.v1', **stats, records=records,
                                                review=resolver.review, device_anchors=resolver.device_anchors), ensure_ascii=False, indent=1), encoding='utf-8')
    return stats
