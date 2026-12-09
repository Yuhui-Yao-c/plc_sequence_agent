"""Find explicit PLC references and prepare channel configurations for a new capture."""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import re
import sys
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5
from xml.etree import ElementTree as ET

from lxml import etree

from plc_trace import __version__
from plc_trace.paths import PROJECT_ROOT, RESOURCE_ROOT

from plc_trace.analysis.boundary_logic import integer, symbol
from plc_trace.analysis.candidate_filter import glob_regex
from plc_trace.capture.capture_use import capture_context, capture_lists
from plc_trace.capture.channel_reference import (
    MEMBER_COLUMNS, read_member_types, read_reference, referenced_channels, verify_config,
)
from plc_trace.capture.coverage import source_obligations
from plc_trace.capture.plcopen_tasks import (
    ProgramWrites, Routine, is_task_declaration, sampling_task, task_declaration, validated_task_name,
)
from plc_trace.capture.station_scope import at_path, declaration
from plc_trace.capture.setup_migration import can_migrate_pending
from plc_trace.runtime.run_layout import DELIVERY, PROCESS, STATUS, task_root
from plc_trace.capture.setup_output import (
    SCOPE_ACTIONS, artifact_name, legacy_pending, matches_request, publish, read_status, recorded_artifact,
    select_run_dir, verify_files, verify_scope_upgrade,
)
from plc_trace.source.smc2_source import iter_networks
from plc_trace.source.source_format import detect_source_format
from plc_trace.trace.trace_to_pairs import INTEGER_TYPES, REAL_TYPES
from plc_trace.runtime.workflow import fingerprint, lock_run_dir, pipeline_fingerprint


_NAME = r'[^\W\d]\w*'
_READ_PATH = re.compile(rf'{_NAME}(?:\s*\.\s*{_NAME})*')
_ASSIGN = re.compile(r'\s*:=')
_ROOT = re.compile(rf'(?<![\w.#]){_NAME}')
_MEMBER_NAME = re.compile(rf'{_NAME}|\d+')
_SUFFIX = re.compile(rf'\s*(?:\.\s*(?:{_NAME}|\d+)|(?P<index>\[))')
_CONTINUATION = re.compile(r'\s*(?:\[|\.(?!\.)|\()')
INSTANCE_STORAGE = {'vars', 'localvars', 'outputvars', 'retainvars'}
_INDEX_EDGE = re.compile(r'[\[\];]')
_SUBSCRIPT = re.compile(r'\[([^\[\]]+)\]')
_ARRAY_TYPE = re.compile(r'ARRAY\s*\[([^\[\]]+)\]\s*OF\s+(.+)', re.I)
_IGNORED = re.compile(
    r'''//[^\r\n]*|\(\*|"(?:\$[\s\S]|""|[^"])*(?:"|\Z)|'(?:\$[\s\S]|''|[^'])*(?:'|\Z)'''
)
_COMMENT_EDGE = re.compile(r'\(\*|\*\)')
_XML_COMMENTS = {'comment', 'comments', 'documentation', 'networkcomment', 'description'}
_EXPRESSION_ATTRIBUTES = {'identifier', 'expression', 'variable', 'var', 'reference'}
_CALL = re.compile(rf'(?P<qualified>\.\s*)?(?<![\w#])(?P<name>{_NAME})\s*\(')
_ST_OPERATOR = re.compile(r'\(|\)|:=|=>')
_OUTPUT_END = re.compile(r'\s*[,)]')
_IEC_SCALARS = INTEGER_TYPES | REAL_TYPES | {
    'BOOL', 'TIME', 'LTIME', 'DATE', 'LDATE', 'TOD', 'LTOD', 'DT', 'LDT', 'DATE_AND_TIME',
    'TIME_OF_DAY', 'LDATE_AND_TIME', 'LTIME_OF_DAY', 'STRING', 'WSTRING', 'CHAR', 'WCHAR',
}


def _executable_text(text, *, keep_positions=False, keep_strings=False):
    """Keep tokens separated when removing PLC comments and string literals."""
    position = 0
    while match := _IGNORED.search(text, position):
        yield text[position:match.start()]
        position = match.end()
        if match[0] == '(*':
            depth = 1
            for edge in _COMMENT_EDGE.finditer(text, position):
                depth += 1 if edge[0] == '(*' else -1
                if depth == 0:
                    position = edge.end()
                    break
            else:
                return
        if keep_strings and match[0][0] in ('"', "'"):
            yield match[0]
        elif keep_positions:
            yield re.sub(r'[^\r\n]', ' ', text[match.start():position])
    yield text[position:]


def _constant(text):
    try:
        return integer(text)
    except ValueError:
        return None


def _reference_end(text, end):
    while suffix := _SUFFIX.match(text, end):
        end = suffix.end()
        if not suffix['index']:
            continue
        depth = 1
        for edge in _INDEX_EDGE.finditer(text, end):
            if edge[0] == ';':
                return edge.end(), False
            depth += 1 if edge[0] == '[' else -1
            if depth == 0:
                end = edge.end()
                break
        else:
            return len(text), False
    return end, not _CONTINUATION.match(text, end)


def _channels(part):
    position = 0
    while match := _ROOT.search(part, position):
        position, complete = _reference_end(part, match.end())
        if not complete:
            continue
        name = symbol(part[match.start():position])
        indexes = _SUBSCRIPT.findall(name)
        # An inner bracket denotes an expression, even when its own index is constant.
        if name.count('[') != len(indexes):
            yield name, name, True, match.start(), position
            continue
        values = [tuple(_constant(value) for value in index.split(',')) for index in indexes]
        if any(None in index for index in values):
            yield name, name, True, match.start(), position
            continue
        groups = iter(values)
        canonical = _SUBSCRIPT.sub(lambda _: '[' + ','.join(map(str, next(groups))) + ']', name)
        yield name, canonical, False, match.start(), position



def _st_targets(code):
    """Find assignment ends and FB output argument starts outside strings and comments."""
    assigned, outputs = set(), set()
    depth = 0
    for marker in _ST_OPERATOR.finditer(code):
        op = marker[0]
        if op == '(':
            depth += 1
        elif op == ')':
            depth -= 1
        elif op == ':=' and depth == 0:
            end = marker.start()
            while end and code[end - 1].isspace():
                end -= 1
            assigned.add(end)
        elif op == '=>' and depth > 0:
            start = marker.end()
            while start < len(code) and code[start].isspace():
                start += 1
            outputs.add(start)
    return assigned, outputs


def _xml_output(node, tag, parent):
    if (tag, parent) in {('expression', 'outvariable'), ('variable', 'coil')}:
        return True
    if (tag, parent) != ('expression', 'connectionpointout'):
        return False
    pin = node.getparent().getparent()
    return (pin is not None and _local_name(pin.tag) == 'variable' and pin.getparent() is not None
            and _local_name(pin.getparent().tag) == 'outputvariables')


