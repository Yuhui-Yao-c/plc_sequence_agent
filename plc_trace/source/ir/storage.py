"""Slice executable writes and mapped copies for retained PLCopen signals.

Step extraction is deliberately selective. A reset outside a sequence, an
aggregate assignment or an escaped address must not disappear from its proof.
"""
from collections import defaultdict
import re

from plc_trace.analysis.boundary_logic import BoundarySyntaxError, Expr, FALSE, IDENT, TRUE, integer, parse, symbol
from plc_trace.analysis.successor_graph import connections, own_expr, pin, pins, tag
from plc_trace.analysis.wait_conditions import bind, bool_test, operands
from plc_trace.capture.extract_step_variables import _executable_text
from plc_trace.capture.step_discovery import fixed_path, loop_may_write, _storage_region
from plc_trace.source.ir.program import first_line
from plc_trace.source.ir.structured import Lowering
from plc_trace.source.source_expressions import source_condition
from plc_trace.source.plcopen_trace_control import (
    ERRORS, EvidenceWire, _bodies, _marked_output, _program, _root, _scope,
)


def _branches(expr):
    if expr.kind == 'or':
        for child in expr.args:
            yield from _branches(child)
    else:
        yield expr


def _logical_arms(expr):
    for arm in _branches(expr):
        test = bool_test(arm)
        yield dict(kind='contact' if test else 'expression', guard=arm.text(),
                   **(dict(signal=test[0], level=test[1]) if test else {}))


def _arm(wire, ref, port, resolve, request):
    """One incoming wire. Keep FB.Q distinct from IN, including custom time bases."""
    node = wire.nodes.get(ref)
    if (request and node is not None and tag(node) == 'contact'
            and node.get('edge','none').casefold() in ('none','')
            and node.get('negated','').casefold() != 'true'
            and resolve(own_expr(node)).casefold() == request.casefold()):
        # A contact in series after a parallel branch is a common condition.
        # Peel only a single self-contact. Never expand arbitrary paths to DNF.
        for r, p in connections(node):
            for branch in _arm(wire, r, p, resolve, None):
                yield dict(branch, series=request)
        return
    if node is not None and tag(node) == 'block' and _marked_output(node, port, 'Q'):
        inputs = {}
        for name in ('EN', 'IN', 'PT'):
            p = pin(node, 'inputVariables', name)
            if p is None:
                continue
            try:
                inputs[name] = wire.value(p) if name == 'PT' else bind(wire.cp(p), resolve).text()
            except ERRORS:
                inputs[name] = None
        yield dict(kind='block_output', type=node.get('typeName'), instance=node.get('instanceName'),
                   port='Q', inputs=inputs, line=node.sourceline)
        return
    try:
        expr = bind(wire.resolve(ref, port), resolve)
    except ERRORS:
        yield dict(kind='unresolved_wire', node=ref, port=port)
        return
    yield from _logical_arms(expr)


def _fragment_references(code):
    """Separate plain predicate reads from unlowered accesses, including nested indices."""
    # A failed ST parse is not proof of a write. Only recognize complete, pure
    # conditions. A call, pointer, assignment or computed index stays unresolved.
    reads = []
    for match in re.finditer(r'\b(?:IF|ELSIF)\b([^;]*?)\bTHEN\b', code, re.I):
        test = match[1]
        if any(not fixed_path(symbol(name)) for name in re.findall(IDENT, test)):
            continue
        try:
            parse(test)
        except (BoundarySyntaxError, RecursionError):
            continue
        reads.append(match.span(1))
    # The outer ID consumes its indices. Look ahead so a record used inside
    # one is still assigned its own region, including in partially parsed ST.
    spans = iter(reads)
    span = next(spans, None)
    for ref in re.finditer(r'(?<!\w)(?=(' + IDENT + r'))', code):
        while span and ref.start() >= span[1]:
            span = next(spans, None)
        yield symbol(ref[1]), bool(span and span[0] <= ref.start() and ref.end(1) <= span[1])


