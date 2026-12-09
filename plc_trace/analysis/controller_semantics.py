"""Summarize typed ST and LD controllers using their data flow, never their project names."""
from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations
import re

from plc_trace.analysis.boundary_logic import IDENT, TRUE, symbol
from plc_trace.analysis.fb_transport import interface
from plc_trace.analysis.interlocked_outputs import interlocked_outputs
from plc_trace.analysis.successor_graph import tag
from plc_trace.analysis.wait_conditions import required
from plc_trace.source.ir.structured import Lowering
from plc_trace.source.ir.program import first_line
from plc_trace.source.plcopen_trace_control import _bodies
from plc_trace.source.source_expressions import source_condition
from plc_trace.trace.trace_call_evidence import POSITION_BLOCKS


@dataclass(frozen=True)
class Route:
    """One conditional device capability, expressed in formal parameters."""
    request: str
    feedback: str
    method: str
    lines: tuple
    slots: tuple = ()
    terminals: tuple = ()
    instance: str = ''

    def accepts(self, member, slot):
        if member.casefold() != self.request.split('.')[1].casefold():
            return False
        if not self.slots:
            return slot is None
        if not slot or not slot.isdecimal():
            return False
        lo, hi, stride = self.slots
        n = int(slot)
        if lo is None or not stride or (n-lo)*stride < 0 or (n-lo) % stride:
            return False
        return hi is None or (hi-n)*stride >= 0


def positive(expr):
    """Only positive Boolean operands, never substring matches in a formula."""
    if expr.kind == 'signal':
        yield expr.args[0]
    elif expr.kind in ('and', 'or'):
        for part in expr.args:
            yield from positive(part)


def _record(path, names):
    return path.count('.') == 1 and path.partition('.')[0].casefold() in names


def _field(path):
    return path.partition('[')[0].casefold()


def _indexed(path, index):
    return path.casefold().endswith('['+index+']') and '[' not in path[:-(len(index)+2)]


def _motion_instances(unit, types):
    result = {}
    for var in unit.findall('./{*}interface/{*}localVars/{*}variable'):
        kind = var.findall('./{*}type//{*}derived')
        if len(kind) == 1:
            name = kind[0].get('name','').casefold()
            if name in POSITION_BLOCKS and name not in types.block_types:
                result[var.get('name','').casefold()] = name
    return result


def _visible(writes, target, consumer):
    """Candidates at a use, allowing retained inputs from the previous scan.

    A later unconditional assignment kills older definitions. A write after the
    use is considered only if no unconditional write precedes the use.
    """
    items = writes.get(target, ())
    before = [w for w in items if w.offset < consumer.offset]
    after = [w for w in items if w.offset > consumer.offset]
    for item in reversed(after + before):
        yield item
        if item.guard == TRUE:
            break


