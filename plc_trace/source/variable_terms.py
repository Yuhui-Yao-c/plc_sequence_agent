"""Scoped PLC declarations for wording only. Never used to prove an operation or a duty."""
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

from plc_trace.analysis.boundary_logic import symbol

TERMS_FILE = 'trace_variable_terms.json'
_LIMIT = 65536


def declaration(node):
    """Only the declared object's own prose and expressly indexed element notes."""
    doc = next((child for child in node if isinstance(child.tag, str)
                and child.tag.rsplit('}', 1)[-1].lower() == 'documentation'), None)
    raw = ''.join(doc.itertext()).strip() if doc is not None else ''
    # Some PLCopen exports append a watch table to the author's instance label.
    group = re.search(r'<GrpComment_zh-cn>(.*?)</GrpComment_zh-cn>', raw, re.S)
    raw = re.split(r'<Sub\s*/?>', group[1] if group else raw, maxsplit=1)[0]
    note = ' '.join((re.sub(r'<[^>]+>', '', raw) if group else raw).split())
    elements = {}
    for item in node.iter('{*}ElementComment'):
        owner = next((p for p in item.iterancestors() if p is node or
                      p.tag.rsplit('}', 1)[-1].lower() in {'variable', 'member'}), None)
        if owner is not node:
            continue
        address = symbol(item.get('element', '')).casefold()
        texts = [' '.join(t.itertext()).strip() for t in item.findall('{*}Text')]
        if address and any(texts):
            elements.setdefault(address, []).append(
                {'line': item.sourceline, 'text': ' / '.join(t for t in texts if t)})
    site = {'name': node.get('name'), 'line': node.sourceline, 'text': note}
    dims = node.findall('{*}type/{*}array/{*}dimension')
    if len(dims) == 1:
        bounds = dims[0].get('lower', ''), dims[0].get('upper', '')
    else:
        typename = node.findtext('{*}Type/{*}TypeName', '')
        match = re.match(r'^\s*ARRAY\s*\[\s*(-?\d+)\s*\.\.\s*(-?\d+)\s*\]\s*OF\b', typename, re.I)
        bounds = match.groups() if match else ()
    if bounds and all(re.fullmatch(r'-?\d+', b) for b in bounds) and int(bounds[0]) <= int(bounds[1]):
        site['array_bounds'] = [int(b) for b in bounds]
    return site, elements


def _elements(value, size):
    """PLCopen ElemComment. Each top-level (...) describes exactly one slot or run."""
    pos = 0
    items = []
    while pos < len(value):
        match = _RUN.match(value, pos)
        if not match:
            return
        count = int(match[1] or 1)
        if count < 1 or count + len(items) > size:
            return
        pos = begin = match.end()
        depth = 1
        while depth and pos < len(value):
            depth += (value[pos] == '(') - (value[pos] == ')')
            pos += 1
        if depth:
            return
        label = value[begin:pos-1].partition('[')[0].strip()
        items.extend([label.replace('$28', '(').replace('$29', ')')] * count)
        if pos == len(value):
            break
        if value[pos] != ',' or pos + 1 == len(value):
            return
        pos += 1
    if len(items) == size:
        return items


_RUN = re.compile(r'\s*(\d{0,6})\(')
_GROUP = re.compile(
    r'<GrpComment_zh-cn>(?:(?!</GrpComment_zh-cn>).)*?<Sub\s*/>\s*'
    r'\{\s*k:\["\[\[(-?\d{1,10}),(-?\d{1,10})\]\]"\],\s*t:"0",\s*s:(\[.*?\])\s*\}\s*</GrpComment_zh-cn>', re.S)


def _group_elements(raw, low, high):
    """Sparse group comments encode runs of unlabelled slots as integers."""
    m = _GROUP.search(raw)
    if not m or (int(m[1]), int(m[2])) != (low, high):
        return
    try:
        values = json.loads(m[3].replace(r'\r\n', ' '))
    except (ValueError, RecursionError):
        return
    items = []
    for v in values:
        if type(v) is int and 0 < v <= high - low + 1 - len(items):
            items.extend([''] * v)
        elif isinstance(v, str) and len(items) <= high - low:
            items.append(v)
        else:
            return
    # No inferred offsets. A missing tail carries no names.
    return items


def _tag(node):
    return node.tag.rsplit('}', 1)[-1].lower() if isinstance(node.tag, str) else ''


def _location(node):
    parent = node.getparent()
    if parent is None:
        return
    block = _tag(parent)
    if block == 'globalvars':
        # Some vendors repeat the entire declaration table in MixedAttrsVarList.
        if not any(_tag(p) == 'globalvars' for p in parent.iterancestors()):
            return 'global', parent.get('name', '')
    elif block == 'userdefinedtypespec' and _tag(node) == 'member':
        owner = parent.getparent()
        if owner is not None and _tag(owner) == 'datatypedecl':
            return 'type', owner.get('name', '')
    elif block == 'struct':
        data = next((p for p in parent.iterancestors() if _tag(p) in ('datatype', 'struct', 'variable')), None)
        if data is not None and _tag(data) == 'datatype':
            return 'type', data.get('name', '')
    elif block in ('localvars', 'inputvars', 'outputvars', 'inoutvars', 'tempvars', 'var', 'internalvars'):
        for p in parent.iterancestors():
            if _tag(p) in ('pou', 'program', 'functionblock', 'function'):
                return 'local', p.get('name', '')


