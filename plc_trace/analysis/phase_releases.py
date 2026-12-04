"""Bind release conditions to program timers and explicit field-input readbacks."""
from collections import defaultdict
import re

from plc_trace.analysis.boundary_logic import TRUE, combine, compatible, negate
from plc_trace.analysis.feedback_successor import implies_at
from plc_trace.analysis.wait_conditions import bool_test, leaves, required
from plc_trace.capture.extract_step_variables import _executable_text
from plc_trace.capture.step_discovery import fixed_path
from plc_trace.source.source_expressions import call_arguments, source_condition
from plc_trace.trace.trace_call_evidence import named_arguments

_PATH = r'[^\W\d]\w*(?:(?:\s*\[\s*[^\]\n;]+\s*\])|(?:\s*\.\s*[^\W\d]\w*))*'
_ASSIGN = re.compile(r'(?<![\w.])(' + _PATH + r')\s*:=', re.I)
_NOTE = re.compile(r'[ \t]*//([^\r\n]{1,100})(?:\r?\n|$)')
_EARLY_EXIT = re.compile(r'\b(?:RETURN|EXIT|JMP|GOTO|CONTINUE)\b', re.I)
_FLOW = re.compile(r'\b(?:IF|CASE|FOR|WHILE|REPEAT|RETURN|JMP|GOTO)\b', re.I)
_SCALAR = r'(?:BOOL|BYTE|WORD|DWORD|LWORD|U?SINT|U?INT|U?DINT|U?LINT)'
_COPY = re.compile(r'(?:(?:'+_SCALAR+r'_TO_'+_SCALAR+r')\s*\(\s*('+_PATH+r')\s*\)|('+_PATH+r'))', re.I)
_INPUT = re.compile(r'^%I(?:[XBWDL])?\d+(?:\.\d+)*$|^ECAT://[^/]+/(?![^/]*(?:receive\s+PDO|digital\s+output))'
                    r'(?:[^/]*\btransmit\s+PDO\b|IO Inputs(?:_|\b)|[^/]*[ _]digital\s+inputs?\s+CH\d+)', re.I)
_TIME = re.compile(r'(?:T|TIME)#((?:\d+(?:\.\d+)?(?:MS|US|NS|D|H|M|S))+)', re.I)


def positive_preset(text):
    return bool(_TIME.fullmatch(text) and any(c in '123456789' for c in text.split('#')[-1]))


def zero_preset(text):
    return bool(_TIME.fullmatch(text)) and not positive_preset(text)


def indexed_copies(code):
    """Expand a bounded, straight FOR of addressed copies. Reject the entire loop on ambiguity."""
    loop = re.fullmatch(r'\s*FOR\s+([^\W\d]\w*)\s*:=\s*(\d+)\s+TO\s+(\d+)\s+DO\b(.*?)\bEND_FOR\s*;?\s*', code, re.I | re.S)
    if not loop:
        return []
    iterator, lo, hi, body = loop.groups()
    count = int(hi) - int(lo) + 1
    statements = list(re.finditer(r'([^;]+);', body))
    if not statements or body[statements[-1].end():].strip() or count <= 0 or count * len(statements) > 32768:
        return []
    index = re.compile(r'\[\s*' + re.escape(iterator) + r'(?:\s*\*\s*(\d+))?(?:\s*([+-]\s*\d+))?\s*\]', re.I)
    result = []
    for statement in statements:
        pair = re.fullmatch(r'\s*(' + _PATH + r')\s*:=\s*(' + _PATH + r')\s*', statement[1])
        if not pair or not all(index.search(v) for v in pair.groups()):
            return []
        line = 1 + code.count('\n', 0, loop.start(4) + statement.start() + pair.start(1))
        for i in range(int(lo), int(hi) + 1):
            def address(m):
                offset = int(''.join((m[2] or '0').split()))
                return f'[{i * int(m[1] or 1) + offset}]'
            target, value = (re.sub(r'\s+', '', index.sub(address, v)) for v in pair.groups())
            if not fixed_path(target) or not fixed_path(value):
                return []
            result.append((target, value, line))
    return result