class Storage:
    """A bounded, demand-driven storage slice. Never infer transport from a name."""
    def __init__(self):
        self.writes = defaultdict(list)
        self.unresolved_regions = defaultdict(set)
        self.predicate_reads = defaultdict(set)
        self.record_calls = {}
        self.bank_initializers = {}
        self.monitors = defaultdict(list)
        self.monitor_members = set()
        self.unbound_fragments = set()
        self.addresses = {}
        self.copies = defaultdict(list)
        self.watched = set()
        self.output_calls = defaultdict(list)
        self.action_calls = defaultdict(list)

    def read(self, root, index, signals, contacts=()):
        if not signals and not contacts:
            return
        self.watched.update(signals)
        types = index.plcopen_types
        for key, declarations in types.globals.items():
            if len(declarations) == 1:
                var = declarations[0].getparent().getparent()
                if var.get('address'):
                    self.addresses[key] = (var.get('address'), var.sourceline)
        fragments, ladders = [], []
        for unit in root.iter('{*}pou', '{*}action', '{*}method'):
            scope = _scope(unit)
            site = dict(scope=scope, program=_program(unit, scope),
                        unit=unit.get('pouType', tag(unit)).casefold())
            for body in _bodies(unit):
                if tag(body) == 'ST':
                    fragments.append((next(iter(body), body), site, None))
                else:
                    ladders.append((body, site))
                    fragments.extend((n, site, body) for n in body.iter('{*}STCode'))
        # A template may contain a global store. Until it is instantiated,
        # retain it as a potential writer only, never as a concrete copy.
        self.unbound_fragments = {n for n, (node, _, _) in enumerate(fragments)
                                  if any(p.get('pouType', '').casefold() in ('functionblock', 'function')
                                         for p in node.iterancestors('{*}pou'))}
        # Prefilter only. An actual binding always comes from the lowered call.
        targets = {_root(name) for name in contacts}
        for node, site, _ in fragments:
            source = node.text or ''
            if '=>' not in source:
                continue
            code = ''.join(_executable_text(source, keep_positions=True))
            for raw in re.findall(r'\bQ\s*=>\s*(\w+)', code, re.I):
                name = index.address(raw, site).casefold()
                if _root(name) in targets:
                    self.watched.add(name)
        if not self.watched:
            return
        for body, site in ladders:
            if site['unit'] != 'program':
                continue
            wire = None
            for node in body.iterchildren('{*}block'):
                if node.get('instanceName'):
                    continue
                name = (node.get('typeName') or '').casefold()
                if not name or not any((n.text or '').casefold() == 'action'
                                       for n in node.iter('{*}CallType')):
                    continue
                wire = wire or EvidenceWire(body, {}, {})
                try:
                    enable = wire.cp(pin(node, 'inputVariables', 'EN'), TRUE)
                    unconditional = enable == TRUE and not wire.duplicate_ids
                except ERRORS:
                    unconditional = False
                self.action_calls[site['program'], name].append(
                    dict(line=node.sourceline, node=node.get('localId'), unconditional=unconditional))
        # Direct reset contacts can reveal another bank, with unrelated subscripts.
        # Visit it even when its producer occurred earlier in the document.
        visited = set()
        for _ in range(2):
            roots = {_root(k) for k in self.watched} - visited
            if not roots:
                break
            visited.update(roots)
            self._scan(ladders, fragments, index, roots)

    def _scan(self, ladders, fragments, index, roots):
        names = {name.split('.')[-1].partition('[')[0] for name in self.watched if _root(name) in roots} | roots
        for body, site in ladders:
            wire = None
            for node in body.iterchildren('{*}coil','{*}outVariable','{*}inOutVariable'):
                raw = own_expr(node)
                if not raw:
                    continue
                path = index.address(symbol(raw), site)
                if (self.monitor_members and node.get('storage', '').casefold() == 'set'
                        and len(refs := connections(node)) == 1 and refs[0][1].upper() == 'Q'):
                    wire = wire or EvidenceWire(body, {}, {})
                    self._monitor(wire, node, refs[0], site, path, index.address)
                if _root(path) not in roots:
                    continue
                wire = wire or EvidenceWire(body, {}, {})
                self._ladder(node, site, path, wire, index.address)
            for node in body.iterchildren('{*}inVariable','{*}block'):
                if tag(node) == 'inVariable':
                    self._pointers(own_expr(node), site, node.sourceline, index.address, roots)
                else:
                    instance = node.get('instanceName')
                    if instance and _root(index.address(symbol(instance), site)) in roots:
                        self._write(index.address(symbol(instance), site), site, node.sourceline, 'invocation')
                    for section in ('outputVariables', 'inOutVariables'):
                        for p in pins(node, section):
                            raw = own_expr(p)
                            if raw and _root(index.address(symbol(raw), site)) in roots:
                                self._write(index.address(symbol(raw), site), site, node.sourceline, 'block_write')
        wires = {}
        for fragment, (node, site, body) in enumerate(fragments):
            source = node.text or ''
            origin = node.getparent().sourceline if node.getparent() is not None else node.sourceline
            if not names.intersection(re.findall(r'\w+', source.casefold())):
                continue
            outer = TRUE
            if body is not None:
                if body not in wires:
                    wires[body] = EvidenceWire(body, {}, {})
                block = next(node.iterancestors('{*}block'), None)
                origin = block.sourceline if block is not None else node.sourceline
                try:
                    outer = wires[body].cp(pin(block, 'inputVariables', 'EN'), TRUE)
                except ERRORS:
                    outer = Expr('opaque_cmp', ('@unknown_enable',))
            line = first_line(node)
            if body is None:
                line += source[:len(source)-len(source.lstrip())].count('\n')
                source = source.strip()
                origin = node.sourceline if tag(node) == 'ST' else origin
            self._structured(source, line, dict(site, origin=origin, fragment=fragment), index, roots, outer)

    def _write(self, target, site, line, kind, **info):
        key = _root(target)
        self.writes[key].append(dict(target=target, scope=site['scope'], program=site['program'],
                                      line=line, kind=kind, **info))

    def _monitor(self, wire, node, ref, site, path, address):
        if (wire.duplicate_ids or node.get('negated', '').lower() == 'true'
                or node.get('edge', 'none').casefold() not in ('none', '')
                or site['unit'] not in ('program', 'action')
                or any(p.get('pouType', '').casefold() in ('function', 'functionblock')
                       for p in node.iterancestors('{*}pou'))):
            return
        for arm in _arm(wire, *ref, lambda n: address(n, site), None):
            values = arm.get('inputs', {})
            if not values.get('IN') or not values.get('PT'):
                continue
            condition = source_condition(values['IN'])
            if not any(n.casefold() in self.monitor_members for n in operands(condition)):
                continue
            entry = dict(arm, output=path, coil_line=node.sourceline, scope=site['scope'])
            if entry not in self.monitors[condition.key()]:
                self.monitors[condition.key()].append(entry)

    def _ladder(self, node, site, path, wire, address):
        kind = node.get('storage','').casefold()
        arms = []
        control = {}
        if (tag(node) != 'coil' or kind not in ('set','reset') or wire.duplicate_ids
                or node.get('edge','none').casefold() not in ('none','')
                or node.get('negated','').casefold() == 'true'):
            kind = 'other_write'
        else:
            # Reset arms may have their self-contact peeled for retention
            # analysis. Always reconstruct the original gate for writer checks.
            if connections(node):
                try:
                    gate = bind(wire.cp(node), lambda name: address(name, site))
                    control = dict(guard=gate.text(), disabled=gate == FALSE)
                except ERRORS:
                    pass
            for ref, port in connections(node):
                arms.extend(_arm(wire, ref, port, lambda name: address(name, site), path if kind == 'reset' else None))
            for arm in arms:
                if arm['kind'] == 'contact':
                    self.watched.add(arm['signal'].casefold())
        self._write(path, site, node.sourceline, kind, node=node.get('localId'), arms=arms, **control)

    def _pointers(self, code, site, line, address, roots):
        for m in re.finditer(r'\bADR\s*\(\s*([\w.]+(?:\[[^\]]+\])?)', code, re.I):
            target = address(symbol(m[1]), site)
            if _root(target) in roots:
                self._write(target, site, line + code.count('\n', 0, m.start()), 'address_taken')

    def _call(self, op, site, index, resolve, roots, order):
        instance = resolve(op.target)
        if _root(instance) in roots:
            self._write(instance, site, op.line, 'invocation', **order)
        ports = op.ports() or {}
        declaration = index.plcopen_types.external_instance(op.target, site['program'], 'TON') if ports else None
        direction, raw = ports.get('q', ('', ''))
        if declaration is not None and direction == '=>' and fixed_path(raw) and _root(resolve(raw)) in roots:
            self.output_calls[resolve(raw).casefold()].append((site, op, order['ordinal'], declaration.sourceline))
            self.watched.add(instance.casefold())
            for name in operands(source_condition(ports.get('in', ('',''))[1] or 'FALSE')):
                if fixed_path(name):
                    self.watched.add(resolve(name).casefold())
        # A function with a writable reference can modify a whole bank.
        for arg in op.arguments:
            if declaration is not None and re.match(r'\s*(?:IN|PT)\s*:=', arg, re.I):
                continue
            value = re.split(r':=|=>', arg)[-1].strip()
            if re.fullmatch(r'[\w.]+(?:\[[^\]]+\][\w.]*)*', value) and _root(resolve(value)) in roots:
                target = resolve(value)
                self._write(target, site, op.line, 'call_argument', call=op.target,
                            guard=bind(op.guard, resolve).text(), **order)
                self.record_calls[order['fragment'], order['ordinal']] = op

    def _structured(self, source, line, site, index, roots, outer):
        code = ''.join(_executable_text(source, keep_positions=True))
        self._pointers(code, site, line, index.address, roots)
        resolve = lambda raw: index.address(symbol(raw), site)
        lower = Lowering()
        seen = set()
        ops = lower.read(code, line, outer)
        # An aggregate clear may share an initialization fragment with integer
        # stores to the participating cursors. Retain that execution context,
        # without inferring the value of a call or deleting the possible write.
        if not lower.issues and any(op.arguments and op.target.casefold() == 'clear' for op in ops):
            assignments = {}
            for ordinal, op in enumerate(ops):
                if op.arguments is None:
                    path = resolve(op.target).casefold()
                    if path in index.channels:
                        try:
                            value = integer(op.value)
                        except ValueError:
                            value = None
                        assignments[path] = (op.line, value) if op.guard == outer else None
                elif (op.target.casefold() == 'clear' and len(op.arguments) == 1 and op.guard == outer
                        and symbol(op.arguments[0]).isidentifier() and _root(resolve(op.arguments[0])) in roots):
                    self.bank_initializers[site['fragment'], ordinal] = assignments.copy()
        for ordinal, op in enumerate(ops):
            order = dict(fragment=site['fragment'], ordinal=ordinal)
            if op.arguments is not None:
                self._call(op, site, index, resolve, roots, order)
                continue
            dest = resolve(op.target)
            src = resolve(op.value) if fixed_path(op.value) else ''
            if _root(dest) in roots:
                key = op.offset, dest if fixed_path(dest) else _storage_region(dest)
                if key not in seen:
                    seen.add(key)
                    kind = 'assignment' if fixed_path(dest) else 'indexed_write'
                    condition = bind(op.guard, resolve)
                    arms = list(_logical_arms(condition))
                    if dest.casefold() in self.watched:
                        self.watched.update(a['signal'].casefold() for a in arms if a['kind']=='contact')
                    self._write(dest, site, op.line, kind, offset=op.offset, value=op.value,
                                guard=condition.text(), arms=arms, indices=op.loops,
                                origin=site['origin'], **order)
            if not src or not fixed_path(dest):
                continue
            for local, mapped, mode in ((src,dest,'publish'),(dest,src,'sample')):
                if _root(local) not in roots or _root(mapped) not in self.addresses:
                    continue
                raw = op.target if mode == 'publish' else op.value
                if not index.plcopen_types.valid_actual(raw, site['program']):
                    continue
                address, declaration = self.addresses[_root(mapped)]
                self.copies[local.casefold()].append(dict(
                    direction=mode, local=local, mapped=mapped, base_address=address,
                    declaration_line=declaration, line=op.line, scope=site['scope'],
                    program=site['program'], guard=bind(op.guard, resolve).text(), indices=op.loops, **order))
        if lower.issues:
            # Preserve the broad blocker for existing consumers. For a member
            # inquiry, also retain which subrecords actually occur in the text.
            for name, read_only in _fragment_references(code):
                path = resolve(name)
                if _root(path) in roots:
                    regions = self.predicate_reads if read_only else self.unresolved_regions
                    regions[site['scope'], line, _root(path)].add(_storage_region(path))
            for token in sorted(set(re.findall(r'\b\w+\b', code))):
                path = resolve(token)
                if _root(path) in roots:
                    self._write(path, site, line, 'unresolved_fragment')

    def accesses(self, name):
        return [w for w in self.writes.get(_root(name), ())
                if w['kind'] == 'address_taken' or loop_may_write(name, {_storage_region(w['target'])})]
