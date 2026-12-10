"""Resolve nouns within one PLC project. Suggestions are never executable evidence."""
from collections import defaultdict
import json
from pathlib import Path
import re

from plc_trace.description import drive_directions
from plc_trace.source.variable_terms import TERMS_FILE

_PART = re.compile(r'([^\W\d]\w*)(?:\[(-?\d{1,10})\])?')
_INDEXED_MEMBER = re.compile(r'([^\W\d]\w*)\[([^\W\d]\w*(?:\[-?\d{1,10}\])?)\](?:\.([^\W\d]\w*))?')
_INTEGER = re.compile(r'U?(?:S|D|L)?INT', re.I)
_SPARE = re.compile(r'(?:预留|备用|保留|未使用|空|无|轴|气缸|信号)\s*\d*$', re.I)
_ROLES = {'axis':'轴', 'servo':'伺服', 'cyl':'气缸', 'cylinder':'气缸', 'robot':'机器人',
          'vacuum':'真空', 'vac':'真空', 'motor':'电机', 'conveyor':'输送', 'camera':'相机',
          'clamp':'夹紧机构', 'gripper':'夹爪', 'lift':'升降', 'ccd':'视觉'}
_BITS = {'bool', 'bit', 'byte', 'word', 'int', 'uint', 'dint', 'real', 'lreal', 'dword', 'time'}


def _label(raw):
    text = re.sub(r'^(?:(?:FALSE|TRUE)\s+){2}', '', ' '.join(raw.split()))
    ports = list(drive_directions.PORTS.finditer(text))
    if ports:
        text = text[:ports[0].start()].strip(' _-')
    if (len(text) > 46 or not re.search(r'[\u3400-\u9fff]', text) or _SPARE.fullmatch(text)
            or re.search(r'[<>=\[\]{}:：;；，。\n\r]|(?:等待|转步|未置位|^置位|^复位)|\b(?:NOT|AND|OR|XOR)\b', text, re.I)):
        return ''
    return text.replace('_', ' ')


def _legend_title(raw):
    """Select the numeric field's title. Never translate or simplify the actual comparison."""
    legend = re.fullmatch(r'([^：:]+)[：:]\s*-?\d+\s*[：:=].+', raw)
    if legend:
        return _label(legend[1])
    parts = re.split(r'[,，]', raw)
    entries = [re.fullmatch(r'\s*(-?\d+)\s*=\s*[\w-]+[（(]([^（）()]+)[）)]\s*', v) for v in parts]
    if (len(entries) > 1 and all(entries) and len({e[1] for e in entries}) == len(entries)
            and len({e[2] for e in entries}) == 1 and (name := _label(entries[0][2]))):
        return name + '状态值'


def _term(tag, label, source, *lines):
    return dict(symbol=tag, label=label, source=source, lines=list(dict.fromkeys(x for x in lines if x)))


def _family(site):
    return (site['kind'], site['owner'].casefold(), site['type'].casefold(),
            re.sub(r'\d+', '#', site['name'].casefold()))


def _tokens(name):
    # Split acronyms, camel case and digits, never arbitrary substrings (e.g. taxi).
    return re.sub(r'([a-z])([A-Z])|([A-Z])(?=[A-Z][a-z])', r'\1\3 \2', name).casefold()