def _motion_paths(unit, types, ops, writes, inputs, outputs):
    """Trace Execute/Position and Done through local intermediates and retained MC inputs."""
    machines = _motion_instances(unit, types)
    for call in ops:
        if call.arguments is None or (base := _field(call.target)) not in machines:
            continue
        params = call.ports()
        if params is None:
            continue
        instance = call.target.casefold()
        def assignments(port):
            if port in params and params[port][1]:
                if params[port][0] == ':=':
                    yield params[port][1], call
            else:
                for op in _visible(writes, instance+'.'+port, call):
                    yield op.value, op
        done = params.get('done', ('',''))
        replies = [(symbol(done[1]), call.line)] if done[0] == '=>' else []
        replies.extend((a.target, a.line) for a in ops if a.arguments is None
                       and symbol(a.value).casefold() == instance+'.done' and a.guard == TRUE)
        triggers = [(value, ref) for value, ref in assignments('execute')
                    if symbol(value).casefold() in ('true', '1', 'bool#true')
                    or any(positive(source_condition(value)))]
        if not triggers:
            continue
        for value, trigger in triggers:
            for ref in positive(source_condition(value)):
                if _record(ref, inputs) and '[' not in ref and len(replies) == 1:
                    answer, evidence = replies[0]
                    if (not any(op.offset > call.offset and op.guard == TRUE and
                                symbol(op.value).casefold() != instance+'.done'
                                for op in writes.get(answer.casefold(), ())) and
                            _record(answer, outputs) and '[' not in answer and re.fullmatch(IDENT, answer)):
                        yield Route(ref, answer, 'motion_pins', (trigger.line, call.line, evidence),
                                    instance=call.target)
        if machines[base] != 'mc_moveabsolute':
            continue
        # Follow the data feeding the position input, including a target
        # selected in an earlier stage and consumed by a later scan.
        positions = []
        for value, use in assignments('position'):
            ref = symbol(value).casefold()
            for select in _visible(writes, ref, use):
                source = symbol(select.value)
                if re.fullmatch(IDENT, source) and '[' in source:
                    positions.append((select, source, use.line))
        if not positions:
            continue
        for clear, response, domain, feedback_ops in _indexed_ack(writes, inputs, outputs):
            req = clear.target.partition('[')[0]
            for select, target, line in positions:
                if not any(_indexed_part(target, calc) for calc in feedback_ops):
                    continue
                # A matching reset and feedback alone say nothing about motion.
                # Require positive dependence on this request at Execute or
                # in the assignment selecting this very position.
                direct = any(_field(p) == req.casefold() and _index(p) == _index(target)
                             for p in positive(select.guard))
                drivers = [op for value, use in triggers for signal in positive(source_condition(value))
                           for op in _visible(writes, signal.casefold(), use)
                           if any(_field(p) == req.casefold() and _index(p) == _index(target)
                                  for p in positive(source_condition(op.value)))]
                if direct or drivers:
                    proof = (select.line, line, drivers[0].line if drivers else triggers[0][1].line,
                             call.line, clear.line, *[a.line for a in feedback_ops])
                    yield Route(req, response, 'indexed_motion', tuple(dict.fromkeys(proof)),
                                domain, instance=call.target)
                    break


def _index(path):
    return path.partition('[')[2].casefold()


def _indexed_part(target, op):
    """Compare array roots and the bound feedback index, not a textual prefix."""
    index = _index(op.target)
    return any(_field(m[0]) == _field(target) and _index(m[0]) == index
               for m in re.finditer(IDENT, symbol_spaces(op.value)))


def symbol_spaces(raw):
    return re.sub(r'\s*([.\[\]])\s*', r'\1', raw)


def _indexed_ack(writes, inputs, outputs):
    for group in writes.values():
        for clear in group:
            if not clear.loops or symbol(clear.value).casefold() not in ('false','0','bool#false'):
                continue
            index, *domain = clear.loops[-1]
            if not _indexed(clear.target, index) or not _record(clear.target, inputs):
                continue
            for term in required(clear.guard).values():
                if term.kind != 'signal':
                    continue
                path = term.args[0]
                if not _indexed(path, index) or not _record(path, outputs):
                    continue
                calc = [op for op in writes.get(path.casefold(), ())
                        if op.loops and op.loops[-1] == clear.loops[-1] and
                        re.search(r'[<>]', op.value)]
                if calc:
                    yield clear, path.partition('[')[0], tuple(domain), calc


def _encoded_slot(value, index):
    """Normalize an affine slot encoding on both sides of a bus."""
    scalar = re.sub(r'\s+', '', value).casefold()
    key = re.escape(index)
    if re.fullmatch(r'(?:[a-z]+_to_[a-z]+\(' + key + r'(?:[+-]\d+)?\)|' + key + r'(?:[+-]\d+)?)', scalar):
        return re.sub(r'\b' + key + r'\b', 'slot', scalar)


