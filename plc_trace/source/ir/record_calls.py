"""A demand-driven member slice through a named, visible ST invocation."""
from collections import Counter
import re

from plc_trace.analysis.boundary_logic import FALSE, IDENT, combine, symbol
from plc_trace.analysis.fb_transport import interface
from plc_trace.analysis.successor_graph import tag
from plc_trace.analysis.wait_conditions import bind, bool_test, leaves, operands, replace_atoms
from plc_trace.capture.extract_step_variables import _executable_text
from plc_trace.capture.step_discovery import fixed_path, loop_may_write, _storage_region
from plc_trace.source.ir.program import first_line
from plc_trace.source.ir.structured import Lowering
from plc_trace.source.plcopen_trace_control import _bodies


def _summary(unit):
    bodies = _bodies(unit)
    if (len(bodies) != 1 or tag(bodies[0]) != 'ST' or
            any(tag(n) in ('action', 'method') for n in unit.iter() if isinstance(n.tag, str))):
        return
    node = next(iter(bodies[0]), bodies[0])
    code = ''.join(_executable_text(''.join(node.itertext()), keep_positions=True))
    lower = Lowering()
    ops = tuple(lower.read(code, first_line(node)))
    ports = interface(unit)
    if (lower.issues or re.search(r'\b(?:ADR|REF)\s*\(|\bREF=|\^', code, re.I)
            or len(ports) != len(unit.findall('{*}interface/*/{*}variable'))):
        return
    refs = Counter(symbol(m[0]).casefold() for m in re.finditer(r'(?<!\w)' + IDENT, code))
    return ports, ops, refs


def _bind_gate(gate, ports, args, resolve):
    """Only pass by-value Boolean selectors; never leak an FB local into its caller."""
    actuals, constants = {}, {}
    for atom in leaves(gate):
        test = bool_test(atom)
        if not test:
            return
        name, level = test
        key = name.casefold()
        port = ports.get(key, {})
        mode, raw = args.get(key, ('', ''))
        if mode != ':=' or port.get('direction') != 'inputVars' or not port.get('bool'):
            return
        if raw.casefold() in ('true', 'false', 'bool#true', 'bool#false'):
            constants[atom.key()] = raw.casefold().endswith('true') == level
        elif fixed_path(raw):
            actuals[name] = resolve(raw)
        else:
            return
    return bind(replace_atoms(gate, constants), actuals.__getitem__)


def _uses(refs, path):
    return sum(n for ref, n in refs.items() if loop_may_write(path, {_storage_region(ref)}))


class RecordCalls:
    """Cache the definition once, then specialize each actual at its own call site."""
    def __init__(self):
        self.definitions = {}

    def inspect(self, index, access, path):
        target = access['target'].casefold()
        if not (path == target or path.startswith(target + '.')):
            return
        call = index.retained.storage.record_calls.get((access['fragment'], access['ordinal']))
        args = call.ports() if call else None
        if not args or call.loops:
            return
        unit, _ = index.plcopen_types.resolve(access['call'], access['program'])
        if unit is None or tag(unit) != 'pou' or unit.get('pouType', '').casefold() != 'functionblock':
            return
        if unit not in self.definitions:
            self.definitions[unit] = _summary(unit)
        summary = self.definitions[unit]
        if not summary:
            return
        ports, ops, refs = summary
        resolve = lambda raw: index.address(symbol(raw), access)
        actuals = {}
        for name, (mode, raw) in args.items():
            direction = ports.get(name, {}).get('direction')
            if direction not in ('inputVars', 'inOutVars', 'outputVars'):
                return
            if mode != ('=>' if direction == 'outputVars' else ':='):
                return
            if not fixed_path(raw) or raw.casefold() in ('true', 'false'):
                if direction != 'inputVars':
                    return
                continue
            if not index.plcopen_types.valid_actual(raw, access['program']):
                return
            actual = resolve(raw).casefold()
            if any(loop_may_write(actual, {_storage_region(other)}) for other in actuals.values()):
                return
            actuals[name] = actual
        formal = next((n for n, a in actuals.items() if a == target), None)
        if not formal or ports[formal]['direction'] not in ('inputVars', 'inOutVars'):
            return
        if path == target and ports[formal]['direction'] == 'inputVars' and ports[formal]['bool']:
            return 'read'
        member = formal + path[len(target):]
        # Every mention must be covered. Passing the reference on, assigning
        # the parent, an indirect subscript or a second write all block proof.
        mentions = _uses(refs, member)
        reads = sum(op.arguments is None and symbol(op.value).casefold() == member for op in ops)
        if mentions == reads:
            return 'read'
        stores = [op for op in ops if op.arguments is None and op.target.casefold() == member]
        if mentions != 1 or len(stores) != 1 or ports[formal]['direction'] != 'inOutVars':
            return
        op, = stores
        source = symbol(op.value).casefold()
        root = source.partition('.')[0]
        if (not fixed_path(source) or op.loops or root not in actuals or root == formal or
                ports[root]['direction'] not in ('inOutVars', 'inputVars')):
            return
        if _uses(refs, source) != sum(a.arguments is None and symbol(a.value).casefold() == source for a in ops):
            return
        if any(atom.kind == 'opaque_cmp' for atom in leaves(call.guard)):
            return
        selectors = {name.casefold() for name in operands(op.guard)}
        if any(a.target.casefold() in selectors for a in ops):
            return
        inner = _bind_gate(op.guard, ports, args, resolve)
        if inner is None:
            return
        guard = combine('and', bind(call.guard, resolve), inner)
        if guard == FALSE:
            return
        return dict(source=actuals[root] + source[len(root):], target=path, guard=guard.text(),
                    selectors=sorted(set(operands(guard))), scope=access['scope'], program=access['program'],
                    line=call.line,
                    fragment=access['fragment'], ordinal=access['ordinal'], method='st_reference',
                    call=access['call'], definition=unit.get('name'), definition_line=op.line,
                    source_formal=source, target_formal=member)
