"""A common projection for LD, embedded ST and native step exits.

Program facts are independent of Trace samples, comments and workbook rows.
The local witnesses below are predicates at the write, not scheduler traces.
"""
from collections import Counter
from dataclasses import asdict, dataclass
from itertools import product
from math import prod

from plc_trace.analysis.boundary_logic import combine, compatible, substitute
from plc_trace.analysis.branch_semantics import position, same_block
from plc_trace.analysis.feedback_successor import implies_at
from plc_trace.analysis.wait_conditions import bool_test, leaves, operands, required, truth
from plc_trace.source.source_expressions import source_condition


@dataclass(frozen=True)
class Command:
    target: str
    instance: str
    feedback: str
    source_line: int
    enable: str
    required_at_write: bool | None
    proof: tuple
    when_incomplete: bool = False


def local_cases(exit_guard, enables, budget=256):
    """Exhaust the Boolean/equality fragment over equivalence classes, with a hard cost bound."""
    domains = {}
    booleans = set()
    spellings = {}
    for formula in (exit_guard, *enables):
        for atom in leaves(formula):
            test = bool_test(atom)
            if test:
                name = test[0]
                booleans.add(name.casefold())
            elif atom.kind in ('eq','ne') and isinstance(atom.args[1], int):
                name = atom.args[0]
                domains.setdefault(name.casefold(), set()).add(atom.args[1])
            else:
                return dict(status='unsupported_predicate')
            spellings[name] = name.casefold()
    for key in sorted(booleans):
        if key in domains:
            return dict(status='inconsistent_types')
        domains[key] = {0,1}
    # One representative for the complement of the finite set of compared constants.
    for key, levels in domains.items():
        if key not in booleans:
            levels.add(next(i for i in range(len(levels)+1) if i not in levels))
    if prod(map(len, domains.values())) > budget or len(enables)>12:
        return dict(status='case_budget')
    cases = {}
    # Stable witnesses across processes and equivalent operand orderings.
    names = sorted(domains)
    for values in product(*(sorted(domains[k]) for k in names)):
        env = dict(zip(names, values))
        sample = {name:env[key] for name,key in spellings.items()}
        if truth(exit_guard, sample) is not True:
            continue
        selected = tuple(i for i, condition in enumerate(enables) if truth(condition,sample))
        cases.setdefault(selected, sample)
    return dict(status='local_only' if cases else 'unsatisfied', possible_without_command=() in cases,
                witnesses=[dict(active=list(selected), values=values) for selected,values in sorted(cases.items())])


def write_conflicts(edge, matched):
    """Retain every competing store. Only native ST gives lexical write order here."""
    conflicts = []
    for site, control, effect in matched:
        if not effect.get('drive'):
            continue
        for other, guard, update in matched:
            if (site is other or update['role'] not in ('signal_write','actuator_command')
                    or update['target'].casefold() != effect['target'].casefold()
                    or not compatible(combine('and', control, guard), edge.channel, edge.start,
                                      check_remaining=True)):
                continue
            ordered = (same_block(site, other) and same_block(site, edge.site)
                       and position(site)[1] >= 0 and position(other)[1] >= 0)
            if ordered and position(other) < position(site):
                continue
            relation = 'order_unresolved'
            if ordered and position(site) < position(other) < position(edge.site):
                guaranteed = (site.get('guard_complete') and other.get('guard_complete')
                              and implies_at(control, guard, edge.channel, edge.start))
                relation = 'later_write' if guaranteed else 'conditional_later_write'
            conflicts.append(dict(request=effect['target'], source=effect['source'],
                                  competing_source=update['source'], operation=update['kind'],
                                  value=other.get('value'), guard=update['guard'], relation=relation,
                                  device_observation='unknown'))
    return conflicts