class VariableNames:
    def __init__(self, data):
        self.global_sites = defaultdict(list)
        self.local_names = set()
        self.scoped = defaultdict(list)
        self.examples = defaultdict(list)
        self.wiring = data.get('wiring', {})
        self.output_links = data.get('output_links', {})
        self.multiple_writes = set(data.get('multiple_writes', ()))
        self.cache = {}
        self.conflicts = {}
        for site in data['declarations']:
            name, owner = site['name'].casefold(), site['owner'].casefold()
            if site['kind'] == 'global':
                self.global_sites[name].append(site)
            elif site['kind'] == 'local':
                self.local_names.add(name)
            self.scoped[site['kind'], owner, name].append(site)
            if _label(site['text']) and site['type'] and re.search(r'\d', name):
                self.examples[_family(site)].append(site)

    @classmethod
    def load(cls, run):
        path = Path(run) / TERMS_FILE
        if path.is_file():
            return cls(json.loads(path.read_bytes()))

    def _root(self, parts, scope):
        name = parts[0][1]
        local = self.scoped.get(('local', scope, name))
        if local:
            return local, 0
        if len(parts) > 1 and parts[0][2] is None:
            member = parts[1][1]
            qualified = (self.scoped.get(('local', name, member), []) +
                         self.scoped.get(('global', name, member), []))
            if qualified:
                return qualified + self.global_sites.get(name, []), 1
        if not scope and name in self.local_names:
            return [], 0
        return self.global_sites.get(name, []), 0

    def _lookup(self, tag, scope):
        parts = [_PART.fullmatch(p) for p in tag.split('.')]
        if not all(parts):
            return None, None, '动态下标或不支持的地址'
        sites, start = self._root(parts, scope)
        path = []
        for i in range(start, len(parts)):
            if not sites:
                return None, None, ''
            if len(sites) != 1:
                return None, None, '存在多处同名声明'
            site = sites[0]
            path.append(site['line'])
            index = parts[i][2]
            if index is not None:
                bounds = site.get('array_bounds')
                if not bounds or not bounds[0] <= int(index) <= bounds[1]:
                    return None, None, '下标范围未核准'
            elif site.get('array') and i + 1 < len(parts):
                return None, None, '缺少实例下标'
            suffix = tag.split('.', i)[-1][len(parts[i][1]):]
            elements = site.get('elements', {})
            notes = elements.get(suffix) or elements.get(suffix.removeprefix('.'))
            if suffix and notes:
                labels = {_label(note['text']) for note in notes}
                if len(labels) > 1:
                    return None, None, '同一元素的中文说明冲突'
                label = labels.pop()
                if label:
                    source = notes[0].get('source', 'ElementComment')
                    return site, _term(tag, label, source, *path, *(v['line'] for v in notes)), ''
                return site, None, ''
            if i + 1 < len(parts):
                sites = self.scoped.get(('type', site['type'].casefold(), parts[i+1][1]))
        if label := _label(site['text']):
            if index is not None:
                # The array title names a role, never the specific process of an element.
                return site, _term(tag, f'{label}（通道{index}）', '数组总注释', *path), ''
            return site, _term(tag, label, '声明', *path), ''
        return site, None, ''

    def resolve(self, tag, scope=''):
        key = tag.casefold(), scope.split('::')[-1].casefold()
        if key not in self.cache:
            site, item, issue = self._lookup(*key)
            self.cache[key] = site, item
            if issue:
                self.conflicts[key] = issue
        site, item = self.cache[key]
        return site, dict(item, symbol=tag) if item else None

    def operand(self, tag, scope=''):
        """A displayed record field needs its owner. Keep dynamic selectors symbolic."""
        if selector := _INDEXED_MEMBER.fullmatch(tag):
            return self._indexed_member(tag, *selector.groups(), scope)
        site, term = self.resolve(tag, scope)
        if (not term and site and site['kind'] == 'type' and not site.get('array')
                and _INTEGER.fullmatch(site['type']) and (title := _legend_title(site['text']))):
            term = _term(tag, title, '声明', site['line'])
        if not term or term['source'] != '声明' or site['kind'] != 'type':
            return term
        parent, sep, _ = tag.rpartition('.')
        if not sep:
            return term
        owner, identity = self.resolve(parent, scope)
        if not identity or owner['type'].casefold() != site['owner'].casefold():
            return term
        return _term(tag, identity['label'] + '的' + term['label'], '实例及成员声明',
                     *identity['lines'], *term['lines'])

    def _indexed_member(self, tag, table, key, field, scope):
        # Never use the selector's slot or a sampled value as the table index.
        array, title = self.resolve(table, scope)
        index, selector = self.resolve(key, scope)
        if (not title or not selector or not array.get('array_bounds') or not _INTEGER.fullmatch(index['type'])
                or (index.get('array') and '[' not in key) or table.casefold() == key.partition('[')[0].casefold()):
            return
        source = f"{title['label']}按 {key} 索引，未确定运行时下标"
        if not field:
            return _term(tag, selector['label'] + '对应的' + title['label'],
                         source, *title['lines'], *selector['lines'])
        members = self.scoped.get(('type', array['type'].casefold(), field.casefold()), ())
        if len(members) != 1 or members[0].get('array'):
            return
        if any(suffix.endswith('.' + field.casefold()) for suffix in array.get('elements', {})):
            return
        member, = members
        label = _label(member['text'])
        if not label and _INTEGER.fullmatch(member['type']):
            label = _legend_title(member['text'])
        if label:
            return _term(tag, selector['label'] + '对应的' + label, source,
                         *title['lines'], *selector['lines'], member['line'])

    def instance_number(self, tag, scope):
        """Only distinguish numbered siblings actually declared in the same owner and type."""
        site, title = self.resolve(tag, scope)
        if not title or title['source'] != '声明' or not (m := re.fullmatch(r'(.*?\D)(\d+)', site['name'])):
            return
        siblings = [s for s in self.examples.get(_family(site), ())
                    if s['name'] != site['name'] and _label(s['text']) == title['label']
                    and re.fullmatch(re.escape(m[1]) + r'\d+', s['name'], re.I)]
        if siblings:
            return m[2], [site['line'], *(s['line'] for s in siblings)]

    def hint(self, tag, scope=''):
        """Prompt a search, never transfer a sibling's name or infer motion from a signal."""
        site, term = self.resolve(tag, scope)
        if term or (tag.casefold(), scope.split('::')[-1].casefold()) in self.conflicts:
            return
        member = tag.split('.')[-1].split('[')[0]
        words = re.findall(r'[a-z]+', _tokens(member))
        roles = list(dict.fromkeys(_ROLES[t] for t in words if t in _ROLES))
        hint = {'symbol':tag}
        if roles:
            hint['related'] = roles
            hint['basis'] = '标识符分词'
        if site:
            hint['type'] = site['type']
            hint['line'] = site['line']
            hint['owner'] = site['owner']
            if site['type'].casefold() in _BITS:
                hint['role'] = '标量或信号，不能当作机构实例'
            elif not site.get('array'):
                refs = self.examples.get(_family(site), [])
                if refs:
                    hint['similar'] = [dict(member=v['name'], line=v['line']) for v in refs[:2]]
        if roles or 'similar' in hint:
            return hint

    def parameter(self, drive):
        """A named dynamic target stays a parameter, never a literal position."""
        parameter = re.fullmatch(r'定位至参数 (\S+) 指定的位置', drive['operation'])
        if parameter and f'[{parameter[1]}]' in drive['request']:
            term = self.resolve(parameter[1], drive['source'].get('program', ''))[1]
            if term and term['source'] == '声明':
                return term

    def _mapped_role(self, drive, program):
        """Use a shared terminal array title, never a possibly copied per-slot equipment name."""
        proofs = drive.get('proof', ())
        if not proofs or not all(p.get('method') == 'mapped_pair' and len(p.get('terminal_paths', ())) == 2
                                 for p in proofs):
            return
        bases = {v.rpartition('.')[0] for p in proofs for v in p['terminal_paths']}
        if len(bases) != 1:
            return
        root = bases.pop()
        stem, sep, suffix = root.rpartition('[')
        if not sep or not suffix.endswith(']') or not suffix[:-1].isdigit():
            return
        site, item = self.resolve(stem, program)
        bounds = (site or {}).get('array_bounds')
        if not item or not bounds or not bounds[0] <= int(suffix[:-1]) <= bounds[1]:
            return
        lines = [line for p in proofs for line in p.get('mapping_lines', ())]
        return _term(drive['binding']['instance'], f"{item['label']}（通道{suffix[:-1]}）",
                     f"请求与反馈共同映射至{root}，取数组总注释", *item['lines'], *lines)

    def drive(self, drive, issues=None):
        """Resolve the bound inputs/outputs. The FB instance subscript is not a binding."""
        bind = drive['binding']
        inp, out = bind['inputs'], bind['outputs']
        program = bind.get('scope', '').rsplit('::', 1)[0]
        left, right = inp.rpartition('.')[0], out.rpartition('.')[0]
        if (left and left.casefold() == right.casefold() and inp.casefold() != out.casefold()
                and bind.get('family') in ('valve', 'clamp')):
            if bind['family'] == 'clamp':
                result, reason = drive_directions.compound(self, drive, program)
                if result:
                    return result
                term, direction = None, None
            else:
                site, term = self.resolve(left, program)
                if term and term['source'] == '声明':
                    noun = re.sub(r'(?:\s+|_)[XY]\d+(?:/[XY]\d+)*$', '', term['label'], flags=re.I)
                    direction, reason = drive_directions.valve(self, site, noun, drive)
                    if not drive_directions.PORTS.search(site['text']):
                        term = None
                else:
                    term, direction, reason = None, None, '机构声明缺失或有歧义'
            if issues is not None and reason:
                issues.append(f"{drive['request']} 保留端口代号，{reason}")
            return term, direction
        a, b = (self.resolve(tag, program)[1] for tag in (inp, out))
        if (a and b and a['label'] == b['label'] and '数组总注释' not in (a['source'], b['source'])
                and drive['request'].casefold().startswith(inp.casefold() + '.')
                and drive['feedback'].casefold().startswith(out.casefold() + '.')):
            return _term(bind['instance'], a['label'], f'{inp} ↔ {out}', *a['lines'], *b['lines']), None
        return self._mapped_role(drive, program), None