def _local_name(tag):
    return tag.rsplit('}', 1)[-1].casefold()


def _smc_values(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            if key.casefold() not in _XML_COMMENTS | {'cmt'}:
                yield from _smc_values(item)
    elif isinstance(value, list):
        for item in value:
            yield from _smc_values(item)


@dataclass(frozen=True)
class _Frame:
    tag: str
    unit: tuple[str, str] | None
    body: bool
    comment: bool
    type_name: str


class _Selectors:
    """Match any independently compiled selector in one source scan."""

    def __init__(self, patterns, case_sensitive):
        values = [patterns] if isinstance(patterns, str) else patterns
        if not isinstance(values, (list, tuple)) or not values:
            raise ValueError('匹配规则不能为空')
        if any(not isinstance(value, str) or not value.strip() for value in values):
            raise ValueError('每个匹配规则须为非空字符串')
        self.patterns = list(dict.fromkeys(value.strip() for value in values))
        self.single_pattern = values[0] if len(self.patterns) == 1 else None
        self.matchers = []
        for pattern in self.patterns:
            matcher = glob_regex(pattern)
            if matcher.fullmatch(''):
                raise ValueError('匹配规则可以匹配空名称，请限定所需的步序变量')
            if case_sensitive:
                matcher = re.compile(matcher.pattern, matcher.flags & ~re.IGNORECASE)
            self.matchers.append(matcher)

    def fullmatch(self, value):
        return any(matcher.fullmatch(value) for matcher in self.matchers)


class _SourceScan:
    def __init__(self, matcher, source_format, case_sensitive):
        self.matcher = matcher
        self.source_format = source_format
        self.case_sensitive = case_sensitive
        self.references = {}
        self.direct_reads = Counter()
        self.dynamic = {}
        self.units = defaultdict(set)
        self.ambiguous_units = set()
        self.directions = defaultdict(set)
        self.declarations = defaultdict(set)
        self.type_bodies = set()
        self.type_spellings = {}
        self.members = defaultdict(set)
        self.overlapping_types = set()
        self.declaration_sites = {}
        self.input_addresses = {}
        self.private_storage = set()
        self.default_instances = set()
        self.fb_fields = {}
        self.wired_operands = defaultdict(set)
        self.aliases = defaultdict(set)
        self.programs = {}
        self.header = ''
        self.parse_issues = []
        self.tasks = []
        self.program_writes = ProgramWrites()

    def _read(self, text, unit, line, routine=None, *, st=False, output=False):
        if not text or not text.strip():
            return
        parts = _executable_text(text)
        if routine is not None and st:
            # A call or assignment can span comments, strings and multiple physical lines.
            code = ' '.join(parts)
            routine.calls.update(m['name'].casefold() for m in _CALL.finditer(code) if not m['qualified'])
            assigned, outputs = _st_targets(code)
            parts = (code,)
        for part in parts:
            if self.matcher is None and self.source_format == 'omron_iec61131_10':
                # Count literal scalar member reads, including in unparsed calls,
                # subscript expressions and other programs. Ignore assignment targets.
                self.direct_reads.update(symbol(m[0]).casefold() for m in _READ_PATH.finditer(part)
                                         if not st or not _ASSIGN.match(part, m.end()))
            for raw, name, dynamic, start, end in _channels(part):
                names = (name, raw)
                if unit and unit[0] == 'program':
                    names += (f'{unit[1]}.{name}', f'{unit[1]}.{raw}')
                if self.matcher is not None and not any(self.matcher.fullmatch(value) for value in names):
                    continue
                key = name if self.case_sensitive else name.casefold()
                if dynamic:
                    self.dynamic.setdefault(key, name)
                    continue
                self.references.setdefault((key, unit), (name, raw, line))
                if routine is None:
                    continue
                is_target = output and raw == symbol(text)
                if st:
                    is_target = end in assigned or (start in outputs and _OUTPUT_END.match(part, end))
                if is_target:
                    routine.writes.setdefault(name.casefold(), line)

    def read(self, source):
        if self.source_format == 'smc2':
            audit = {}
            for record in iter_networks(source, audit):
                for value in _smc_values(record['net']['CLs']):
                    self._read(value, None, record['source_line'])
            self.parse_issues = audit.get('parse_issues', [])
            return
        frames = [_Frame('', None, False, False, '')]
        task_node = None
        declaration_node = None
        fb_definition = None
        routines = []
        located_names = set()
        plcopen = self.source_format == 'plcopen'
        with source.open('rb') as stream:
            for event, node in etree.iterparse(stream, events=('start', 'end'), huge_tree=True,
                                               no_network=True, resolve_entities=False):
                if event == 'start':
                    parent = frames[-1]
                    tag, name = _local_name(node.tag), node.get('name', '')
                    unit = (tag, name) if tag in {'pou', 'program', 'functionblock', 'function'} else parent.unit
                    frames.append(_Frame(tag, unit, parent.body or tag in {'body', 'bodycontent'},
                                         parent.comment or tag in _XML_COMMENTS,
                                         name if tag == 'datatypedecl' else parent.type_name))
                    if (parent.type_name and tag == 'userdefinedtypespec'
                            and node.get('overlap', '').lower() == 'true'):
                        self.overlapping_types.add(parent.type_name.casefold())
                    if self.matcher is None and (tag == 'functionblock' or
                            tag == 'pou' and node.get('pouType', '').casefold() == 'functionblock'):
                        fb_definition = node
                    if (self.matcher is None and unit and tag == 'variable' and parent.tag in ('vars','localvars')
                            and node.getparent().get('accessSpecifier','').lower() == 'private'):
                        self.private_storage.add((unit[1].casefold(), name.casefold()))
                    if self.matcher is None and unit and not parent.body:
                        if (tag == 'variable' and parent.tag in ('vars', 'localvars') and
                                set(node.attrib) == {'name'} and set(node.getparent().attrib) <= {'accessSpecifier'}):
                            self.default_instances.add((unit[1].casefold(), name.casefold()))
                        elif parent.tag == 'variable' and tag not in ('type', 'documentation'):
                            self.default_instances.discard((unit[1].casefold(), node.getparent().get('name', '').casefold()))
                    if (self.matcher is None and self.source_format == 'omron_iec61131_10'
                            and declaration_node is None and not parent.body and name):
                        if tag == 'member' and parent.type_name:
                            declaration_node = (node, ('member', parent.type_name.casefold(), name.casefold()))
                        elif tag == 'variable' and parent.tag.endswith('vars') and parent.tag != 'externalvars':
                            owner = None if parent.tag == 'globalvars' else unit
                            declaration_node = (node, ('variable', owner, name.casefold()))
                    if (plcopen and self.matcher is None and name and tag == 'variable' and not parent.body
                            and parent.tag.endswith('vars') and parent.tag != 'externalvars'):
                        if declaration_node is None:
                            declaration_node = (node, ('variable', None if parent.tag == 'globalvars' else unit, name.casefold()))
                        qualified = name if parent.tag == 'globalvars' or not unit else unit[1] + '.' + name
                        key = qualified.casefold()
                        if key in located_names:
                            self.input_addresses.pop(key, None)
                        elif node.get('address'):
                            self.input_addresses[key] = (qualified, node.get('address'), node.sourceline)
                        located_names.add(key)
                    if (plcopen and fb_definition is not None and not parent.body and tag == 'variable'
                            and parent.tag.endswith('vars') and declaration_node is None):
                        declaration_node = (node, None)
                    if tag == 'fileheader':
                        self.header = ' '.join(node.get(k, '') for k in ('companyName', 'productName')).casefold()
                    if name and tag in {'datatypedecl', 'program', 'function', 'functionblock'}:
                        self.type_bodies.add(name.casefold())
                    if self.matcher is None and tag in {'program', 'function', 'functionblock'} and name:
                        if unit in self.units[name.casefold()]:
                            self.ambiguous_units.add(name.casefold())
                        self.units[name.casefold()].add(unit)
                    if tag == 'program' and name:
                        self.programs[name.casefold()] = unit
                    if plcopen and name and not parent.body and tag in {'pou', 'action', 'method'}:
                        owner = next((r.program for _, r in reversed(routines) if r.program), '')
                        routines.append((node, Routine.definition(tag, name, node.get('pouType', ''), owner)))
                    if tag == 'task' and task_node is None and plcopen and is_task_declaration(node):
                        task_node = node
                    continue
                frame = frames.pop()
                parent = frames[-1]
                if frame.body and not frame.comment:
                    routine = routines[-1][1] if routines else None
                    st = (frame.tag in ('st', 'stcode') or
                          (frame.tag == 'xhtml' and parent.tag in ('st', 'stcode')))
                    self._read(node.text, frame.unit, node.sourceline, routine, st=st,
                               output=routine is not None and _xml_output(node, frame.tag, parent.tag))
                    if routine is not None:
                        if frame.tag == 'block' and not node.get('instanceName') and node.get('typeName'):
                            routine.calls.add(node.get('typeName').casefold())
                        elif frame.tag == 'reference' and parent.tag == 'action' and node.get('name'):
                            routine.calls.add(node.get('name').casefold())
                    for attribute, value in node.attrib.items():
                        if _local_name(attribute) in _EXPRESSION_ATTRIBUTES:
                            self._read(value, frame.unit, node.sourceline)
                        elif self.matcher is None and frame.unit and _local_name(attribute) == 'operand':
                            self.wired_operands[frame.unit[1].casefold()].update(
                                name.casefold() for _, name, _, _, _ in _channels(value))
                if parent.body and not parent.comment:
                    self._read(node.tail, parent.unit, node.sourceline)
                if routines:
                    definition, routine = routines[-1]
                    if (frame.tag == 'variable' and not frame.body and parent.tag.endswith('vars')
                            and parent.tag != 'externalvars' and node.get('name')):
                        routine.variables.add(node.get('name').casefold())
                    if frame.tag == 'pathstructure' and node.get('name') == routine.name:
                        routine.bind_path(node, definition)
                    if node is definition:
                        self.program_writes.add(routine)
                        routines.pop()
                if frame.tag == 'typename' and self.source_format == 'omron_iec61131_10':
                    self._type_name(node, frame)
                if declaration_node is not None:
                    declared, key = declaration_node
                    if node is not declared:
                        continue
                    # Conflicting declarations cannot serve as unit ownership evidence.
                    definition = declaration(node)
                    if key and key[0] == 'variable':
                        address = next((ch.get('address', '') for ch in node
                                                              if _local_name(ch.tag) == 'address'), '')
                        name = node.get('name') if key[1] is None else key[1][1] + '.' + node.get('name')
                        if key in self.declaration_sites:
                            self.input_addresses.pop(name.casefold(), None)
                        elif address:
                            self.input_addresses[name.casefold()] = (name, address, node.sourceline)
                    if key is not None:
                        self.declaration_sites[key] = definition if key not in self.declaration_sites else None
                    if fb_definition is not None and frame.tag == 'variable':
                        field = fb_definition.get('name', '').casefold(), node.get('name', '').casefold()
                        self.fb_fields[field] = ((parent.tag, definition[0]) if field not in self.fb_fields else None)
                    declaration_node = None
                if node is fb_definition:
                    fb_definition = None
                if task_node is not None:
                    if node is not task_node:
                        continue
                    if node.get('name', '').strip():
                        self.tasks.append(task_declaration(node))
                    task_node = None
                node.clear(keep_tail=True)
                while node.getprevious() is not None:
                    del node.getparent()[0]

    def _type_name(self, node, frame):
        spelling = (node.text or '').strip()
        value = spelling.upper()
        parent = node.getparent()
        if not value or parent is None:
            return
        self.type_spellings.setdefault(value, spelling)
        if frame.type_name and _local_name(parent.tag) == 'userdefinedtypespec':
            self.aliases[frame.type_name.casefold()].add(value)
        if _local_name(parent.tag) != 'type' or parent.getparent() is None:
            return
        owner = parent.getparent()
        key = owner.get('name', '').casefold()
        group = owner.getparent()
        if not key or group is None:
            return
        tag, group_tag = _local_name(owner.tag), _local_name(group.tag)
        if tag == 'member' and frame.type_name:
            self.members[frame.type_name.casefold(), key].add(value)
        elif tag == 'variable' and group_tag == 'globalvars':
            self.declarations[None, key].add(value)
        elif tag == 'variable' and frame.unit and group_tag != 'externalvars':
            self.declarations[frame.unit, key].add(value)
            if self.matcher is None:
                self.directions[frame.unit, key].add(group_tag)

    def _peel_type(self, values, part):
        """Consume exactly the array dimensions addressed by one member."""
        if len(values) != 1:
            return None, '声明缺失或冲突'
        value, = values
        seen = set()
        if '[' in _SUBSCRIPT.sub('', part):
            return None, '下标包含运行时表达式'
        indexes = iter(_SUBSCRIPT.findall(part))
        pending = next(indexes, None)
        while True:
            key = value.casefold()
            if key in self.aliases:
                if key in seen or len(self.aliases[key]) != 1:
                    return None, '类型别名循环或冲突'
                seen.add(key)
                value, = self.aliases[key]
                continue
            if pending is None:
                return value, ''
            array = _ARRAY_TYPE.fullmatch(value)
            if not array:
                return None, '下标和变量声明不一致'
            bounds, value = array.groups()
            dimensions, supplied = bounds.split(','), pending.split(',')
            if len(dimensions) != len(supplied):
                return None, '下标维数和声明不一致'
            for dimension, index in zip(dimensions, supplied):
                low, sep, high = dimension.partition('..')
                lower, upper = _constant(low), _constant(high) if sep else None
                position = _constant(index)
                if position is None:
                    return None, '下标包含运行时表达式'
                if lower is not None and upper is not None and not lower <= position <= upper:
                    return None, '下标超出声明范围'
            pending = next(indexes, None)

    def member(self, kind, field):
        key = kind.casefold(), field.casefold()
        values = self.members.get(key, ())
        matches = self.units.get(key[0], ())
        if len(matches) == 1 and key[0] not in self.ambiguous_units:
            owner, = matches
            directions = self.directions.get((owner, key[1]), set())
            if owner[0] == 'functionblock' and len(directions) == 1 and directions <= INSTANCE_STORAGE:
                if values:
                    return (), None
                return self.declarations[owner, key[1]], self.declaration_sites.get(('variable', owner, key[1]))
        return values, self.declaration_sites.get(('member', *key))

    def channel_declarations(self, name):
        parts = name.split('.')
        unit = self.programs.get(parts[0].casefold()) if len(parts) > 1 else None
        local = unit and (unit, parts[1].split('[')[0].casefold()) in self.declarations
        start = 1 if local else 0
        root = parts[start].split('[')[0].casefold()
        owner = unit if local else None
        site = self.declaration_sites.get(('variable', owner, root))
        values = self.declarations.get((owner, root), ())
        result = at_path(site, parts, start)
        for i in range(start + 1, len(parts)):
            kind, _ = self._peel_type(values, parts[i-1])
            if not kind:
                break
            values, site = self.member(kind, parts[i].split('[')[0])
            result.extend(at_path(site, parts, i))
        return result

    def scalar_member(self, address):
        """Identify a scalar leaf by the declared type of its parent, including array elements."""
        parts = address.split('.')
        if len(parts) < 2 or not re.fullmatch(_NAME, parts[-1]):
            return None
        program = self.programs.get(parts[0].casefold())
        local = program and (program, parts[1].split('[')[0].casefold()) in self.declarations
        if local:
            parts = parts[1:]
        if len(parts) < 2:
            return None
        values = self.declarations.get((program if local else None, parts[0].split('[')[0].casefold()), ())
        for i, part in enumerate(parts[:-1]):
            if i:
                values, _ = self.member(owner, part.split('[')[0])
            owner, _ = self._peel_type(values, part)
            if not owner:
                return None
        # A missing member of a declared type or POU is a different problem from an omitted UDT.
        if owner in _IEC_SCALARS or not re.fullmatch(_NAME, owner):
            return None
        return self.type_spellings.get(owner, owner), parts[-1], owner.casefold() not in self.type_bodies

    def declared_operand(self, name, unit=None):
        """Resolve a fixed operand, including array bounds, member types and local scope."""
        parts = name.split('.')
        first = _MEMBER_NAME.match(parts[0])[0].casefold()
        if len(parts) > 1 and (program := self.programs.get(parts[0].casefold())):
            local_name = _MEMBER_NAME.match(parts[1])[0].casefold()
            if (program, local_name) in self.declarations:
                unit, parts, first = program, parts[1:], local_name
        local = self.declarations.get((unit, first)) if unit else None
        if local and unit[0] != 'program':
            return name, None, '功能块或函数局部量需要实际实例路径', False
        channel = f'{unit[1]}.{".".join(parts)}' if local else name
        declared = local or self.declarations.get((None, first))
        if not declared:
            return channel, None, '缺少根变量声明', True
        kind, problem = self._peel_type(declared, parts[0])
        for part in parts[1:]:
            if not kind:
                break
            member = _MEMBER_NAME.match(part)[0].casefold()
            kind, problem = self._peel_type(self.member(kind, member)[0], part)
        return channel, kind, problem, False

    def sysmac_channel(self, name, unit):
        channel, kind, problem, missing = self.declared_operand(name, unit)
        if kind in INTEGER_TYPES or (self.matcher is None and kind in REAL_TYPES):
            return channel, kind, '', False
        return channel, None, problem or f'采集分析不支持声明类型 {kind}', missing


def _sort_key(name):
    return tuple(int(part) if i % 2 else part for i, part in enumerate(re.split(r'(\d+)', name.casefold()))), name


_SYSMAC_SETTINGS = (
    ('TraceType', 'Continuous'), ('TriggerType', ''), ('SamplePeriod', '0:0:10:0:0'),
    ('SampleRate', '1'), ('ExternalFileStorage', 'False'), ('MaxSamplesPerFile', '10000'),
    ('MaxDataSetSize', '100'), ('TargetDirectory', r'C:\OMRON\Data\DataTrace'), ('FilePrefix', ''),
    (), ('SampleTimingType', 'cyclic'), ('TaskName', 'BaseControl'), ('SamplingInterval', '1'),
    ('Triggers', 'False:::'), ('PostTriggerDataRatio', '100'), ('StartOnRun', 'False'),
    ('EnableRealTimeDisplay', 'False'), ('BehaviorWhenMax', 'Stop'), (),
    ('TriggerRecordTime', '0'), ('StartRawTime', '0'),
)
_TRACE_COLORS = (-23296, -16711936, -16776961, -7876885, -65536, -16711681, -256, -8355712, -16776960, -657956)


def _sysmac_config(channels, task):
    stream = io.StringIO(newline='')
    writer = csv.writer(stream, lineterminator='\r\n')
    for row in _SYSMAC_SETTINGS:
        writer.writerow(('TaskName', task) if row[:1] == ('TaskName',) else row)
    writer.writerow(['Index', 'Date', 'ClockTime', 'RawTime', 'TraceSampID',
                     *(f"{c['name']}:{c['type']}" for c in channels)])
    return stream.getvalue().encode('utf-8-sig')


def _csv_bytes(header, rows):
    stream = io.StringIO(newline='')
    writer = csv.writer(stream)
    writer.writerow(header)
    writer.writerows(rows)
    return stream.getvalue().encode('utf-8-sig')


def _member_type_gaps(scan, channels, unresolved, verified):
    groups = defaultdict(list)
    verified = dict(verified)
    for channel in channels:
        if channel.get('type_source') != '独立核验输入':
            continue
        slot = scan.scalar_member(channel['name'])
        if slot and slot[2]:
            key = slot[0].casefold(), slot[1].casefold()
            if verified.setdefault(key, channel['type']) != channel['type']:
                raise ValueError(f'成员类型与已有类型证据冲突：{slot[0]}.{slot[1]}（{channel["name"]}）')
    for channel in channels:
        name = channel['name']
        if name not in unresolved and not verified:
            continue
        slot = scan.scalar_member(name)
        if not slot:
            continue
        owner, field, external = slot
        key = owner.casefold(), field.casefold()
        confirmed = verified.get(key)
        if confirmed and channel.get('type') and channel['type'] != confirmed:
            raise ValueError(f'成员类型与已有类型证据冲突：{owner}.{field}（{name}）')
        if not external or name not in unresolved or unresolved[name].startswith('功能块或函数局部量'):
            continue
        if confirmed:
            if scan.matcher is not None and confirmed not in INTEGER_TYPES:
                unresolved[name] = f'显式步序选择需要整数类型，已核实 {confirmed}'
                continue
            channel.update(type=confirmed, type_source='核实的结构成员声明', type_member=f'{owner}.{field}')
            del unresolved[name]
        else:
            unresolved[name] = f'缺少 {owner}.{field} 的叶声明'
            groups[key].append((owner, field, name))
    return [(items[0][0], items[0][1], '', len(items), items[0][2]) for _, items in sorted(groups.items())]


def _inovance_config(root, channels, task, source_digest):
    record = root.find(".//Single[@Name='Record']")
    record.find("./Single[@Name='TaskName']").text = task['task_name']
    record.find("./Single[@Name='EveryNCycles']").text = str(task['every_n_cycles'])
    record.find("./Single[@Name='BufferEntries']").text = str(task['buffer_entries'])
    record.find("./Single[@Name='guidPOU']").text = str(uuid5(NAMESPACE_URL, 'plc-trace:' + source_digest))
    variables = record.find("./Single[@Name='VariableList']/List")
    diagrams = record.find("./Single[@Name='Diagrams']/List2")
    samples = root.find('./TraceData/TraceRecord')
    variable, diagram, sample = variables[0], diagrams[0], samples.find('TraceVariable')
    variables.remove(variable)
    diagrams.remove(diagram)
    samples.remove(sample)
    for index, channel in enumerate(channels, 1):
        name = channel['name']
        guid = str(uuid5(NAMESPACE_URL, f'plc-trace:{source_digest}:{name}'))
        v, d, s = deepcopy(variable), deepcopy(diagram), deepcopy(sample)
        v.find("./Single[@Name='VariableName']").text = name
        v.find("./Single[@Name='guid']").text = guid
        v.find("./Single[@Name='GraphColor']").text = str(_TRACE_COLORS[(index - 1) % len(_TRACE_COLORS)])
        d.find(".//Single[@Name='ReferencedVarGuid']").text = guid
        d.find("./Single[@Name='Name']").text = f'Diagram {index}'
        s.set('VarName', name)
        variables.append(v)
        diagrams.append(d)
        samples.append(s)
    ET.indent(root)
    return ET.tostring(root, encoding='utf-16', xml_declaration=True, short_empty_elements=False)


def generate(source, out, pattern=None, *, capture_format='auto', task_name=None, scope_results=None,
             every_n_cycles=None, default_type=None, case_sensitive=False, force=False, choose_available=False,
             reference=None, member_types=None):
    source_input = Path(source).absolute()
    source = source_input.resolve()
    automatic = pattern is None
    matcher = None if automatic else _Selectors(pattern, case_sensitive)
    if scope_results is not None and not automatic:
        raise ValueError('用途判断仅用于免填模式')
    if reference and not automatic:
        raise ValueError('独立步序核验输入仅用于自动发现')
    reference = Path(reference).resolve() if reference else None
    reference_sha = fingerprint(reference) if reference else None
    member_types = Path(member_types).resolve() if member_types else None
    member_sha = fingerprint(member_types) if member_types else None
    verified_members = read_member_types(member_types)
    if automatic and default_type:
        raise ValueError('自动发现需要源码声明的类型')
    if capture_format not in ('auto', 'sysmac', 'inovance'):
        raise ValueError('采集格式须为 auto、sysmac 或 inovance')
    if default_type and default_type not in INTEGER_TYPES:
        raise ValueError('默认类型须为采集分析支持的整数类型')
    digest = fingerprint(source)
    request = hashlib.sha256(json.dumps({
        'source': str(source), 'source_sha256': digest, 'pipeline': pipeline_fingerprint(),
        'patterns': matcher.patterns if matcher else [], 'case_sensitive': case_sensitive,
        'capture_format': capture_format, 'task_name': task_name, 'every_n_cycles': every_n_cycles,
        'default_type': default_type, 'reference_sha256': reference_sha,
    }, sort_keys=True).encode()).hexdigest()
    def compatible_pending(status, path):
        return can_migrate_pending(status, path, source=source, digest=digest, automatic=automatic,
                                   capture_format=capture_format, task_name=task_name,
                                   every_n_cycles=every_n_cycles, reference_sha=reference_sha)

    out = Path(out)
    if choose_available:
        out = select_run_dir(out.parent.resolve() / out.name, request, compatible=compatible_pending)
    out = task_root(out)
    if (any(p and p.is_relative_to(out) for p in (source_input, source, reference, Path.cwd()))
            or (force and member_types and member_types.is_relative_to(out))
            or PROJECT_ROOT.is_relative_to(out)):
        raise ValueError('采集配置输出须使用独立目录，与源码和程序分开')
    with lock_run_dir(out):
        pending = None
        migrating = False
        upgrading_scope = None
        previous_scope_sha = None
        scope_bytes = Path(scope_results).read_bytes() if scope_results is not None else None
        member_sources = {key: member_sha for key in verified_members}
        if out.exists() and not out.is_dir():
            raise ValueError('输出路径须为目录')
        if out.exists() and any(out.iterdir()):
            status = read_status(out)
            if status.get('mode') != 'trace_setup':
                raise ValueError('输出目录属于其他任务，请使用空目录')
            hashes = status.get('artifact_sha256', {})
            if (member_types and member_types.is_relative_to(out)
                    and member_types.relative_to(out).as_posix() in hashes):
                raise ValueError('请在单独的成员类型 CSV 副本中填写已核实的声明，保留工作流产物')
            if not force:
                legacy = (not choose_available and scope_bytes is not None
                          and legacy_pending(status, source, out, digest, task_name, every_n_cycles))
                migrating = compatible_pending(status, out)
                if not matches_request(status, out, request) and not legacy and not migrating:
                    raise ValueError('源码、程序版本或采集选项与已有任务不同，请指定空目录或显式 --force 重建')
                if not legacy:
                    verify_files(out, status)
                previous_members = status.get('verified_member_types', [])
                new_keys = set(verified_members)
                for declaration in previous_members:
                    key = declaration['owner'], declaration['member']
                    if verified_members.get(key, declaration['type']) != declaration['type']:
                        raise ValueError(f'补录声明与已核实成员类型冲突：{key[0]}.{key[1]}')
                    verified_members[key] = declaration['type']
                    member_sources[key] = declaration['source_sha256']
                    new_keys.discard(key)
                scope_key = recorded_artifact(status, 'scope_results.json')
                submitted = scope_bytes is not None and hashlib.sha256(scope_bytes).hexdigest() not in (
                    status.get('scope_input_sha256'), hashes.get(scope_key))
                completing_scope = submitted and status['status'] in SCOPE_ACTIONS
                if submitted and not completing_scope:
                    if not status.get('legacy_timing_reviews'):
                        raise ValueError('已有任务已结束，范围判断与已提交结果不同，请核对后显式重建')
                    upgrading_scope = json.loads((out / scope_key).read_bytes())
                if not new_keys and not completing_scope and not upgrading_scope and not migrating:
                    return status
                pending = status
                if not completing_scope and not upgrading_scope and scope_key in hashes:
                    previous_scope_sha = status.get('scope_input_sha256')
                    if scope_bytes is None:
                        scope_bytes = (out / scope_key).read_bytes()
        source_format = detect_source_format(source)
        before = source.stat()
        scan = _SourceScan(matcher, source_format, case_sensitive)
        scan.read(source)
        after = source.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ValueError('扫描期间源码发生变化，请重新执行')
        if capture_format == 'auto':
            if source_format in {'omron_iec61131_10', 'smc2'}:
                capture_format = 'sysmac'
            elif any(vendor in scan.header for vendor in ('inovance', 'inoproshop', 'codesys')):
                capture_format = 'inovance'
            else:
                raise ValueError('源码头部未识别采集平台，请指定 --format inovance 或 --format sysmac')
        if default_type and capture_format != 'sysmac':
            raise ValueError('--default-type 仅用于 Sysmac 采集配置')
        if member_types and (capture_format != 'sysmac' or source_format != 'omron_iec61131_10'):
            raise ValueError('--member-types 需要含结构声明的 Sysmac XML')
        if not automatic and not scan.references:
            raise ValueError(f'未找到可采集的显式变量。符号或表达式下标 {len(scan.dynamic)} 个，请核对匹配规则')
        channels, unresolved = {}, {}
        inventory, discovery_status = None, None
        if automatic:
            from plc_trace.capture.step_discovery import Discovery, array_coverage, replay_selectors, scope_index, scope_selection
            from plc_trace.capture.scope_recheck import scope_recheck
            if source_format == 'plcopen':
                from plc_trace.capture.plcopen_discovery import discover
            else:
                from plc_trace.capture.sysmac_discovery import discover
            if scan.references:
                discovered = discover(source, scan)
            else:
                discovered = Discovery()
                discovered.issues['reason'] = 'no_static_executable_references'
            discovered.add_unproven_siblings(scan)
            inventory = discovered.inventory(digest, source_format)
            from plc_trace.capture.activation import ExecutionEvidence
            decisions = json.loads(scope_bytes) if scope_bytes is not None else None
            execution = ExecutionEvidence(source, inventory, scan, decisions, discovered.candidates)
            activation = {r['identity']: r['activation'] for r in inventory['candidates'] if 'activation' in r}
            evidence_sha = hashlib.sha256(json.dumps(activation, sort_keys=True).encode()).hexdigest()
            inventory['activation_sha256'] = evidence_sha
            if isinstance(decisions, dict) and decisions.get('activation_sha256', evidence_sha) != evidence_sha:
                raise ValueError('启动依据与本次工程重算结果不同，请按本轮证据复核')
            if pending and (pending.get('inventory_sha256') != inventory['inventory_sha256']
                            or pending.get('capture_format') != capture_format
                            or (migrating and pending.get('activation_sha256') != evidence_sha)):
                raise ValueError('重算的候选证据或采集格式与待复核目录不同，请重新准备')
            if scope_results is not None and decisions is None:
                raise ValueError('用途判断 JSON 为空')
            required, types, reference_gaps = read_reference(reference, inventory['candidates']) if reference else ({}, {}, [])
            sequences, roles = scope_selection(inventory, decisions, required, execution=execution)
            rechecks = scope_recheck(inventory, roles, required_keys=required.keys()) if decisions is not None else []
            inventory['decisions'] = roles
            families = decisions.get('station_families', []) if decisions is not None else []
            if upgrading_scope:
                verify_scope_upgrade(upgrading_scope, roles, families)
            inventory['station_families'] = families
            inventory['reference_sites'] = discovered.reference_sites
            slots, arrays = array_coverage(inventory, sequences, roles, discovered.reference_sites)
            chosen, optional = capture_lists(inventory, roles, slots)
            inventory['step_arrays'] = arrays
            inventory['selector_replay'] = replay_selectors([r['name'] for r in chosen.values()],
                                                           discovered.visible | set(discovered.candidates),
                                                           (n for n, _, _ in scan.references.values()))
            eligible = sum(r['eligibility'] == 'scope_required' for r in inventory['candidates'])
            single_writes = sum(r['eligibility'] == 'single_write' for r in inventory['candidates'])
            distributed = sum(r['eligibility'] == 'distributed_write' for r in inventory['candidates'])
            if decisions is None and (eligible or single_writes or distributed):
                discovery_status = 'scope_review_pending'
            elif rechecks:
                discovery_status = 'scope_recheck_pending'
            export_rows = chosen
            if discovery_status == 'scope_review_pending':
                if execution.workstations.channels:
                    provisional = execution.workstations.preview(inventory['candidates']) | required.keys()
                else:
                    provisional = (source_obligations(inventory).keys() - execution.workstations.operating_starts.keys()) | required.keys()
                    provisional.update(r['identity'] for r in inventory['candidates']
                                       if r['eligibility'] == 'distributed_write')
                export_rows = {r['identity']: r for r in inventory['candidates'] if r['identity'] in provisional
                               and r['eligibility'] in {'scope_required', 'single_write', 'distributed_write'}}
            elif rechecks:
                reasons = {r['name'].casefold(): r.get('kind') for r in rechecks}
                export_rows = {}
                for row in inventory['candidates']:
                    key = row['identity']
                    if key in chosen or (key in reasons and not (
                            reasons[key] == 'same_bound_operation' and execution.workstations.commands.private_protocol(row))):
                        export_rows[key] = row
            for key, record in export_rows.items():
                name = record['name']
                site = record['transitions'][0] if record['transitions'] else record['dispatch_writes'][0]['write']
                channels[key] = {'name': name, 'source_line': site['source_line']}
                if capture_format == 'sysmac':
                    channels[key].update(type=record['type'], type_source='声明' if record['type'] else '')
                if record['type_issue']:
                    unresolved[name] = record['type_issue']
            recovered = referenced_channels(scan, discovered, required.keys() - channels.keys(), inventory)
            channels.update(recovered)
            for key, channel in channels.items():
                name = channel['name']
                if channel.get('type_issue'):
                    unresolved[name] = channel.pop('type_issue')
                if key in types and capture_format == 'sysmac':
                    if channel.get('type') and channel['type'] != types[key]:
                        raise ValueError(f'核验类型与 XML 声明冲突：{name}')
                    if not channel.get('type') and unresolved.get(name, '').startswith('缺少'):
                        channel.update(type=types[key], type_source='独立核验输入')
                        unresolved.pop(name, None)
            optional = [row for row in optional if row[0].casefold() not in recovered]
            if not channels and not discovery_status:
                discovery_status = 'needs_review'
        else:
            for (_, unit), (source_name, raw, line) in scan.references.items():
                if capture_format == 'sysmac':
                    name, kind, reason, can_default = scan.sysmac_channel(source_name, unit)
                    if not any(matcher.fullmatch(value) for value in (name, source_name, raw)):
                        continue
                    origin = '声明'
                    if not kind and can_default and default_type:
                        kind, origin = default_type, '用户指定'
                    item = {'name': name, 'type': kind, 'type_source': origin if kind else '', 'source_line': line}
                    if not kind:
                        unresolved[name] = reason
                else:
                    name = source_name
                    if not (matcher.fullmatch(name) or matcher.fullmatch(raw)):
                        continue
                    item = {'name': name, 'source_line': line}
                channels.setdefault(name.casefold(), item)
            if not channels:
                raise ValueError('没有可按指定名称导出的采集变量，请核对变量作用域')
        ordered = sorted(channels.values(), key=lambda channel: _sort_key(channel['name']))
        member_gaps = (_member_type_gaps(scan, ordered, unresolved, verified_members)
                       if capture_format == 'sysmac' and source_format == 'omron_iec61131_10' else [])
        if capture_format == 'sysmac':
            if every_n_cycles is not None:
                raise ValueError('--every-n-cycles 适用于汇川 .trace')
            task = {'task_name': validated_task_name(task_name) if task_name is not None else 'BaseControl',
                    'task_name_source': '用户指定' if task_name is not None else '模板默认'}
        else:
            template = ET.parse(RESOURCE_ROOT / 'templates' / 'inovance_trace.xml').getroot()
            task = sampling_task(scan.tasks, scan.program_writes, channels, template.find('./TraceConfiguration'),
                                 task_name=task_name, every_n_cycles=every_n_cycles)
        preview = discovery_status in SCOPE_ACTIONS
        targets = 'static_variables.txt'
        files = {targets: ''.join(c['name'] + '\n' for c in ordered).encode('utf-8')}
        if unresolved:
            files['unresolved_types.csv'] = _csv_bytes(('变量', '类型问题'), sorted(unresolved.items()))
        member_template = None
        if member_gaps and not preview:
            member_template = out / artifact_name('missing_member_types.csv')
            files['missing_member_types.csv'] = _csv_bytes(MEMBER_COLUMNS, member_gaps)
        config, exported = None, set()
        configurable = [c for c in ordered if c['name'] not in unresolved]
        if configurable and task['task_name'] and not scan.parse_issues:
            extension = 'csv' if capture_format == 'sysmac' else 'trace'
            suffix = '_preview' if preview else ''
            if len(configurable) < len(ordered):
                suffix += '_partial'
            config = f'{source.stem}_trace_config{suffix}.{extension}'
            files[config] = (_sysmac_config(configurable, task['task_name']) if capture_format == 'sysmac'
                             else _inovance_config(template, configurable, task, digest))
            exported = verify_config(files[config], capture_format, configurable)
        delivery = {
            'trace_targets': str(out / artifact_name(targets, preview=preview)), 'trace_target_count': len(ordered),
            'trace_targets_stage': 'preview' if preview else 'final',
            'member_type_template': str(member_template) if member_template else None,
            'member_types_sha256': member_sha or (pending or {}).get('member_types_sha256'),
            'verified_member_types': [{'owner': owner, 'member': member, 'type': kind,
                                       'source_sha256': member_sources[owner, member]}
                                      for (owner, member), kind in sorted(verified_members.items())],
        }
        if preview:
            delivery.update(preview_configuration=str(out / artifact_name(config, preview=True)) if config else None,
                            preview_configured_variables=len(exported), preview_unresolved_types=unresolved)
        final_channels = {} if preview else channels
        final_exported = set() if preview else exported
        report = {
            'version': __version__, 'mode': 'trace_setup',
            'status': discovery_status or ('done' if config and len(exported) == len(ordered) else 'needs_review'),
            'next_action': SCOPE_ACTIONS.get(discovery_status, 'deliver_results'),
            'out': str(out), 'process_dir': str(out / PROCESS), 'delivery_dir': str(out / DELIVERY),
            'configuration': str(out / artifact_name(config)) if config and not preview else None,
            'configured_variables': len(final_exported), **delivery,
            'source': str(source), 'source_sha256': digest, 'source_format': source_format,
            'pattern': matcher.single_pattern if matcher else None,
            'patterns': matcher.patterns if matcher else [], 'capture_format': capture_format, **task,
            'static_variables': len(ordered), 'channels': [] if preview else ordered,
            'configuration_complete': not preview and bool(config) and exported == set(channels),
            'dynamic_variables': sorted(scan.dynamic.values(), key=_sort_key),
            'unresolved_types': {} if preview else unresolved, 'parse_issues': scan.parse_issues,
            'sample_count': 0,
        }
        if automatic:
            admissions = Counter(d['admission'] for d in roles)
            source_confirmed = {d['name'].casefold() for d in roles if d['admission'] == 'captured'}
            reference_selected = final_channels.keys() & required.keys()
            report.update(selection_mode='automatic', discovery=artifact_name('step_variable_discovery.json'),
                          sequence_variables=len(sequences), referenced_step_slots=len(slots), optional_variables=len(optional),
                          confirmed_production_variables=admissions['captured'],
                          legacy_timing_reviews=sum(bool(d.get('legacy_boundaries')) for d in roles),
                          reviewed_candidates=len(roles), scope_admission_counts=dict(sorted(admissions.items())),
                          reference_selected_variables=len(reference_selected),
                          reference_only_variables=len(reference_selected - source_confirmed),
                          scope_candidates=eligible, single_write_candidates=single_writes, distributed_write_candidates=distributed,
                          inventory_sha256=inventory['inventory_sha256'],
                          activation_sha256=evidence_sha,
                          scope_policy=inventory['scope_policy'], station_family_count=len(families),
                          scope_excluded=admissions['excluded'], scope_uncertain=admissions['review'])
            retained = [d['name'] for d in roles if d['admission'] == 'retained']
            report['retained_variables'] = retained
            resolved = {d['name'].casefold() for d in roles if d['admission'] not in ('review', 'retained')}
            resolved_singles = sum(r['eligibility'] == 'single_write' and r['identity'] in resolved
                                   for r in inventory['candidates'])
            report['unproven_candidates'] = len(inventory['candidates']) - eligible - resolved_singles
            if rechecks:
                review_file = 'scope_recheck.json'
                report.update(scope_recheck=str(out / artifact_name(review_file)), scope_recheck_count=len(rechecks),
                              proposed_target_count=len(chosen) + len(recovered),
                              review_reason='未入选的地址仍有具体工步证据，请逐项复核并在本目录重交完整的用途判断')
                files[review_file] = json.dumps({'inventory_sha256': inventory['inventory_sha256'],
                    'activation_sha256': evidence_sha, 'items': rechecks}, ensure_ascii=False, indent=1).encode('utf-8')
            elif decisions is not None and not final_channels:
                report['review_reason'] = '本轮未确认可独立计时的生产动作，请查备选清单和源码证据'
            files['step_array_coverage.csv'] = _csv_bytes(
                ('具体数组', '声明下界', '声明上界', '声明行', '执行步实例', '有引用无独立跳步的槽位'),
                ((g['array'], *g['bounds'], g['declaration_line'], g['example'], ' | '.join(g['referenced_slots'])) for g in arrays))
            limits = inventory['parse_limits']
            source_limits = {k: v for k,v in limits.items() if k != 'adapter_counts' and v}
            report['coverage'] = {
                'reference_sha256': reference_sha, 'reference_variables': len(required),
                'reference_missing_from_list': sorted(required[k] for k in required.keys() - channels.keys()),
                'reference_missing_from_config': sorted(required[k] for k in required.keys() - final_exported),
                'reference_recovered': [] if preview else list(recovered.values()),
                'unresolved_reference_rows': reference_gaps,
                'missing_from_config': sorted(c['name'] for k,c in final_channels.items() if k not in final_exported),
                'source_limits': source_limits,
            }
            gap = report['coverage']
            complete = (report['configuration_complete'] and not gap['reference_missing_from_config']
                        and not reference_gaps and not source_limits and not retained and not recovered and not report['scope_uncertain']
                        and not report['unproven_candidates'])
            report['coverage_complete'] = bool(complete)
            if report['configuration'] and not complete:
                report['status'] = ('needs_review' if not report['configuration_complete'] or
                                    gap['reference_missing_from_config'] or reference_gaps else 'done_with_review')
            files['capture_context.csv'] = _csv_bytes(
                ('步序变量', '生产动作或等待', '所属例程', '外层执行条件', '写前步值', '写后步值', '写入条件',
                 '写入条件解析完整', 'XML证据段行', '段内ST行', '写点引用', '动作佐证', '佐证内容'),
                [*capture_context(chosen, roles), *((c['name'], '独立核验，写步待核', '', '', '', '', '', '',
                    c['source_line'], '', '', 'reference', c.get('evidence', '独立清单确认且源码有该具体地址的引用'))
                    for c in report['coverage']['reference_recovered'])])
            files['optional_variables.csv'] = _csv_bytes(
                ('步序变量', '用途', '声明类型', '所属例程', 'XML证据段行', '原因', '同数组执行步'),
                sorted(optional, key=lambda row: _sort_key(row[0])))
            files['scope_candidates.jsonl'] = ''.join(json.dumps(r, ensure_ascii=False) + '\n'
                                                       for r in scope_index(inventory)).encode('utf-8')
            if decisions is not None:
                files['scope_results.json'] = json.dumps({'inventory_sha256': inventory['inventory_sha256'],
                    'activation_sha256': evidence_sha, 'station_families': families, 'decisions': roles},
                    ensure_ascii=False, indent=1).encode('utf-8')
            files['step_variable_discovery.json'] = json.dumps(inventory, ensure_ascii=False, indent=1).encode('utf-8')
        if fingerprint(source) != digest:
            raise ValueError('发现期间源码发生变化，请重新执行')
        if reference and fingerprint(reference) != reference_sha:
            raise ValueError('核验输入在执行期间发生变化，请重新运行')
        if member_types and fingerprint(member_types) != member_sha:
            raise ValueError('成员类型表在执行期间发生变化，请重新运行')
        report['request_sha256'] = request
        files = {artifact_name(name, preview=preview): data for name, data in files.items()}
        report['artifact_sha256'] = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
        if scope_bytes is not None:
            report['scope_input_sha256'] = previous_scope_sha or hashlib.sha256(scope_bytes).hexdigest()
        files[artifact_name(STATUS)] = json.dumps(report, ensure_ascii=False, indent=2).encode('utf-8')
        publish(out, files, force=force, completing=pending is not None)
        return report


def add_task_arguments(parser):
    parser.add_argument('--task-name', help='指定采样任务，汇川按导出的源码任务表核对')
    parser.add_argument('--every-n-cycles', type=int, help='汇川每 N 个任务周期采样一次，默认 1')
    parser.add_argument('--reference', help='可选的已核实步序清单、带类型的地址表或人工起止条件表')
    parser.add_argument('--member-types', help='从完整工程核实的结构成员类型 CSV，可填写 missing_member_types.csv 的副本')


def add_arguments(parser):
    parser.add_argument('--source', required=True, help='PLCopen、Sysmac IEC61131-10 或 SMC2 XML')
    selector = parser.add_mutually_exclusive_group()
    selector.add_argument('--pattern', action='append',
                          help='完整变量名、通配符或 re: 正则；可重复指定，取并集并去重')
    selector.add_argument('--regex', help='对完整变量名匹配的 Python 正则')
    parser.add_argument('--scope-results', help='自动发现后由 Agent 按本轮源码证据生成的用途判断 JSON')
    destination = parser.add_mutually_exclusive_group(required=True)
    destination.add_argument('--out', help='实际运行目录，合并时使用首轮返回的 out')
    destination.add_argument('-output', dest='output_root', help='输出根目录，在其中选择本任务的工序子目录')
    parser.add_argument('--format', choices=('auto', 'inovance', 'sysmac'), default='auto')
    add_task_arguments(parser)
    parser.add_argument('--default-type', type=str.upper, choices=sorted(INTEGER_TYPES),
                        help='Sysmac 缺少根变量声明时使用的已核实整数类型')
    parser.add_argument('--case-sensitive', action='store_true', help='按原大小写匹配变量')
    parser.add_argument('--force', action='store_true', help='归档旧采集配置后重建')


def run(args):
    pattern = args.pattern if args.regex is None else 're:' + args.regex
    out = args.out
    if args.output_root is not None:
        from plc_trace.output.utils import infer_proc_name
        out = Path(args.output_root) / (infer_proc_name(args.source) + '_trace_setup')
    try:
        report = generate(args.source, out, pattern, capture_format=args.format,
                          task_name=args.task_name,
                          every_n_cycles=args.every_n_cycles, default_type=args.default_type,
                          case_sensitive=args.case_sensitive, force=args.force, scope_results=args.scope_results,
                          choose_available=args.output_root is not None, reference=args.reference,
                          member_types=args.member_types)
    except (OSError, ValueError, re.error, etree.XMLSyntaxError) as exc:
        raise SystemExit(f'采集配置生成失败：{exc}') from exc
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    run(parser.parse_args())