def _datatype(node):
    raw = node.findtext('{*}Type/{*}TypeName', '').strip()
    if raw:
        return re.sub(r'^ARRAY\s*\[.*?\]\s*OF\s+', '', raw, flags=re.I)
    base = node.find('{*}type/{*}array/{*}baseType')
    if base is None:
        base = node.find('{*}type')
    if base is not None:
        for elem in base:
            if isinstance(elem.tag, str):
                return elem.get('name') or _tag(elem).upper()
    return ''


def _array_notes(node, raw, site, elements, issues):
    if 'array_bounds' not in site:
        return
    low, high = site['array_bounds']
    size = high - low + 1
    if not 0 < size <= _LIMIT:
        return
    tables = [(a.sourceline, 'ElemComment', _elements(a.get('Value', ''), size))
              for a in node.iter('{*}Attribute') if a.get('Name') == 'ElemComment']
    if '<Sub' in raw:
        tables.append((site['line'], 'GrpComment', _group_elements(raw, low, high)))
    for line, source, items in tables:
        if items is None:
            issues.append(dict(symbol=site['name'], line=line, source=source, reason='数组边界或子注释格式不一致'))
            continue
        for i, text in enumerate(items, low):
            text = text.strip().removesuffix(f'({i})').strip()
            if text:
                elements.setdefault(f'[{i}]', []).append(dict(line=line, text=text, source=source))


# Collect direct I/O assignments with their actual operands. No direction is
# inferred here. A second assignment, even one without a label, is a conflict.
_ASSIGN = re.compile(r'^\s*(\w+(?:\.\w+)*)\s*:=\s*(\w+(?:\.\w+)*)\s*;\s*(?://(.*))?$', re.I)
_IO = re.compile(r'[XY]\d+', re.I)
_WRITE = re.compile(r'(?<![\w.])(\w+(?:\.\w+)*)\s*:=')


class TermIndex:
    def __init__(self):
        self.sites = []
        self.issues = []
        self.io = defaultdict(list)
        self.links = defaultdict(list)
        self.writes = Counter()

    def add_variable(self, node, raw):
        location = _location(node)
        if not location:
            return
        kind, owner = location
        site, elements = declaration(node)
        site.update(kind=kind, owner=owner, type=_datatype(node))
        if node.find('{*}type/{*}array') is not None or re.match(
                r'\s*ARRAY\b', node.findtext('{*}Type/{*}TypeName', ''), re.I):
            site['array'] = True
        _array_notes(node, raw, site, elements, self.issues)
        if elements:
            site['elements'] = elements
        self.sites.append(site)

    def add_st(self, node):
        for part in ([node] if _tag(node) == 'stcode' else node.findall('{*}xhtml')):
            if len(part) or not part.text or ':=' not in part.text:
                continue
            # Ignore block comments, including multiline examples of disabled wiring.
            code = re.sub(r'\(\*.*?\*\)', lambda m: '\n' * m[0].count('\n'), part.text, flags=re.S)
            if '(*' in code or '*)' in code:
                continue
            # For large libxml documents a text node can report the end line.
            # Store the enclosing element and the offset in the ST fragment separately.
            owner = next((p.get('name', '') for p in part.iterancestors()
                          if _tag(p) in ('pou', 'program', 'functionblock', 'function')), '')
            for offset, text in enumerate(code.split('\n'), 1):
                if ':=' not in text:
                    continue
                # Inline and conditional writes can also invalidate a one-to-one link.
                self.writes.update(m[1].casefold() for m in _WRITE.finditer(text.partition('//')[0]))
                if not (m := _ASSIGN.fullmatch(text)):
                    continue
                write, read, label = m.groups()
                location = dict(line=part.getparent().sourceline, st_line=offset,
                                owner=owner, text=(label or '').strip())
                if _IO.fullmatch(write) and write[0].upper() == 'Y' and '.' in read:
                    pin, address = read, write
                elif _IO.fullmatch(read) and read[0].upper() == 'X' and '.' in write:
                    pin, address = write, read
                elif '.' not in write and '.' in read:
                    # Keep the actual output alias. Its declaration can corroborate
                    # a device's output role even when it has no numeric Y address.
                    self.links[read.casefold()].append(dict(location, address=write))
                    continue
                else:
                    continue
                self.io[pin.casefold()].append(dict(location, address=address.upper()))

    def save(self, path):
        targets = {k for k in self.io}
        targets.update(v['address'].casefold() for d in (self.io, self.links) for rows in d.values() for v in rows)
        data = dict(schema='plc-variable-terms/v1', declarations=self.sites, wiring=self.io,
                    output_links=self.links, multiple_writes=sorted(k for k in targets if self.writes[k] > 1),
                    issues=self.issues)
        Path(path).write_text(json.dumps(data, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