def command_facts(edge, gate, matched, enabled_on_exit):
    commands, controls = [], []
    complete = edge.guard_known and not edge.site.get('write_conflict')
    for site, control, data in matched:
        if data['role'] != 'actuator_command':
            continue
        drive = data.get('drive') or {}
        required = (enabled_on_exit(edge, gate, site, control) if drive else
                    bool(edge.guard_known and site.get('guard_complete') and
                         implies_at(gate, control, edge.channel, edge.start)))
        when_incomplete = data.get('when_incomplete', False)
        complete = complete and site.get('guard_complete') and not when_incomplete
        controls.append(substitute(control, edge.channel, edge.start))
        native = data.get('native_bindings', ())
        instance = native[0]['instance'] if len(native) == 1 else data['target']
        commands.append(Command(data['target'], drive.get('binding',{}).get('instance', instance),
                         drive.get('feedback',''), site.get('source_line'), data['guard'],
                         None if when_incomplete or not site.get('guard_complete') or not edge.guard_known
                         else required, tuple(drive.get('proof', native)), when_incomplete))
    control_known = any(command.required_at_write for command in commands)
    # "If necessary, issue until done" is also execution responsibility, not
    # proof that the request is true on the final scan.
    responsibility = control_known or any(c.when_incomplete for c in commands)
    fact = dict(commands=[asdict(cmd) for cmd in commands])
    if complete and commands and not all(c.required_at_write for c in commands):
        cases = local_cases(gate, controls)
        fact['activation_cases'] = cases
        if cases['status'] == 'local_only' and not cases['possible_without_command']:
            responsibility = True
    if not complete and commands:
        # Retain the prior implication for an explicitly shared timer.
        responsibility = responsibility or any(
            enabled_on_exit(edge, gate, s, c) for s,c,e in matched if e.get('drive'))
    return fact, responsibility


def _conditions(index, edge, report):
    """Keep branch polarity and producer provenance even for incomplete peer guards."""
    facts = []
    roles = {r['condition']: r for r in report['conditions']}
    atoms = {a.key(): a for a in leaves(index.guards[edge.id])}
    for atom in atoms.values():
        row = roles[atom.text()]
        tags = list(dict.fromkeys(operands(atom)))
        facts.append(dict(expression=atom.text(), role=row['role'], required=row['required'],
                          operands=tags, peers=row['handshake_peers'], peer_cursor=row['peer_step_controller']))
    return facts


def _instrument(commands, cases, conditions, candidates):
    """Suggest distinguishing symbols, without assuming their runtime observability."""
    result = {}
    if cases and cases.get('status') == 'local_only' and len(cases['witnesses']) > 1:
        for command in commands:
            if command['required_at_write'] is not True:
                for symbol in (command['target'], command['feedback']):
                    if symbol and '=' not in symbol and ';' not in symbol:
                        result[symbol] = 'conditional_command'
    for candidate in candidates:
        result[candidate['request']] = 'verify_library_interface'
    for condition in conditions:
        if condition['peers'] and condition['required']:
            for name in condition['operands']:
                result.setdefault(name, 'peer_release')
    return result


def _command_order(model, site, command, contacts):
    """A new result may require a later cycle. A high level can predate the request."""
    for proof in command['proof']:
        if not proof.get('program'):
            continue
        order = model.order_between(site, proof)
        feedback = command['feedback'].casefold()
        if feedback in contacts:
            reverse = model.order_between(proof, site)
            order.update(feedback_required_level=contacts[feedback],
                         return_min_task_boundaries=reverse['min_task_boundaries'],
                         fresh_feedback_proven=False)
        yield order


def _inspect_route(inspect, flow):
    def add(expression, purpose):
        if expression:
            for name in operands(source_condition(expression)):
                inspect.setdefault(name, purpose)
    for source in flow['requests']:
        for bypass in source['bypasses']:
            add(bypass['selector'], 'request_bypass')
    for route in flow['exchanges']:
        inspect[route['reply']] = 'candidate_reply'
        for arm in route['alternatives']:
            if arm['kind'] == 'contact':
                inspect.setdefault(arm['signal'], 'alternative_release')
            for port in ('IN', 'EN'):
                add(arm.get('inputs', {}).get(port), 'alternative_release')


