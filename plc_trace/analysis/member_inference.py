"""Verify a missing scalar input against a complementary two-command interface.

All evidence comes from this project. An inferred use never becomes a registry
entry or a statement about what code is present inside the library.
"""
from collections import defaultdict

from plc_trace.analysis.boundary_logic import FALSE, compatible
from plc_trace.analysis.branch_semantics import position, same_block
from plc_trace.analysis.wait_conditions import asserted, bool_test, operands, required
from plc_trace.source.source_expressions import source_condition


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
        flow = index.command_flow
        paired, followers, ambiguous = {}, {}, False
        read_calls = defaultdict(set)
        exclusions = defaultdict(list)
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
            paths = [owner+'.'+f for f in (field, anchor, original)] + [output+'.'+r for r in replies]
            for path in paths:
                read_calls[b].update(flow.reads.get(path, ()))
                exclusions[b].extend(flow.excluded.get(path, ()))
            blocker = next((flow.other[p][0] for p in paths if flow.other.get(p)), None)
            if blocker:
                _blocked(by_input[owner], blocker)
                continue
            if any(flow.incoming.get(p) for p in paths):
                # A follower can never corroborate its own master or another
                # candidate. Only a complete pair from a verified source qualifies.
                source = flow.paired_source(owner, (field, anchor))
                if source and not flow.incoming.get(owner+'.'+original):
                    followers[b] = (source, observations)
                _blocked(by_input[owner], dict(reason='unverified_copy_origin'))
                continue
            paired[b] = observations
        # Two independent command sites and two opposite-direction controls.
        # Multiple exits of one command, or duplicated FB calls, are not votes.
        anchors = {b for b, obs in paired.items()
                   if any(a != z for a, _ in obs[field] for z, _ in obs[anchor])}
        if ambiguous or len(anchors) < 2 or any(
                len({state for b in anchors for state, _ in paired[b][f]}) < 2 for f in (field, anchor)):
            continue
        # Trace back to a clean two-direction root. A cycle has no such
        # root. Keep the proof as a chain, without claiming same-scan order.
        independent_count = len(paired)
        roots = {b.inputs.casefold(): (b,) for b in anchors}
        while followers:
            ready = [b for b, (src, _) in followers.items() if src in roots]
            if not ready:
                break
            for b in ready:
                src, obs = followers.pop(b)
                paired[b] = obs
                roots[b.inputs.casefold()] = (*roots[src], b)
        for b, obs in paired.items():
            local_state, local_exit = min(obs[field])
            chain = roots.get(b.inputs.casefold(), ())
            witness = next(((x, ref, reverse)
                            for x in sorted(anchors - {b} - set(chain), key=lambda x: x.instance.casefold())
                            for state, ref in sorted(paired[x][field]) if state != local_state
                            for opposite, reverse in sorted(paired[x][anchor]) if opposite != state), None)
            if not witness:
                _blocked(by_input[b.inputs.casefold()], dict(reason='missing_independent_pair'))
                continue
            support, independent, complementary = witness
            proof = dict(adapter.contract_proofs[b], method='inferred_member', member=field,
                         contract_member=original, feedback=members[original][1], call_guard=b.enable,
                         support_instances=independent_count, bidirectional_instances=len(anchors),
                         local_exit=local_exit, independent_instance=support.instance,
                         independent_exit=independent, complementary_exit=complementary,
                         read_only_calls=[dict(call=c, line=line, record=record)
                                          for c, line, record in sorted(read_calls[b])])
            if exclusions[b]:
                proof['excluded_accesses'] = exclusions[b]
            if len(chain) > 1:
                proof.update(copy_chain=[link.instance for link in chain], runtime_writer_proven=False)
            adapter.inferred_members[b, field] = (members[original], proof)
            for f, _, site, _, effect in by_input[b.inputs.casefold()]:
                if f == field and effect.get('port_candidate') and asserted(site) is True:
                    drive = adapter.command(effect['target'])
                    if drive:
                        # A repeated member identifies an instruction. Only the
                        # exits that require its feedback may use that boundary.
                        drive['feedback_exits'] = [] if len(chain) > 1 else sorted(witnessed[id(effect)])
                        effect.pop('port_candidate')
                        effect.update(role='actuator_command', drive=drive)