def _bus_routes(ops, inputs, outputs):
    """Keep the known fieldbus ABI at the boundary. Derive internal members
    from the transmitted code, received code and reset of the request.
    """
    if 'eip_input' not in inputs or 'eip_output' not in outputs:
        return
    sends, replies, resets = defaultdict(list), defaultdict(list), {}
    for op in ops:
        if op.arguments is not None or len(op.loops) != 1:
            continue
        index, lo, hi, stride = op.loops[0]
        domain = (lo, hi, stride)
        if None in domain:
            continue
        target = op.target.casefold()
        tx = re.fullmatch(r'eip_output\[(\d+)\]', target)
        if tx:
            code = _encoded_slot(op.value, index)
            if code:
                for term in positive(op.guard):
                    if _record(term, inputs) and _indexed(term, index):
                        sends[domain,tx[1],code].append((term.partition('[')[0], op.line))
            continue
        if not _indexed(target, index):
            continue
        value = symbol(op.value).casefold()
        field = op.target.partition('[')[0]
        rx = re.fullmatch(r'eip_input\[(\d+)\]=(.+)', value)
        if rx and op.guard == TRUE and _record(field, outputs):
            code = _encoded_slot(rx[2], index)
            if code:
                replies[domain,rx[1],code].append((field, op.line))
        if value in ('0','false','bool#false') and _record(field, inputs):
            for term in required(op.guard).values():
                if term.kind == 'signal' and _indexed(term.args[0], index):
                    resets[domain,field.casefold(),_field(term.args[0])] = op.line
    for key, requests in sends.items():
        if any(other != key and other[1] == key[1] for other in sends):
            continue
        if len(replies[key]) != 1:
            continue
        feedback, rx_line = replies[key][0]
        domain, word, _ = key
        # The legacy contract also permits a write-only command record.
        # With renamed members require positive evidence of acknowledgement.
        valid = []
        for request, line in requests:
            clear = resets.get((domain, request.casefold(), feedback.casefold()))
            legacy = (request.casefold(), feedback.casefold()) == ('in.topos','out.posdone')
            if clear or legacy:
                valid.append((request, (line, rx_line, clear) if clear else (line,rx_line)))
        # Keep distinct manual and automatic command banks separate. The
        # declared primary bank takes precedence only for this ABI.
        if len(valid) > 1:
            valid = [v for v in valid if v[0].partition('.')[0].casefold() == 'in']
        if len(valid) == 1:
            request, lines = valid[0]
            yield Route(request, feedback, 'indexed_bus', lines, domain,
                        (f'eip_output[{word}]', f'eip_input[{word}]'))


def _mapped_paths(writes, inputs, outputs):
    """A slot copied to an output and checked against a mapped input on the same device."""
    for clear, response, domain, calcs in _indexed_ack(writes, inputs, outputs):
        req = clear.target.partition('[')[0]
        for group in writes.values():
            for send in group:
                if send.guard != TRUE or not _record(send.target, outputs):
                    continue
                match = re.fullmatch(re.escape(req)+r'\[(\d+)\]', symbol(send.value), re.I)
                if not match:
                    continue
                slot = int(match[1])
                if not Route(req, response, '', (), domain).accepts(req.partition('.')[2], str(slot)):
                    continue
                for calc in calcs:
                    index = calc.loops[-1][0]
                    for node in _conjunctions(source_condition(calc.value)):
                        keys = list(required(node).values())
                        if not any(t.kind == 'eq' and t.args[0].casefold() == index
                                   and t.args[1] == slot for t in keys):
                            continue
                        for atom in keys:
                            if atom.kind != 'signal':
                                continue
                            received = atom.args[0]
                            if received.partition('.')[0].casefold() == send.target.partition('.')[0].casefold():
                                yield Route(req, response, 'mapped_pair', (send.line, calc.line, clear.line),
                                            (slot,slot,1), (send.target,received))


