"""Bind a user FB output to the nonretentive IEC timer that is necessary for it."""
import re
from collections import Counter

from plc_trace.analysis.wait_conditions import required
from plc_trace.analysis.boundary_logic import BoundarySyntaxError, IDENT, TRUE, integer
from plc_trace.analysis.phase_releases import positive_preset
from plc_trace.source.omron_native import NativeRung, NativeWireError, kind, params, pin, port_name, refs

_DURATION = re.compile(r'NanoSecToTime\(\s*(?:INT|DINT|UINT|UDINT)_TO_LINT\(\s*(\w+)\s*\)\s*\*\s*(\d+)\s*\)', re.I)


def duration_contract(unit, writes, code, conditions):
    """Exactly one ordinary internal coil receives Q. Reject competing assignments or calls."""
    calls = [n for rung in unit.iter('{*}Rung') for n in rung if kind(n) == 'Block']
    timers = {n.get('instanceName', '').casefold(): n for n in calls
              if kind(n) == 'Block' and n.get('typeName', '').upper() == 'TON' and n.get('instanceName')}
    uses = Counter(n.get('instanceName', '').casefold() for n in calls if n.get('instanceName'))
    formals = {n.get('name', '').casefold() for v in unit.iter('{*}InputVars') for n in v.iter('{*}Variable')}
    for signal in sorted(conditions):
        sites = writes.get(signal, ())
        if len(sites) != 1 or re.search(r'(?<![\w.])'+re.escape(signal)+r'\b', code, re.I):
            continue
        coil, = sites
        if (kind(coil) != 'Coil' or coil.get('latch') or coil.get('edge', 'none') != 'none'
                or coil.get('negated') == 'true'):
            continue
        wire = NativeRung(coil.getparent())
        links = refs(wire.input_cp(coil))
        if len(links) != 1 or links[0] not in wire.ports or links[0] in wire.duplicates:
            continue
        timer, port, cp = wire.ports[links[0]]
        name = timer.get('instanceName', '').casefold()
        if (port.upper() != 'Q' or cp.get('negated') == 'true' or cp.getparent().get('negated') == 'true'
                or timers.get(name) is not timer or uses[name] != 1 or writes.get(name+'.q')
                or re.search(r'(?<![\w.])'+re.escape(name)+r'\b', code, re.I)):
            continue
        try:
            preset = wire.value(pin(timer, 'PT'))
            timer_input = required(wire.gate(pin(timer, 'IN')))
            enables = sorted(p for p in formals if ('signal', p) in timer_input)
            if not enables:
                continue
        except (NativeWireError, BoundarySyntaxError):
            continue
        proof = dict(timer=name, timer_line=timer.sourceline, relay_line=coil.sourceline, enables=enables)
        if positive_preset(preset):
            return dict(proof, literal=preset)
        if (preset.casefold() in formals and not writes.get(preset.casefold())
                and not re.search(r'(?<![\w.])'+re.escape(preset)+r'\b', code, re.I)):
            return dict(proof, parameter=preset)
        # An unconditional straight-line assignment before the timer can convert an
        # integer formal into TIME. Ignore comments and preserve the actual scale.
        if not preset.isidentifier() or writes.get(preset.casefold()):
            continue
        pattern = re.compile(r'\b'+re.escape(preset)+r'\s*:=\s*([^;]+);', re.I)
        assignments = list(pattern.finditer(code))
        if len(assignments) != 1 or re.search(r'(?<![\w.])'+re.escape(preset)+r'\b', pattern.sub('', code), re.I):
            continue
        m = _DURATION.fullmatch(assignments[0][1].strip())
        if (not m or m[1].casefold() not in formals or writes.get(m[1].casefold()) or not 0 < int(m[2]) < 2**63
                or re.search(r'(?<![\w.])'+re.escape(m[1])+r'\b', _DURATION.sub('', code), re.I)):
            continue
        from plc_trace.capture.extract_step_variables import _executable_text
        for st in unit.iter('{*}ST'):
            if len(st) or not st.text or st.sourceline >= timer.sourceline:
                continue
            body = ''.join(_executable_text(st.text, keep_positions=True))
            inline = next((n for n in st.iterancestors() if kind(n) == 'InlineST'), None)
            if not pattern.search(body) or re.search(r'\b(?:IF|CASE|FOR|REPEAT|WHILE|JMP|RETURN)\b', body, re.I) or inline is None:
                continue
            w = NativeRung(inline.getparent())
            try:
                if w.gate(w.input_cp(inline)) == TRUE:
                    return dict(proof, parameter=m[1], scale_ns=int(m[2]), conversion_line=st.sourceline)
            except (NativeWireError, BoundarySyntaxError):
                continue
    return None


def output_wires(wire, contracts, scope, network):
    """Use pin identities for the FB and every parallel input to each consuming coil."""
    known = {}
    for node in wire.nodes:
        name = node.get('typeName', '').upper()
        instance = node.get('instanceName', '')
        if not instance or not re.fullmatch(IDENT, instance):
            continue
        for port in params(node, 'OutputVariables'):
            label = port_name(port)
            contract = contracts.get(name, {}).get(label.upper(), {})
            timing = contract.get('stability')
            if not timing or 'TON' in contracts:
                continue
            cp = port.find('{*}ConnectionPointOut')
            if cp is None or cp.get('negated') == 'true' or port.get('negated') == 'true':
                continue
            rid = cp.get('connectionPointOutId')
            if rid not in wire.ports or rid in wire.duplicates:
                continue
            enable = []
            for formal in contract['inputs']:
                if formal.casefold() not in timing['enables']:
                    continue
                try:
                    enable.append(wire.gate(pin(node, formal)).text())
                except (NativeWireError, BoundarySyntaxError):
                    enable.append('')
            preset = timing.get('literal', '')
            if not preset:
                try:
                    preset = wire.value(pin(node, timing['parameter']))
                except (NativeWireError, BoundarySyntaxError):
                    pass
            ns = integer(preset) if timing.get('scale_ns') else None
            positive = positive_preset(preset) if not timing.get('scale_ns') else (
                ns is not None and 0 < ns * timing['scale_ns'] < 2**63)
            known[rid] = dict(type=contract['type'], instance=instance, output=label,
                formal_enables=enable, preset=preset, positive=positive, definition=contract['source_line'],
                timing=timing, scope=scope, network=str(network), source_line=node.sourceline)
    for node in wire.nodes:
        if kind(node) != 'Coil' or node.get('latch') or node.get('negated') == 'true' or node.get('edge','none') != 'none':
            continue
        links = refs(wire.input_cp(node))
        for rid in links:
            if rid in known:
                yield dict(known[rid], relay=node.get('operand'), relay_line=node.sourceline,
                           bypass=len(links) != 1)
