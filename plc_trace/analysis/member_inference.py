"""Verify a missing scalar input against a complementary two-command interface.

All evidence comes from this project. An inferred use never becomes a registry
entry or a statement about what code is present inside the library.
"""
from collections import defaultdict
import re

from plc_trace.analysis.boundary_logic import FALSE, IDENT, TRUE, compatible, symbol
from plc_trace.analysis.branch_semantics import position, same_block
from plc_trace.analysis.successor_graph import tag
from plc_trace.analysis.wait_conditions import asserted, bool_test, operands, required
from plc_trace.capture.extract_step_variables import _executable_text
from plc_trace.capture.step_discovery import loop_may_write, _storage_region
from plc_trace.source.ir.structured import Lowering
from plc_trace.source.plcopen_trace_control import _bodies, _root
from plc_trace.source.source_expressions import source_condition


def candidate_banks(index):
    """Include non-sequence writes in the existing storage scan, on demand."""
    if not any(e.get('port_candidate') for items in index.effects.values() for _, _, e in items):
        return set()
    return {bank.casefold() for b in index.actuators.contract_members for bank in (b.inputs, b.outputs)}


def _key(binding, adapter):
    return (adapter.contract_proofs[binding]['contract'], binding.type.casefold(),
            binding.input_formal, binding.output_formal)


def _observation(index, binding, state, site, enable, replies, enabled_on_exit):
    """Only a mandatory, positive contact in the same network can support a role."""
    outputs = binding.outputs.casefold() + '.'
    if (not site.get('guard_complete') or asserted(site) is not True or
            any(name.casefold().startswith(outputs) for name in operands(enable))):
        return
    for edge in index.index.outgoing.get(state, ()):
        gate = index.guards[edge.id]
        if (not edge.complete or not same_block(site, edge.site)
                or (site.get('wired_exits') and edge.site.get('source_id') not in site['wired_exits'])
                or (position(site)[1] >= 0 and position(site) >= position(edge.site))
                or not compatible(gate, *state, check_remaining=True)
                or not enabled_on_exit(edge, gate, site, enable)):
            continue
        for atom in required(gate).values():
            test = bool_test(atom)
            if test and test[0].casefold().startswith(outputs):
                feedback = test[0].casefold()[len(outputs):]
                if feedback in replies:
                    yield feedback, test[1], edge.id


def _only_reads(index, access, path):
    """Discharge a whole-record call only for a visible, non-escaping ST input.

    A synchronous copy from A.member to B.member leaves A intact. B still
    has a competing producer. Reject unbound, indirect and compound accesses.
    """
    storage = index.retained.storage
    target = access['target'].casefold()
    formal = storage.named_actuals.get((access['fragment'], access['ordinal'], target))
    if not formal or not (path == target or path.startswith(target + '.')):
        return False
    unit, _ = index.plcopen_types.resolve(access['call'], access['program'])
    if unit is None or tag(unit) != 'pou' or unit.get('pouType', '').casefold() != 'functionblock':
        return False
    params = [n for n in unit.findall('{*}interface/*/{*}variable') if n.get('name', '').casefold() == formal]
    if len(params) != 1 or tag(params[0].getparent()) not in ('inputVars', 'inOutVars'):
        return False
    bodies = _bodies(unit)
    if (len(bodies) != 1 or tag(bodies[0]) != 'ST' or
            any(tag(n) in ('action', 'method') for n in unit.iter() if isinstance(n.tag, str))):
        return False
    code = ''.join(_executable_text(''.join(bodies[0].itertext()), keep_positions=True))
    member = formal + path[len(target):]
    lower = Lowering()
    operations = list(lower.read(code, 1, TRUE))
    if lower.issues or re.search(r'\b(?:ADR|REF)\s*\(|\bREF=|\^', code, re.I):
        return False
    reads = 0
    for match in re.finditer(r'(?<!\w)' + IDENT, code):
        ref = symbol(match[0]).casefold()
        if not loop_may_write(member, {_storage_region(ref)}):
            continue
        if ref != member:
            return False
        reads += 1
    # Every mention has to be explained by a simple assignment RHS.
    return reads == sum(op.arguments is None and symbol(op.value).casefold() == member for op in operations)


def _external_store(index, binding, path, *, request=False, read_calls=None):
    """A direct write, alias or another call can invalidate the apparent pairing."""
    for access in index.retained.storage.accesses(path):
        target = access['target'].casefold()
        if access['kind'] == 'unresolved_fragment':
            regions = index.retained.storage.unresolved_regions.get((access['scope'], access['line'], _root(path)))
            if regions and not loop_may_write(path, regions):
                continue
        if access['kind'] == 'address_taken' and not loop_may_write(path, {_storage_region(target)}):
            continue
        # The matched typed call itself consumes/produces the whole record.
        if access['scope'] == binding.scope and target in (binding.inputs.casefold(), binding.outputs.casefold()):
            if (access['kind'] == 'call_argument' and access['line'] == binding.line and
                    index.address(access['call'], access).casefold() == binding.instance.casefold()):
                continue
            if access['kind'] == 'block_write' and access['line'] == binding.line:
                continue
        if access['kind'] == 'call_argument' and _only_reads(index, access, path):
            if read_calls is not None:
                read_calls.add((access['call'], access['line'], target))
            continue
        if request and target == path and access['kind'] in ('assignment', 'set'):
            if any(w['source']['scope'] == access['scope'] and w['level'] is True and
                   ((access['kind'] == 'set' and w['source'].get('node') == access['node']
                     and w['source']['source_line'] == access['line']) or
                    (access['kind'] == 'assignment' and access['origin'] == w['source']['source_line']
                     and access['offset'] == w['source'].get('offset')))
                   for w in index.writers.get(path, ())):
                continue
        return dict(reason='possible_additional_write', path=path, kind=access['kind'],
                    source_line=access['line'], target=target, call=access.get('call'))
    return None