class ReleaseIndex:
    def __init__(self):
        self.blocks = []
        self.timed_outputs = defaultdict(list)
        self.timer_sites = []
        self.write_sites = []
        self.calls = []
        self.copies = defaultdict(list)
        self.timers = defaultdict(list)
        self.watchdogs = defaultdict(list)
        self.comparison_coils = defaultdict(list)
        self.unknown_roots = set()
        self.changed = set()
        self.coil_sites = {}
        self.coils = defaultdict(list)

    def read(self, model):
        for row in model.get('timed_outputs', ()):
            self.timed_outputs[row['scope'].split('::')[0].casefold(), row['relay'].casefold()].append(row)
        self.blocks = model.get('native_inline_slices', ())
        timer_nodes = set()
        for row in model.get('native_commands', ()):
            site = dict(scope=row['scope'], source_line=row['source_line'])
            if instance := row.get('timer_instance'):
                key = (row['scope'], row['network'], row['node'], row['source_line'])
                if key not in timer_nodes:
                    self.timer_sites.append((site, instance, row['timer_input'], named_arguments(row['arguments']).get('pt', '')))
                    timer_nodes.add(key)
            if '=' in row['arguments']:
                self.calls.append((site, row['command'].casefold(), named_arguments(row['arguments'])))
            if row.get('program_coil'):
                self.coil_sites[row['scope'], row['node'], row['source_line']] = {
                    k: row[k] for k in ('scope', 'network', 'source_line', 'node', 'command', 'arguments', 'guard',
                                        'guard_complete', 'coil_edge', 'negated', 'comparison_guard', 'protocol_guard', 'timer_driver') if k in row}
            elif row['command'].casefold() in ('coil_set', 'coil_reset', 'coil_write', 'move_write'):
                self.write_sites.append((site, row['arguments']))
        for row in model.get('range_writes', ()):
            self.write_sites.append((row, row['base']))
        for row in model.get('scalar_sinks', ()):
            self.write_sites.append((row, row['target']))

    def read_plcopen(self, root, address, timer_names):
        from plc_trace.analysis.successor_graph import STParser, WireBody, WireError, own_expr, pin, tag, text
        from plc_trace.source.plcopen_trace_control import ERRORS, _bodies, _program, _scope

        for unit in root.iter('{*}pou', '{*}action', '{*}method'):
            scope = _scope(unit)
            program = _program(unit, scope)
            continuous = unit.get('pouType', '').casefold() == 'program'
            for body in _bodies(unit):
                site = dict(scope=scope, program=program, source_line=body.sourceline)
                if tag(body) == 'ST':
                    code = ''.join(_executable_text(text(body), keep_positions=True))
                    self.blocks.append(dict(site, code=code, external_guard='TRUE' if continuous else ''))
                    calls = [m for m in re.finditer(r'(?<![\w.])('+_PATH+r')\s*\(', code)
                             if address(m[1], site).casefold() in timer_names]
                    if not calls:
                        continue
                    parser = STParser(code, condition_parser=source_condition, strict=False, retain_source=True)
                    try:
                        parser.seq()
                    except ERRORS:
                        pass  # Unparsed/conditional calls also count against unique ownership.
                    for match in calls:
                        inputs = defaultdict(list)
                        for arg in call_arguments(code, match.end()):
                            key, sep, value = arg.partition(':=')
                            if sep:
                                inputs[key.strip().casefold()].append(value.strip())
                        gate = ''
                        if (continuous and parser.call_guards.get(match.start()) == TRUE
                                and not _EARLY_EXIT.search(code, 0, match.start())
                                and len(inputs['in']) == len(inputs['pt']) == 1):
                            gate = inputs['in'][0]
                        located = dict(site, st_line=1+code.count('\n', 0, match.start()), offset=match.start())
                        self.timer_sites.append((located, match[1], gate, next(iter(inputs['pt']), '')))
                    continue
                wire = WireBody(body)
                for node in body:
                    if tag(node) == 'coil' and continuous:
                        try:
                            guard = wire.cp(node).text()
                        except (WireError, ValueError):
                            guard = ''
                        ident = node.get('localId', '')
                        self.coil_sites[scope, ident, node.sourceline] = dict(
                            site, source_line=node.sourceline, node=ident, arguments=own_expr(node),
                            command='coil_' + {'set':'set', 'reset':'reset'}.get(node.get('storage', '').lower(), 'write'),
                            guard=guard, guard_complete=bool(guard), coil_edge=node.get('edge', 'none').lower(),
                            negated=node.get('negated', '').lower() == 'true')
                    elif tag(node) in ('coil', 'outVariable', 'inOutVariable'):
                        self.write_sites.append((site, own_expr(node)))
                    if tag(node) != 'block' or not (name := node.get('instanceName')):
                        continue
                    if address(name, site).casefold() not in timer_names:
                        continue
                    gate, preset = '', ''
                    if continuous and not wire.duplicate_ids and node.get('typeName', '').upper() == 'TON':
                        try:
                            if wire.cp(pin(node, 'inputVariables', 'EN'), TRUE) == TRUE:
                                gate = wire.cp(pin(node, 'inputVariables', 'IN')).text()
                                preset = wire.value(pin(node, 'inputVariables', 'PT'))
                        except (WireError, ValueError):
                            gate = ''
                    located = dict(site, source_line=node.sourceline, node=node.get('localId'))
                    self.timer_sites.append((located, name, gate, preset))

    def bind(self, index):
        self.scan = index.scan
        self.inputs = {key: dict(signal=n, address=a, line=line) for key,(n,a,line) in index.scan.input_addresses.items()
                       if _INPUT.search(a)}
        def record_target(name, site):
            name = re.sub(r'\s+', '', name)
            root = re.match(r'[^\W\d]\w*', name)
            if not root:
                return ''
            if not fixed_path(name):
                self.unknown_roots.add(index.address(root[0],site).casefold())
                return ''
            return index.address(name, site).casefold()

        for site, kind, args in self.calls:
            for unit in index.scan.units.get(kind, ()):
                for formal, actual in args.items():
                    directions = index.scan.directions.get((unit, formal), ())
                    if any(d in ('outputvars', 'inoutvars') for d in directions):
                        self.write_sites.append((site, actual))
        self.calls.clear()
        for site, name in self.write_sites:
            if target := record_target(name, site):
                self.changed.add(target)
        for block in self.blocks:
            code = ''.join(_executable_text(block['code'], keep_positions=True))
            # Only top-level, continuously executed copies may carry input provenance.
            flow = _FLOW.search(code)
            limit = flow.start() if flow else len(code)
            mode = index.bound(dict(block, guard=block['external_guard']), '') if block.get('external_guard') else None
            straight = mode is not None and (mode == TRUE or bool_test(mode)) and not block.get('external_issue')
            if straight and (copies := indexed_copies(code)):
                for name, value, line in copies:
                    target = record_target(name, block)
                    self.copies[target].append(dict(signal=name, source=index.address(value, block),
                        line=block['source_line'], scope=block['scope'], st_line=line, when=mode.text()))
                continue
            for match in _ASSIGN.finditer(code):
                pos = match.start() - 1
                while pos >= 0 and code[pos].isspace():
                    pos -= 1
                if pos >= 0 and code[pos] in '(,':
                    continue  # Formal input binding in a call.
                target = record_target(match[1], block)
                if not target:
                    continue
                end = code.find(';', match.end())
                value = (_COPY.fullmatch(code[match.end():end].strip())
                         if end >= 0 and straight and match.start() < limit else None)
                if not value:
                    self.changed.add(target)
                    continue
                raw = re.sub(r'\s+', '', value[1] or value[2])
                if not fixed_path(raw):
                    self.changed.add(target)
                    continue
                note = _NOTE.match(block['code'], end+1)
                self.copies[target].append(dict(signal=match[1], source=index.address(raw, block),
                    line=block['source_line'], scope=block['scope'], st_line=1+code.count('\n',0,match.start()),
                    label=note[1].strip() if note else '', when=mode.text()))
            for match in re.finditer(r'=>\s*('+_PATH+r')',code):
                if target := record_target(match[1], block):
                    self.changed.add(target)
        self.blocks = self.write_sites = ()
        self.other_writes = self.changed.copy() | set(self.copies)
        for row in self.coil_sites.values():
            if key := record_target(row['arguments'], row):
                self.changed.add(key)
                gate = index.bound(row, '') if row['guard_complete'] else None
                self.coils[key].append((row, gate))
                if row.get('comparison_guard'):
                    comparison = index.bound(dict(row, guard=row['comparison_guard']), '')
                    for atom in required(comparison).values():
                        if atom.kind == 'eq' and atom.args[0].casefold() in index.channels:
                            self.comparison_coils[atom.args[0].casefold(), atom.args[1]].append((row, comparison))
        self.coil_sites.clear()
        destinations = set(self.copies) | self.changed
        self.prefixes = {name[:m.start()] for name in destinations for m in re.finditer(r'[.\[]',name)}
        self.destinations = destinations
        self.member_writes = defaultdict(set)
        for name in destinations:
            parent, sep, _ = name.rpartition('.')
            if sep:
                self.member_writes[parent + '.'].add(name)
        for site, instance, gate, preset in self.timer_sites:
            name = index.address(instance,site)+'.Q'
            item = dict(kind='on_delay', signal=name, preset=preset, source=site, input='')
            ancestors = [name[:m.start()].casefold() for m in re.finditer(r'[.\[]', name)]
            overwritten = any(k in self.destinations or k in self.unknown_roots for k in [name.casefold(), *ancestors])
            if gate and not overwritten:
                expr = index.bound(dict(site,guard=gate), '')
                item['input'] = expr.text()
                for atom in required(expr).values():
                    if atom.kind == 'eq' and atom.args[0].casefold() in index.channels:
                        self.watchdogs[atom.args[0].casefold(),atom.args[1]].append((item,expr))
            self.timers[name.casefold()].append(item)
        self.timer_sites.clear()

    def overlay_source(self, name):
        """Follow one zero-based BOOL view of an explicitly overlapping word."""
        match = re.fullmatch(r'(.+)\.(\w+)\[(\d+)\]', name)
        if not match:
            return None
        parent, leaf, offset = match.groups()
        # Resolve the containing declaration, including a qualified program local.
        member = self.scan.scalar_member(parent + '.' + leaf)
        if not member or member[0].casefold() not in self.scan.overlapping_types:
            return None
        owner = member[0].casefold()
        types = self.scan.members.get((owner, leaf.casefold()), ())
        array = re.fullmatch(r'ARRAY\s*\[\s*0\s*\.\.\s*(\d+)\s*\]\s*OF\s+BOOL',
                             next(iter(types)) if len(types) == 1 else '', re.I)
        if not array or int(offset) > int(array[1]):
            return None
        prefix = parent.casefold() + '.'
        # Competing writes to any overlapping view make a bit's origin ambiguous.
        written = self.member_writes.get(prefix, ())
        if len(written) != 1:
            return None
        word, = written
        width = {'BYTE': 8, 'WORD': 16, 'DWORD': 32, 'LWORD': 64}
        scalar = self.scan.members.get((owner, word[len(prefix):]), ())
        if len(scalar) != 1 or width.get(next(iter(scalar)).upper()) != int(array[1])+1:
            return None
        return dict(signal=name, source=word, type=owner, bit=int(offset))

    def provenance(self, name, mode=TRUE, *, retained=False):
        proof, seen = [], set()
        while name.casefold() not in seen:
            key = name.casefold()
            seen.add(key)
            ancestors = [key[:m.start()] for m in re.finditer(r'[.\[]',key)]
            if (key in self.changed or key in self.prefixes or key in self.unknown_roots or
                    any(n in self.destinations or n in self.unknown_roots for n in ancestors)):
                return []
            if key in self.inputs:
                return [*proof, self.inputs[key]]
            refs = self.copies.get(key, ())
            if not refs and (overlay := self.overlay_source(name)):
                proof.append(overlay)
                name = overlay['source']
                continue
            if len(refs) != 1:
                return []
            if not retained and refs[0].get('when', 'TRUE') not in ('TRUE', mode.text()):
                return []
            proof.append(refs[0])
            name = refs[0]['source']
        return []

    def input_contact(self, name):
        """A field input, or one cyclic coil carrying it with mode-exclusive simulation writers."""
        if direct := self.provenance(name, retained=True):
            return dict(input=name, mapping=direct, when='TRUE')
        key = name.casefold()
        definitions = self.coils.get(key, ())
        coils = [(w, gate) for w, gate in definitions if w['command'].casefold() == 'coil_write']
        ancestors = [key[:m.start()] for m in re.finditer(r'[.\[]', key)]
        if (len(coils) != 1 or key in self.other_writes or key in self.prefixes or key in self.unknown_roots or
                any(k in self.destinations or k in self.unknown_roots for k in ancestors)):
            return None
        coil, gate = coils[0]
        if gate is None or coil.get('negated') or coil.get('coil_edge', 'none') != 'none':
            return None
        terms = gate.args if gate.kind == 'and' else (gate,)
        if not all(bool_test(a) for a in terms):
            return None
        inputs = [(a, trail) for a in terms if a.kind == 'signal' and
                  (trail := self.provenance(a.args[0], retained=True))]
        if len(inputs) != 1:
            return None
        contact, trail = inputs[0]
        mode = combine('and', *(a for a in terms if a != contact))
        overrides = []
        for writer, control in definitions:
            if writer is coil:
                continue
            if control is None or compatible(combine('and', mode, control), '', 0, check_remaining=True):
                return None
            overrides.append(dict(line=writer['source_line'], scope=writer['scope'], when=control.text()))
        return dict(input=contact.args[0], mapping=trail, when=mode.text(), line=coil['source_line'],
                    scope=coil['scope'], alternate_writers=overrides)

    def owns_coils(self, signal, writers):
        """Every physical write to the flag must be one of the scoped protocol instructions."""
        key = signal.casefold()
        if key in self.other_writes or key in self.prefixes or key in self.unknown_roots or any(
                key[:m.start()] in self.destinations or key[:m.start()] in self.unknown_roots
                for m in re.finditer(r'[.\[]', key)):
            return False
        def location(site):
            return site['scope'], site.get('node'), site['source_line']
        rows = self.coils.get(key, ())
        return bool(rows) and all(control is not None and not row.get('negated') for row, control in rows) and (
            {location(row) for row, _ in rows} == {location(w['source']) for w in writers})

    def external(self, edge, expr, at_entry):
        if at_entry or expr.kind != 'eq' or not isinstance(expr.args[1], int):
            return None
        trail = self.provenance(expr.args[0])
        if not trail:
            return None
        opposite = negate(expr).key()
        for timer, control in self.watchdogs[edge.channel,edge.start]:
            if ((positive_preset(timer['preset']) or
                 (fixed_path(timer['preset']) and timer['preset'].upper() not in ('TRUE', 'FALSE')))
                    and opposite in required(control) and
                    compatible(control, edge.channel, edge.start, check_remaining=True) and
                    len(self.timers[timer['signal'].casefold()]) == 1):
                return dict(kind='input_response', signal=expr.text(), mapping=trail, monitor=timer)
        return None

    def after_timer(self, residual, done, edge):
        """A whole OR term may bypass the delay. Retain its alternatives verbatim."""
        terms = residual.args if residual.kind=='and' else (residual,)
        for term in terms:
            for atom in leaves(term):
                if atom.kind!='signal':
                    continue
                entries = self.timers.get(atom.args[0].casefold(), ())
                if len(entries)!=1:
                    continue
                item, = entries
                if not item['input'] or not positive_preset(item['preset']):
                    continue
                control = source_condition(item['input'])
                # Tie the call to this visit and its local feedback. A watchdog or
                # a free-running timer on the same device cannot establish this order.
                if (('eq',edge.channel,edge.start) not in required(control) or
                        not compatible(control, edge.channel, edge.start, check_remaining=True) or
                        not implies_at(control, done, edge.channel, edge.start)):
                    continue
                alternatives = term.args if term.kind=='or' else (term,)
                if not any(arm.key()==atom.key() for arm in alternatives):
                    continue
                yield term, dict(item, conditional=term.kind=='or')
                break