def _conjunctions(expr):
    if expr.kind == 'and':
        yield expr
    if expr.kind in ('and','or'):
        for part in expr.args:
            yield from _conjunctions(part)


def _directional_pairs(ops, inout):
    """Opposed outputs, a direction latch and mutually checked sensors on one reference."""
    groups = defaultdict(list)
    for op in ops:
        if op.arguments is None and _record(op.target, inout) and not op.loops and op.guard != TRUE:
            groups[op.guard.key()].append(op)
    arms = []
    for group in groups.values():
        def one(value):
            matches = [a for a in group if symbol(a.value).casefold() == value]
            return matches[0] if len(matches) == 1 else None
        on = one('true')
        # Other cleared signals (e.g. a toggle request) may share the arm.
        if not on:
            continue
        for off in [a for a in group if symbol(a.value).casefold() == 'false']:
            for latch in [a for a in group if a.value.strip().isdecimal()]:
                bank = on.target.partition('.')[0].casefold()
                if not all(_record(a.target,{bank}) for a in (off,latch)):
                    continue
                arms.append((on,off,latch,bank))
    for left, right in combinations(arms,2):
        a,b,c,bank = left
        d,e,f,other = right
        if (bank != other or a.target.casefold() != e.target.casefold() or
                b.target.casefold() != d.target.casefold() or c.target.casefold() != f.target.casefold()
                or c.value == f.value):
            continue
        def resolve(arm, opposite):
            on,off,latch,_ = arm
            other_reads = {p.casefold() for p in positive(opposite[0].guard)}
            requests = [p for p in positive(on.guard) if _record(p,{bank}) and p.casefold() not in other_reads]
            if len(requests) != 1:
                return
            for calc in ops:
                if calc.arguments is not None or calc.guard != TRUE or not _record(calc.target,{bank}):
                    continue
                expr = source_condition(calc.value)
                terms = list(required(expr).values())
                if not any(t.kind=='eq' and t.args[0].casefold()==latch.target.casefold()
                           and t.args[1]==int(latch.value) for t in terms):
                    continue
                direct = {p.casefold() for p in positive(expr) if _record(p,{bank})}
                excluded = {t.args[0].args[0].casefold() for t in terms if t.kind=='not' and t.args[0].kind=='signal'}
                if direct and excluded:
                    yield requests[0],calc,direct,excluded
        for r,s in ((left,right),(right,left)):
            for req,calc,sensors,inverted in resolve(r,s):
                if any(sensors & neg and inverted & inputs for _,_,inputs,neg in resolve(s,r)):
                    yield Route(req,calc.target,'opposed_outputs',
                                (r[0].line,r[1].line,r[2].line,calc.line,s[0].line,s[1].line),
                                terminals=(r[0].target,r[1].target))


def summarize(unit, types):
    ports = interface(unit)
    def names(*dirs):
        return {k for k,v in ports.items() if v['direction'] in dirs}
    inputs = names('inputVars','inOutVars')
    outputs = names('inOutVars','outputVars')
    bodies = _bodies(unit)
    if len(bodies) == 1 and tag(bodies[0]) == 'LD':
        return tuple(Route(**r) for r in interlocked_outputs(unit, bodies[0], ports, types)), []
    if len(bodies)!=1 or tag(bodies[0])!='ST' or not inputs or not outputs:
        return (), []
    body, = bodies
    node = next(iter(body), body)
    lower = Lowering(symbolic=True)
    ops = lower.read(''.join(node.itertext()), first_line(node))
    writes = defaultdict(list)
    for op in ops:
        if op.arguments is None:
            writes[op.target.casefold()].append(op)
    routes = (*_motion_paths(unit, types, ops, writes, inputs, outputs),
              *_mapped_paths(writes, inputs, outputs), *_bus_routes(ops, inputs, outputs),
              *_directional_pairs(ops, names('inOutVars')))
    return tuple(dict.fromkeys(routes)), lower.issues
