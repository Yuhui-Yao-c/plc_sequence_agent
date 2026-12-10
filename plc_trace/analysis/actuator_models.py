"""Executable PLCopen device models. Names in source comments never establish a binding."""
import re

from plc_trace.analysis.boundary_logic import TRUE
from plc_trace.analysis.fb_transport import interface
from plc_trace.analysis.successor_graph import STParser, WireBody, connections, own_expr, pin, tag, text
from plc_trace.analysis.wait_conditions import bool_test, leaves
from plc_trace.capture.extract_step_variables import _executable_text
from plc_trace.capture.step_discovery import fixed_path
from plc_trace.source.plcopen_trace_control import ERRORS, _bodies
from plc_trace.source.source_expressions import source_condition
from plc_trace.trace.trace_call_evidence import POSITION_BLOCKS


_MEMBER_ACCESS = re.compile(r'(?<![\w.])(\w+)\s*\.\s*(\w+)(?:\s*\[(?:[^\[\];]|\[[^\[\];]*\])*\])*')


_ASSIGNMENT = re.compile(r'\s*:=')


def port_usage(unit):
    """Check that a locally defined FB consumes a request and produces its advertised feedback."""
    reads, writes = set(), set()
    for body in _bodies(unit):
        fragments = [text(body)] if tag(body) == 'ST' else [n.text or '' for n in body.iter('{*}STCode')]
        for fragment in fragments:
            code = ''.join(_executable_text(fragment, keep_positions=True))
            for match in _MEMBER_ACCESS.finditer(code):
                side = writes if _ASSIGNMENT.match(code, match.end()) else reads
                side.add((match[1].casefold(), match[2].casefold()))
        for node in body:
            if tag(node) in ('inVariable', 'contact'):
                side = reads
            elif tag(node) in ('outVariable', 'coil'):
                side = writes
            else:
                continue
            if match := _MEMBER_ACCESS.fullmatch(own_expr(node)):
                side.add((match[1].casefold(), match[2].casefold()))
    return reads, writes


def motion_wrapper(unit, types):
    """A transparent wrapper around a standard motion FB may use arbitrary record/port names."""
    bodies = _bodies(unit)
    if len(bodies) != 1 or tag(bodies[0]) not in ('LD', 'FBD') or unit.find('{*}actions') is not None:
        return None
    body, = bodies
    blocks = body.findall('{*}block')
    if len(blocks) != 1 or any(tag(n) in ('coil', 'inOutVariable') for n in body):
        return None
    block, = blocks
    kind = block.get('typeName', '').casefold()
    if kind not in POSITION_BLOCKS or kind in types.block_types or not block.get('instanceName'):
        return None
    wire = WireBody(body)
    if wire.duplicate_ids:
        return None
    try:
        if wire.cp(pin(block, 'inputVariables', 'EN'), TRUE) != TRUE:
            return None
        trigger = pin(block, 'inputVariables', 'Execute')
        if trigger is None or trigger.get('negated', '').lower() == 'true':
            return None
        request = wire.value(trigger)
    except ERRORS:
        return None
    done = pin(block, 'outputVariables', 'Done')
    if done is None or done.get('negated', '').lower() == 'true':
        return None
    destinations = {own_expr(done)} - {''}
    for sink in body.findall('{*}outVariable'):
        # Other outputs/writers in the wrapper require a separate ownership proof.
        if [(n, p.casefold()) for n,p in connections(sink)] != [(block.get('localId'), 'done')]:
            return None
        destinations.add(own_expr(sink))
    if len(destinations) != 1:
        return None
    feedback, = destinations
    if not all(fixed_path(path) and path.count('.') == 1 for path in (request, feedback)):
        return None
    indirect, command = request.split('.')
    outward, reply = feedback.split('.')
    formals = interface(unit)
    if (formals.get(indirect.casefold(), {}).get('direction') not in ('inputVars', 'inOutVars') or
            formals.get(outward.casefold(), {}).get('direction') not in ('outputVars', 'inOutVars')):
        return None
    return indirect.casefold(), outward.casefold(), command, reply, block.sourceline


# Shared by recognition and wording. These edges are usable only after
# compound_clamp has proved the whole relation in the local FB body.
COMPOUND_OUTPUTS = {
    'in.clamp_auto_r': 'out.openingmovement', 'in.clamp_auto_v': 'out.actioninitiation',
    'in.press_auto_r': 'out.output1', 'in.press_auto_v': 'out.output0',
}


def compound_clamp(unit):
    """Recognize a dual clamp/press controller by its two pairs of powered outputs."""
    formals = interface(unit)
    if (formals.get('in', {}).get('direction') not in ('inputVars', 'inOutVars') or
            formals.get('out', {}).get('direction') not in ('inOutVars', 'outputVars')):
        return False
    drives = COMPOUND_OUTPUTS
    proved = set()
    for body in _bodies(unit):
        if tag(body) != 'ST' or 'clamp_auto_' not in text(body).casefold():
            continue
        clean = ''.join(_executable_text(text(body), keep_positions=True))
        if re.search(r'\b(?:RETURN|JMP|GOTO)\b', clean, re.I):
            continue
        # Count only assignments outside FOR bodies. Loop-local effects are
        # immaterial to the pin contract and cannot serve as a direct witness.
        clean = re.sub(r'\bFOR\b(?:(?!\bFOR\b).)*?\bEND_FOR\s*;', ';', clean, flags=re.I | re.S)
        parser = STParser(clean, condition_parser=source_condition, strict=False, retain_source=True)
        try:
            parser.seq()
        except ERRORS:
            pass
        for output, value, guard, _, _ in parser.statements:
            if value.strip().upper() not in ('1', 'TRUE') or output.casefold() not in drives.values():
                continue
            for term in leaves(guard):
                test = bool_test(term)
                if test and test[1] and drives.get(test[0].casefold()) == output.casefold():
                    proved.add(test[0].casefold())
    return proved == set(drives)