def exit_facts(index, edge, report):
    site = edge.site
    model = index.actuators.program
    facts = report.get('command_facts', {})
    commands = [dict(c) for c in facts.get('commands', ())]
    conditions = _conditions(index, edge, report)
    candidates = report.get('port_candidates', [])
    cases = facts.get('activation_cases')
    plan = report.get('phase_plan') or {}
    # Capture a native completion contract even when the frontend represents
    # the command as a block call rather than a record write.
    known = {(c['source_line'], c['feedback'].casefold()) for c in commands if c['feedback']}
    bindings = [dict(instance=c.get('instance'), request=c.get('target'), feedback=c.get('feedback'),
                     method=c.get('method'), line=c.get('source',{}).get('source_line'))
                for c in plan.get('commands', ()) if c.get('feedback')
                and (c.get('source',{}).get('source_line'),c['feedback'].casefold()) not in known]
    for cmd in commands:
        if cmd['feedback']:
            continue
        # A native call can drive several devices. Never zip by list order.
        matching = [b for b in bindings if b['line'] == cmd['source_line'] and b['request'] == cmd['target']]
        if len(matching) == 1:
            cmd.update(instance=matching[0]['instance'], feedback=matching[0]['feedback'])
        elif '=' in cmd['instance']:
            cmd['instance'] = ''
    contacts = {t[0].casefold():t[1] for atom in required(index.guards[edge.id]).values()
                if (t := bool_test(atom))}
    for command in commands:
        command['dispatch_order'] = list(_command_order(model, site, command, contacts))
    retained = report.get('retained_signals', [])
    delays = report.get('timed_inputs', [])
    inspect = _instrument(commands, cases, conditions, candidates)
    origin = index.command_flow.describe(commands, candidates)
    for fact in origin:
        if fact['incoming'] or fact['other_accesses'] or len(fact['sequence_writers']) > 1:
            inspect.setdefault(fact['request'], 'shared_command_input')
        for copy in fact['incoming'] + fact['outgoing']:
            for name in (copy['source'], copy['target'], *copy['selectors']):
                inspect.setdefault(name, 'command_transfer')
    competition = report.get('write_competition')
    if competition:
        for tag in competition['inspect']:
            inspect.setdefault(tag, 'competing_step_write')
    for path in delays:
        inspect.setdefault(path['signal'], 'timer_output')
        for pin in path['field_inputs']:
            inspect.setdefault(pin['signal'], 'timer_field_input')
    for flow in retained:
        inspect.setdefault(flow['signal'], 'retained_request')
        _inspect_route(inspect, flow)
    return dict(channel=edge.channel, start=edge.start, end=edge.end, source=report['source'],
                tasks=model.schedule(site.get('program') or site['scope']), guard=report['guard'],
                complete=report['guard_complete'], classification=report['classification'],
                evidence=report.get('evidence', []),
                duty=report['duty'], duty_evidence=report.get('duty_evidence'), commands=commands,
                completion_contracts=bindings, command_flow=origin,
                conditions=conditions, port_candidates=candidates, activation_cases=cases,
                competing_stores=report.get('competing_stores', []), write_competition=competition,
                inspect_signals=inspect, retained_signals=retained, timed_inputs=delays,
                release_checks=index.retained.by_request.get(edge.id, []),
                writes=[dict(target=e['target'], operation=e['kind'], guard=e['guard'], source=e['source'],
                             **({'after_exit':e['after_exit']} if e.get('after_exit') else {}))
                        for e in report['compatible_effects'] if e['role']=='signal_write'],
                phases=[dict(kind=p['kind'], start=p.get('start'), end=p.get('end'))
                        for p in plan.get('phases',())],
                unresolved_calls=[dict(target=e['target'], source=e['source'])
                                  for e in report['compatible_effects'] if e['role']=='source_call'],
                review=report['review_reasons'] + list(plan.get('review',())))