def _blocked(records, reason):
    for _, _, _, _, data in records:
        if candidate := data.get('port_candidate'):
            candidate['blocked_by'] = reason


def verify_members(index, enabled_on_exit):
    adapter = index.actuators
    groups = defaultdict(list)
    for b, members in adapter.contract_members.items():
        if len(members) == 2 and all(v[1] and not v[2] for v in members.values()):
            groups[_key(b, adapter)].append(b)
    if not groups:
        return
    by_input = defaultdict(list)
    for state, items in index.effects.items():
        for site, gate, data in items:
            owner, _, field = data['target'].casefold().rpartition('.')
            if owner in adapter.inputs and field.isidentifier():
                by_input[owner].append((field, state, site, gate, data))
    for bindings in groups.values():
        members = adapter.contract_members[bindings[0]]
        replies = {v[1].casefold(): name for name, v in members.items()}
        proposed = {(f, d['port_candidate']['possible_reply'].rsplit('.', 1)[1].casefold(), d['kind'])
                    for b in bindings for f, _, _, _, d in by_input[b.inputs.casefold()]
                    if 'port_candidate' in d}
        if len(proposed) != 1 or len(replies) != 2:
            continue
        field, reply, operation = proposed.pop()
        original = replies[reply]
        anchor, = members.keys() - {original}
        # A known write to the registered member disproves a global rename.
        # A possible aggregate alias disqualifies only the affected instance.
        if any(b.inputs.casefold()+'.'+original in index.writers or any(
                a['target'].casefold() == b.inputs.casefold()+'.'+original
                for a in index.retained.storage.accesses(b.inputs+'.'+original)) for b in bindings):
            continue
        paired, ambiguous = {}, False
        read_calls = defaultdict(set)
        witnessed = defaultdict(set)
        for b in bindings:
            owner, output = b.inputs.casefold(), b.outputs.casefold()
            if (len(adapter.inputs[owner]) != 1 or len(adapter.outputs[output]) != 1 or
                    len(adapter.instances[b.instance.casefold()]) != 1 or source_condition(b.enable) == FALSE):
                continue
            observations = defaultdict(list)
            for f, state, site, gate, data in by_input[owner]:
                if site['kind'] != operation:
                    continue
                for feedback, level, edge in _observation(index, b, state, site, gate, replies, enabled_on_exit):
                    if f in (field, anchor):
                        expected = original if f == field else anchor
                        if not level or replies[feedback] != expected:
                            ambiguous = True
                        else:
                            observations[f].append((state, edge))
                            witnessed[id(data)].add(edge)
                    elif level and feedback == reply:
                        ambiguous = True
            if not observations[field]:
                _blocked(by_input[owner], dict(reason='missing_local_pair'))
                continue
            queries = [(owner+'.'+f, True) for f in (field, anchor, original)]
            queries.extend((output+'.'+r, False) for r in replies)
            blocker = next((issue for path, req in queries if (issue := _external_store(
                index, b, path, request=req, read_calls=read_calls[b]))), None)
            if blocker:
                _blocked(by_input[owner], blocker)
                continue
            paired[b] = observations
        # Two independent command sites and two opposite-direction controls.
        # Multiple exits of one command, or duplicated FB calls, are not votes.
        anchors = {b for b, obs in paired.items()
                   if any(a != z for a, _ in obs[field] for z, _ in obs[anchor])}
        if ambiguous or len(anchors) < 2 or any(
                len({state for b in anchors for state, _ in paired[b][f]}) < 2 for f in (field, anchor)):
            continue
        for b, obs in paired.items():
            local_state, local_exit = min(obs[field])
            witness = next(((x, ref, reverse)
                            for x in sorted(anchors - {b}, key=lambda x: x.instance.casefold())
                            for state, ref in sorted(paired[x][field]) if state != local_state
                            for opposite, reverse in sorted(paired[x][anchor]) if opposite != state), None)
            if not witness:
                _blocked(by_input[b.inputs.casefold()], dict(reason='missing_independent_pair'))
                continue
            support, independent, complementary = witness
            proof = dict(adapter.contract_proofs[b], method='inferred_member', member=field,
                         contract_member=original, feedback=members[original][1], call_guard=b.enable,
                         support_instances=len(paired), bidirectional_instances=len(anchors),
                         local_exit=local_exit, independent_instance=support.instance,
                         independent_exit=independent, complementary_exit=complementary,
                         read_only_calls=[dict(call=c, line=line, record=record)
                                          for c, line, record in sorted(read_calls[b])])
            adapter.inferred_members[b, field] = (members[original], proof)
            for f, _, site, _, effect in by_input[b.inputs.casefold()]:
                if f == field and effect.get('port_candidate') and asserted(site) is True:
                    drive = adapter.command(effect['target'])
                    if drive:
                        # A repeated member identifies an instruction. Only the
                        # exits that require its feedback may use that boundary.
                        drive['feedback_exits'] = sorted(witnessed[id(effect)])
                        effect.pop('port_candidate')
                        effect.update(role='actuator_command', drive=drive)