def analysis_report(index, exits):
    program = index.actuators.program
    totals = Counter()
    missing = []
    for key, row in exits.items():
        duty = row['duty']
        if duty['kind'] is not None:
            totals[duty['kind']+' / '+duty['level']] += 1
        if duty.get('flow_default'):
            missing.append(key)
    tags = {v.casefold() for row in exits.values() for c in row['conditions'] for v in c['operands']}
    # Intern the writer lists. A shared interlock can occur on thousands of paths.
    writers = {name:[{k:v for k,v in w.items() if k != 'comment'} for w in index.writers[name]]
               for name in sorted(tags) if index.writers.get(name)}
    # A partially decoded guard is useful for review, never proof of a handshake.
    for row in exits.values():
        if row['duty']['level'] not in ('暂定','待核'):
            continue
        for c in row['conditions']:
            for tag in c['operands']:
                peers = [w for w in writers.get(tag.casefold(), ())
                         if w['controller'].casefold() != row['channel']]
                if peers and any(not w['guard_complete'] for w in peers):
                    row['inspect_signals'].setdefault(tag, 'incomplete_peer_guard')
    anchors = {c['instance'] for row in exits.values() for c in row['commands']}
    status = []
    if not anchors and not any(v['completion_contracts'] for v in exits.values()) and (
            program.calls or any(row['unresolved_calls'] for row in exits.values())):
        status.append('unresolved_device_coverage')
    if missing:
        status.append('provisional_assignments')
    actuators = index.actuators
    bound = {b.instance.casefold() for group in actuators.inputs.values() for b in group
             if len(group) == 1 and len(actuators.instances[b.instance.casefold()]) == 1
             and len(actuators.outputs[b.outputs.casefold()]) == 1
             and (b.family != 'controller' or actuators.bound_routes.get(b))}
    flows = [flow for row in exits.values() for flow in row.get('retained_signals', ())]
    contracts = actuators.libraries.audit
    competitions = [e['write_competition'] for e in exits.values() if e.get('write_competition')]
    facts = {f['request']:f for row in exits.values() for f in row.get('command_flow', ())}
    copies = {(c['source'], c['target'], c['fragment'], c['ordinal'])
              for f in facts.values() for c in f['incoming'] + f['outgoing']}
    quality = dict(source_exits=len(exits), controller_calls=len(program.calls),
                   command_transfers=len(copies),
                   command_writer_conditions=dict(Counter(
                       item['status'] for f in facts.values() for item in f['conditions']['comparisons'])),
                   unchecked_writer_pairs=sum(f['conditions']['unchecked'] for f in facts.values()),
                   excluded_command_accesses=dict(Counter(
                       item['reason'] for f in facts.values() for item in f['excluded_accesses'])),
                   command_input_status=dict(Counter(f['status'] for f in facts.values())),
                   shared_command_exits=sum('shared_command_input' in e['evidence'] for e in exits.values()),
                   interlocked_output_exits=sum(any(p['method'] == 'ld_interlocked_outputs'
                       for c in e['commands'] for p in c['proof']) for e in exits.values()),
                   competing_step_exits=len(competitions),
                   competing_step_cases=dict(Counter(c['status'] for c in competitions)),
                   multiple_rival_exits=sum(len(c['rivals']) > 1 for c in competitions),
                   inferred_member_instances=len(actuators.inferred_members),
                   inferred_member_exits=sum('inferred_member' in e['evidence'] for e in exits.values()),
                   retained_signals=dict(Counter(f['status'] for f in flows)),
                   timed_inputs=dict(Counter(p['status'] for e in exits.values() for p in e['timed_inputs'])),
                   timed_wait_exits=sum('timed_field_release' in e.get('evidence', ()) for e in exits.values()),
                   command_orders=dict(Counter(o['relation'] for e in exits.values()
                                       for c in e['commands'] for o in c['dispatch_order'])),
                   competing_store_exits=sum(bool(r.get('competing_stores')) for r in exits.values()),
                   mapped_exchange_candidates=sum(len(f['exchanges']) for f in flows),
                   library_interfaces=dict(Counter(c['status'] for c in contracts)),
                   bound_instances=len(bound), parser_issues=len(program.issues),
                   command_exits=sum(bool(e['commands'] or e['completion_contracts']) for e in exits.values()),
                   provisional_flow_exits=len(missing), fallback_examples=missing[:5],
                   duty_levels=dict(Counter(e['duty']['level'] for e in exits.values())),
                   duty_states=dict(Counter(e['duty']['state'] for e in exits.values())),
                   unassigned_exits=sum(e['duty']['level'] == '待核' for e in exits.values()),
                   duty_rules=dict(Counter(e['duty']['rule'] for e in exits.values() if e['duty'].get('rule'))),
                   uncertain_port_exits=sum(bool(e['port_candidates']) for e in exits.values()),
                   port_candidate_limits=dict(Counter(
                       c.get('blocked_by', {}).get('reason', c['requires'])
                       for e in exits.values() for c in e['port_candidates'])),
                   unresolved_call_exits=sum(bool(e['unresolved_calls']) for e in exits.values()),
                   diagnostics=status)
    return dict(schema='plc-program-analysis/v2', dialect=index.dialect, diagnostics=status,
                source_exits=len(exits), duties=dict(totals), provisional_flow=missing,
                bound_instances=len(bound), controller_evidence=program.diagnostic(),
                signal_writers=writers, library_interfaces=contracts, quality=quality, exits=exits)
