"""Branch-resolved wait intent, entry checks and communicating signal writers."""
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
import re

from plc_trace.source.ir.exits import command_facts, exit_facts, write_conflicts
from plc_trace.analysis.command_flow import CommandFlow
from plc_trace.analysis.member_inference import verify_members
from plc_trace.analysis.write_competition import competition
from plc_trace.analysis.timed_inputs import timed_inputs, timed_release
from plc_trace.analysis.actuator_interfaces import ActuatorInterfaces, enabled_on_exit
from plc_trace.analysis.branch_semantics import compare_exits, position, same_block, symbol_reading
from plc_trace.analysis.boundary_logic import Expr, TRUE, combine, compatible, integer, negate, substitute
from plc_trace.analysis.decision_checks import routing_decision
from plc_trace.analysis.external_tasks import ExternalTasks
from plc_trace.analysis.feedback_successor import implies_at
from plc_trace.analysis.phase_coverage import coverage_record
from plc_trace.analysis.phase_contracts import CompletionContracts
from plc_trace.analysis.outlet_facts import bound_axis_reading, conditional_commands, direct_write_description, outlet_reading
from plc_trace.analysis.operator_routes import operator_bit, production_route, selector_enable
from plc_trace.analysis.phase_releases import ReleaseIndex, zero_preset
from plc_trace.analysis.permission_proofs import same_step_exchange
from plc_trace.analysis.retained_signals import RetainedSignals
from plc_trace.analysis.state_checks import record_check
from plc_trace.analysis.handshake_paths import publication_reading
from plc_trace.analysis.step_duty import DEVICE, DUTY_SCHEMA, Duty, exit_duty, start_duty
from plc_trace.analysis.duty_evidence import complementary_bypass, source_responsibility
from plc_trace.analysis.step_phases import source_plan
from plc_trace.analysis.structural_releases import review_structure, structural_reading
from plc_trace.analysis.wait_conditions import asserted, bind, bool_test, factor, leaves, operands, required, wire_tree, without
from plc_trace.capture.extract_step_variables import _SourceScan
from plc_trace.capture.step_discovery import fixed_path
from plc_trace.description.source_readings import drive_reading, pending_peer_reading, retained_reading
from plc_trace.description.branch_readings import structural_wording
from plc_trace.description.trace_description_report import action_text
from plc_trace.source.plcopen_trace_control import step_comment_text
from plc_trace.source.source_expressions import source_condition
from plc_trace.source.source_format import detect_source_format
from plc_trace.trace.action_branches import BranchIndex, Write
from plc_trace.trace.trace_source_evidence import _command_role

OUTPUT_ADDRESS = re.compile(r'^%QX?\d+(?:\.\d+)*$|^ECAT://[^/]+/[^/]*[ _]digital\s+outputs?\s+CH\d+', re.I)
INDICATOR = re.compile(r'指示|报警|状态|反馈|就绪|许可|允许|互锁|握手|灯|蜂鸣|\b(?:lamp|light|status|alarm|ready|indicator|permit|permissive|interlock|ack)\b', re.I)
LOC_FIELDS = ('program', 'scope', 'network', 'source_line', 'st_line', 'node', 'offset', 'binding')


def gate_known(edge):
    return bool(edge.site.get('guard_complete')) and not any(
        token in edge.site['guard'] for token in ('@wired_output(', '@condition(', '__source_predicate_'))


def location(site):
    return {k: site[k] for k in LOC_FIELDS if k in site}


def context(site):
    return (site.get('program'), site['scope'],
            tuple((c['scope'], c['instance'], c['source_line'], c.get('node'), c.get('offset'))
                  for c in site.get('binding', ())))


def contact_paths(expr):
    """Only conjunction/disjunction retain a contact's literal polarity along a path."""
    if expr.kind in ('and', 'or'):
        for child in expr.args:
            yield from contact_paths(child)
    elif test := bool_test(expr):
        yield (test[0].casefold(), test[1])


@dataclass
class Exit:
    write: Write
    condition: Expr
    report: dict


@dataclass
class Step:
    channel: str
    value: int
    exits: list[Exit]
    report: dict


class WaitIndex:
    def __init__(self, source):
        self.dialect = detect_source_format(source)
        self.scan = _SourceScan(None, self.dialect, False)
        self.scan.read(source)
        self.timers = {((unit[1]+'.') if unit else '').casefold()+name
                       for (unit, name), types in self.scan.declarations.items()
                       if types == {'TON'} and (unit is None or unit[0] == 'program')}
        self.actuators = ActuatorInterfaces()
        self.contracts = CompletionContracts(self.scan)
        self.releases = ReleaseIndex()
        self.retained = RetainedSignals()
        self.raw_move_sites = []
        self.register_writes = []
        self.data_copies = defaultdict(list)
        self.network_moves = defaultdict(list)
        options = {}
        if self.dialect == 'plcopen':
            from plc_trace.capture.plcopen_discovery import discover
            options['on_symbols'] = self.set_symbols
            def read_interfaces(root, types):
                self.plcopen_types = types
                self._project = root
                self.actuators.read(root, types, self.address)
            options['on_interfaces'] = read_interfaces
            options['on_register_write'] = lambda *w: self.register_writes.append(w)
            options['on_releases'] = lambda root: self.releases.read_plcopen(root, self.address, self.timers)
        else:
            from plc_trace.capture.sysmac_discovery import discover
            options['include_scalar_writes'] = True
            def read_commands(model):
                self.raw_move_sites = model.get('raw_move_sites', [])
                for site in self.raw_move_sites:
                    self.network_moves[site['scope'], site.get('network')].append(site)
                    if site.get('copy_from') and not site['issue'] and site['guard']:
                        self.data_copies[site['scope'], site['network']].append(site)
                self.contracts.read(model)
                self.releases.read(model)
            options['on_commands'] = read_commands
        writes, unknown, entries = [], defaultdict(list), defaultdict(list)
        def unresolved(name, start, site):
            unknown[name.casefold(), start].append(site)
        def entry(name, end, site):
            entries[name.casefold(), end].append(site)
        discovery = discover(source, self.scan, on_transition=lambda *row: writes.append(Write(*row)),
                             on_unresolved=unresolved, on_entry=entry, **options)
        self.index = BranchIndex(writes, unknown, entries)
        self.issues = discovery.issues
        self.channels = {k: c.name for k, c in discovery.candidates.items() if c.edges}
        self.other_step_work = {(key, step) for key, candidate in discovery.candidates.items()
                                for step in candidate.other_step_work}
        self.work_guards = {(key, step): guards for key, c in discovery.candidates.items()
                            for step, guards in c.work_guards.items()}
        # Mode/register writes selected by a production step do not make the register a peer sequencer.
        self.independent_cursors = {edge.channel for edge in self.index.writes.values() if gate_known(edge) and
            (edge.dispatch or (not edge.site.get('co_cursors') and any(next_edge.body == edge.body
             and gate_known(next_edge) for next_edge in self.index.outgoing.get((edge.channel, edge.end), ()))))}
        self.guards = {}
        self.writers = defaultdict(list)
        self.effects = defaultdict(list)
        self.readers = defaultdict(list)
        self.possible_readers = defaultdict(list)
        self.handoff_consumers = defaultdict(list)
        self.selector_uses = defaultdict(set)
        self.dispatch_enables = defaultdict(set)
        self.protocols = {}
        successful = {(e.channel, e.start, e.site['source_id']):e for e in self.index.writes.values()
                      if e.site.get('source_id') and e.complete and not e.site.get('binding')}
        for edge in self.index.writes.values():
            gate = self.bound(edge.site, edge.channel, use_selector=True)
            gate = factor(substitute(gate, self.channels.get(edge.channel, edge.channel), edge.start))
            self.guards[edge.id] = gate
            full = gate_known(edge)
            prefix = edge.site.get('selector_enable') or edge.site.get('operating_guard')
            if prefix and not edge.site.get('binding'):
                enable = factor(self.bound(dict(edge.site, guard=prefix), edge.channel))
                if enable != TRUE:
                    self.dispatch_enables[edge.body, enable.key()].add(edge.id)
            deps = edge.site.get('dependencies', ())
            comparisons_only = bool(deps) and all(d['kind'] == 'scalar_relation' for d in deps)
            if full or comparisons_only:
                for test in set(contact_paths(gate)):
                    if full:
                        self.possible_readers[test].append(edge)
                    if edge.channel in self.independent_cursors:
                        self.handoff_consumers[test[0]].append(edge)
            if full and edge.site.get('selector_enable'):
                selector = self.bound(dict(edge.site, guard=edge.site['selector_enable']), edge.channel)
                for key, atom in required(selector).items():
                    if bool_test(atom) and gate.key() == selector.key():
                        self.selector_uses[edge.body, key].add(edge.start)
            for atom in required(gate).values():
                test = bool_test(atom)
                if test and gate_known(edge):
                    self.readers[test[0].casefold(), test[1]].append(edge)
        for key, candidate in discovery.candidates.items():
            for site in candidate.effects.values():
                gate = self.bound(site, key)
                command = site['kind']
                role = _command_role(command)[0]
                level = asserted(site)
                is_write = level is not None or role == 'signal_write' or command in ('move_write', 'expression_write', 'st_write', 'st_assignment', 'native_structured_st')
                target = site['target']
                if is_write:
                    role = 'signal_write'
                success = successful.get((key, site['step'], site.get('success_of')))
                after = ({'after_exit': success.id} if success and same_block(site, success.site)
                         and site['network'] == success.site['network'] else {})
                if is_write and fixed_path(target):
                    target = self.address(target, site)
                    self.writers[target.casefold()].append(dict(controller=candidate.name, step=site['step'],
                        operation=command, value=site.get('value', level), level=level, comment=site.get('comment', ''),
                        **({'wired_exits': site['wired_exits']} if site.get('wired_exits') else {}),
                        source=location(site), guard=gate.text(), guard_complete=bool(site.get('guard_complete')), **after))
                effect = dict(kind=command, role=role, target=target, guard=gate.text(), source=location(site), **after)
                if not is_write and command.casefold() in self.contracts.definitions:
                    bindings = self.contracts.request_bindings(site, lambda n: self.address(n, site))
                    if bindings:
                        effect.update(role='actuator_command', native_bindings=bindings)
                if is_write and (mapped := self.scan.input_addresses.get(target.casefold())) and OUTPUT_ADDRESS.search(mapped[1]):
                    declaration = symbol_reading(self, target, site)
                    label = re.sub(r'(?<=[a-z])(?=[A-Z])|_', ' ', target)
                    if DEVICE.search(label) and not INDICATOR.search(label):
                        effect.update(role='actuator_command', output=dict(symbol=target, address=mapped[1],
                                      declaration_line=mapped[2], label=declaration['text']))
                if is_write and level is True:
                    request = self.address(site['target'], site)
                    if drive := self.actuators.command(request):
                        effect.update(role='actuator_command', drive=drive, target=request)
                self.effects[key, site['step']].append((site, gate, effect))

        self.command_flow = CommandFlow()
        self.actuators.infer_port_candidates(self)
        if self.dialect == 'plcopen':
            self.retained.build(self._project, self)
            del self._project
            self.command_flow.build(self)
            verify_members(self, enabled_on_exit)
        self.releases.bind(self)
        self.external_tasks = ExternalTasks(self)
        self.retained.link_paths(self)
        self.feedback_writers = defaultdict(dict)
        def register(site, gate):
            source = location(site)
            key = (site['scope'], site.get('node'), site.get('offset'), repr(site.get('binding', ())))
            for name in self.contracts.possible_writes(site):
                if fixed_path(name):
                    address = self.address(name, site).casefold()
                    self.feedback_writers[address][key] = (source, gate, bool(site.get('guard_complete')))
        for site in self.contracts.program_sites:
            register(site, self.bound(site, ''))
        for items in self.effects.values():
            for site, gate, _ in items:
                register(site, gate)

    def set_symbols(self, globals_, units, timers):
        self.timers = timers
        self.globals = globals_
        self.units = units
        self.program_names = {name.casefold() for name, _ in units.values()}

    def operand_type(self, name, site):
        if self.dialect != 'plcopen':
            return self.scan.declared_operand(name)[1]
        scope = site.get('program') or site['scope']
        owner, locals_ = self.units.get(scope, (scope, ()))
        if name.casefold().startswith(owner.casefold() + '.'):
            local = name[len(owner) + 1:]
            if re.split(r'[.\[]', local, 1)[0].casefold() in locals_:
                name = local
        node, _ = self.plcopen_types.resolve(name, scope)
        return node.tag.rsplit('}', 1)[-1].upper() if node is not None else None

    def address(self, name, site):
        program = site.get('program') or site['scope'].split('::')[0]
        root = re.split(r'[.\[]', name, 1)[0].casefold()
        unit = self.scan.programs.get(program.casefold())
        if self.dialect == 'plcopen':
            owner, locals_ = self.units.get(program, (program.rsplit('::', 1)[-1], ()))
            if root in locals_:
                return owner + '.' + name
            if root in self.globals or root in self.program_names:
                return name
            return '.'.join([owner, *(c['instance'] for c in site.get('binding', ())), name])
        if self.dialect == 'smc2':
            return site['scope'] + '::' + name
        if (unit, root) in self.scan.declarations and unit is not None:
            return program + '.' + name
        if (None, root) in self.scan.declarations or root in self.scan.programs:
            return name
        # Unresolved locals cannot connect unrelated POUs or FB instances.
        prefix = '.'.join([program, *(c['instance'] for c in site.get('binding', ()))])
        return prefix + '.' + name

    def bound(self, site, controller, *, use_selector=False):
        channel = self.channels.get(controller, controller)
        selector = (site.get('selector') or '').casefold() if use_selector else ''
        def resolve(name):
            if name.casefold() in (selector, controller) and selector:
                return channel
            address = self.address(name, site)
            if address.casefold() == controller or name.casefold() == controller:
                return channel
            return address
        return bind(source_condition(site.get('guard') or '@unknown'), resolve)

    def targets(self, requests):
        starts = self.index.outgoing
        if not requests:
            return sorted(starts)
        selected = set()
        for request in requests:
            name, sep, raw = request.rpartition('=')
            value = integer(raw)
            if not sep or not name.strip() or value is None:
                raise ValueError(f'步序格式应为 完整变量=整数，收到 {request}')
            name = re.sub(r'\s+', '', name).casefold()
            exact = (name, value)
            matches = [key for key, edges in starts.items() if key[1] == value and
                       any(e.site.get('selector', '').casefold() == name for e in edges)]
            if exact in starts:
                selected.add(exact)
            elif len(matches) == 1:
                selected.add(matches[0])
            else:
                raise ValueError(f'找不到唯一的源码步序 {request}。匹配 {matches}')
        return sorted(selected)

    def trace_aliases(self):
        # The SMC2 adapter qualifies raw selectors by routine when declarations are unavailable.
        # Only an unambiguous concrete source selector may be matched to an unqualified export.
        owners = defaultdict(set)
        if self.dialect == 'smc2':
            for edge in self.index.writes.values():
                raw = edge.site.get('selector', '').casefold()
                if raw:
                    owners[raw].add(self.channels[edge.channel])
        result = defaultdict(set)
        for name, channels in owners.items():
            if len(channels) == 1:
                result[next(iter(channels))].add(name)
        return result

    def delivery_kinds(self, phase_plans=None, coverage=None, branch_semantics=None, process_facts=None, *, program_exits=None):
        """Compact source verdicts by complete starting label for a Trace workbook."""
        aliases = self.trace_aliases()
        result = {}
        for channel, step in self.targets(None):
            analysis = self.analyze(channel, step)
            report = analysis.report
            if program_exits is not None:
                for exit_ in analysis.exits:
                    program_exits[exit_.write.id] = exit_facts(self, exit_.write, exit_.report)
            if branch_semantics is not None and len(analysis.exits) > 1:
                branch_semantics.update(compare_exits(self, (channel, step), analysis))
            if phase_plans is not None:
                phase_plans.update((e['id'], e['phase_plan']) for e in report['exits'] if e.get('phase_plan'))
            if coverage is not None:
                for e in report['exits']:
                    coverage[e['id']] = coverage_record(self.channels[channel], step, e)
            signals = dict.fromkeys(signal for e in report['exits'] for signal in e['signals'])
            # Retain concrete write IDs for drill-down in the independent wait-steps report.
            if process_facts is not None:
                relay_tags = {name for signal in signals for name in operands(source_condition(signal))}
                process_facts[f'{channel}={step}'] = dict(
                    guards={e.write.id: e.condition.text() for e in analysis.exits},
                    effects=report['effects'], writers={n: ws for n, ws in report['signal_writers'].items()
                                                       if n in relay_tags and ws})
            record = dict(fact_schema=DUTY_SCHEMA, classification=report['classification'], duty=report['duty'], signals=list(signals),
                          exits=[e['id'] for e in report['exits']],
                          exit_kinds={e['id']: dict(classification=e['classification'], duty=e['duty'], reading=e.get('reading'), reasons=e['review_reasons'] + e.get('phase_plan', {}).get('review', []),
                                                   signals=e['signals'], **({'duty_evidence':e['duty_evidence']} if e.get('duty_evidence') else {}),
                                                   **({'structure':e['structure']} if e.get('structure') else {}), **({'decision':e['decision']} if e.get('decision') else {}))
                                      for e in report['exits']})
            for e in report['exits']:
                relation = e.get('write_competition')
                if relation and relation.get('necessary_release'):
                    record['exit_kinds'][e['id']].update(required_for_target=e['to'],
                        competing_targets=sorted({r['end'] for r in relation['rivals']}))
            if report.get('production_route'):
                record['production_route'] = report['production_route']
            result[f'{channel}={step}'] = record
            for alias in aliases.get(self.channels[channel], ()):
                if alias not in self.channels:
                    result[f'{alias}={step}'] = record
        return result

    def entry_checks(self, channel, step):
        entries = []
        for edge in self.index.incoming[channel, step]:
            gate = self.guards[edge.id]
            atoms = required(gate) if edge.complete else {}
            entries.append((atoms, dict(id=edge.id, from_step=edge.start, source=location(edge.site),
                                         guard=edge.site['guard'], complete=edge.complete,
                                         required_at_write=[a.text() for a in atoms.values()])))
        for site in self.index.entries.get((channel, step), ()):
            gate = self.bound(site, channel)
            atoms = required(gate) if site.get('guard_complete') else {}
            entries.append((atoms, dict(from_step=None, source=location(site), guard=site.get('guard',''),
                                       complete=bool(site.get('guard_complete')), required_at_write=[a.text() for a in atoms.values()])))
        common = set.intersection(*(set(a) for a, _ in entries)) if entries else set()
        return common, [r for _, r in entries]

    def downstream(self, edge, targets):
        frontier, seen = [edge.end], {edge.start}
        while frontier:
            current = frontier.pop()
            if current in seen:
                continue
            if current in targets:
                return True
            seen.add(current)
            frontier.extend(e.end for e in self.index.outgoing.get((edge.channel, current), ()) if gate_known(e))
        return False

    def handshake(self, edge, signal, level):
        """Find a grant/ack pair across distinct state machines, in either direction."""
        key = edge.id, signal.casefold(), level
        if key in self.protocols:
            return self.protocols[key]
        channel, tag = edge.channel, signal.casefold()
        writes = self.writers.get(tag, ())
        local = {w['step'] for w in writes if w['controller'].casefold() == channel and w['level'] is not level
                 and w['level'] is not None and w['guard_complete']}
        granting_steps = {p.start for p in self.index.incoming[channel, edge.start] if gate_known(p)} & local
        peers = set()
        for w in writes:
            peer, out_step = w['controller'].casefold(), w['step']
            if peer == channel or w['level'] is not level or not w['guard_complete']:
                continue
            peer_reads = [r for r in self.readers[tag, not level] if r.channel == peer]
            after_write = {e.end for e in self.index.outgoing.get((peer, out_step), ()) if gate_known(e)}
            # Consumer awaits a grant; producer next awaits its revocation.
            grant = any(r.start in after_write for r in peer_reads) and self.downstream(edge, local)
            # Producer just granted; consumer can revoke after reading the grant.
            ack = granting_steps and any(r.channel == peer and (r.start == out_step or self.downstream(r, {out_step}))
                                         for r in self.possible_readers[tag, not level])
            if grant or ack:
                peers.add(w['controller'])
        self.protocols[key] = sorted(peers)
        return self.protocols[key]

    def release_of_request(self, edge, name):
        """A request on the predecessor is read and cleared by another cursor."""
        key = name.casefold()
        writes = self.writers.get(key, ())
        entries = self.index.incoming[edge.channel, edge.start]
        if not entries or self.index.entries.get((edge.channel, edge.start)):
            return []
        setters = [w for w in writes if w['level'] is True and w['guard_complete']
                   and w['controller'].casefold() == edge.channel]
        if not all(p.guard_known and any(w['step'] == p.start and w['source']['scope'] == p.site['scope']
                   and implies_at(self.guards[p.id], source_condition(w['guard']), edge.channel, p.start)
                   for w in setters) for p in entries):
            return []
        if any(w['level'] is None for w in writes):
            return []
        overrides = []
        for w in writes:
            if w['level'] or w['controller'].casefold() != edge.channel:
                continue
            if (not w['guard_complete'] or w['step'] != edge.start or not same_block(w['source'], edge.site)
                    or position(w['source']) <= position(edge.site) or not self.releases.owns_coils(name, writes)):
                return []
            control = factor(substitute(source_condition(w['guard']), edge.channel, edge.start))
            enable = selector_enable(self, edge)
            button = without(control, {enable.key(), *required(enable)})
            if (button.kind != 'signal' or combine('and', enable, button).key() != control.key()
                    or not operator_bit(self, button.args[0], edge.site, r'\b(button|override|bypass)\d*\b|按钮|旁路', read_only=True)):
                return []
            overrides.append(dict(condition=button.text(), source=w['source']))
        if overrides and not all(any(s['step'] == p.start and same_block(s['source'], p.site)
                                     and position(s['source']) < position(p.site)
                                     and implies_at(self.guards[p.id], source_condition(s['guard']), edge.channel, p.start)
                                     for s in setters) for p in entries):
            return []
        readers = {r.channel for r in self.possible_readers[key, True]}
        return [dict(w, requests=[s for s in setters if s['step'] in {p.start for p in entries}],
                     **({'local_overrides': overrides} if overrides else {}))
                for w in writes if w['level'] is False and w['guard_complete']
                and w['controller'].casefold() != edge.channel and w['controller'].casefold() in readers]

    def analyze(self, channel, step):
        edges = self.index.outgoing[channel, step]
        common, entries = self.entry_checks(channel, step)
        effects = self.effects[channel, step]
        name = self.channels[channel]
        exits = []
        notes = set()
        signals = {}
        peers = set()
        routes = routing_decision(self, edges, effects, common)
        external = self.external_tasks.readings(edges, common)
        for edge in edges:
            gate = self.guards[edge.id]
            necessary = required(gate)
            operating = required(self.bound({**edge.site, 'guard': edge.site.get('operating_guard') or 'TRUE'}, channel))
            note = step_comment_text(edge.site.get('comment') or '', step, single_step=True)
            if note:
                notes.add(note)
            matched = []
            for site, control, data in effects:
                if site.get('wired_exits') and edge.site.get('source_id') not in site['wired_exits']:
                    continue
                if context(site) != context(edge.site):
                    continue
                drive = data.get('drive') or {}
                if 'feedback_exits' in drive and edge.id not in drive['feedback_exits']:
                    data = dict(data, drive=dict(drive, feedback=''))
                if compatible(combine('and', gate, control), name, step, check_remaining=True):
                    matched.append((site, control, data))
                    continue
                # A device may be requested only while incomplete. Its own Done
                # then enables the exit on a later scan of this same step.
                feedback = (data.get('drive') or {}).get('feedback')
                if not feedback or not same_block(site, edge.site):
                    continue
                done = Expr('signal', (feedback,))
                pending = negate(done).key()
                if done.key() in necessary and pending in required(control):
                    enable = without(factor(control), {pending})
                    if enabled_on_exit(edge, gate, site, enable):
                        matched.append((site, enable, dict(data, when_incomplete=True)))
            local_effects = [data for _, _, data in matched]
            has_action = any(e['role']=='actuator_command' for e in local_effects)
            has_unknown_call = any(e['role']=='source_call' for e in local_effects)
            roles = []
            contacts = set(contact_paths(gate))
            for atom in {a.key(): a for a in leaves(gate)}.values():
                test = bool_test(atom)
                at_entry = atom.key() in common
                producers = self.handshake(edge, *test) if test and not at_entry and (test[0].casefold(), test[1]) in contacts else []
                ack = (self.release_of_request(edge, test[0]) if test and not test[1] and not at_entry
                       and atom.key() in necessary else [])
                if test and self.retained.continuous_release(edge, *test):
                    producers, ack = [], []
                if ack:
                    producers = sorted(set(producers) | {w['controller'] for w in ack})
                exchange = (same_step_exchange(self, edge, atom) if test and not at_entry
                            and atom.key() in necessary else None)
                if exchange:
                    producers = sorted(set(producers) | {exchange['peer']})
                peer_ch = atom.args[0].casefold() if atom.kind == 'eq' else None
                peer_state = (self.channels.get(peer_ch) if atom.kind == 'eq' and peer_ch in self.independent_cursors and peer_ch != channel
                              and self.index.incoming.get((peer_ch, atom.args[1])) and not at_entry
                              and atom.key() not in operating else None)
                if peer_state:
                    peers.add(peer_state)
                peers.update(producers)
                roles.append(dict(condition=atom.text(), required=atom.key() in necessary,
                                  at_known_entry=at_entry, handshake_peers=producers, peer_step_controller=peer_state,
                                  ack_release=ack, **({'exchange': exchange} if exchange else {}),
                                  role=('entry_check' if at_entry else 'handshake' if producers else
                                        'peer_step' if peer_state else 'guard')))
                for var in operands(atom):
                    if var not in signals:
                        signals[var] = self.writers.get(var.casefold(), [])
            protocol = any(r['handshake_peers'] for r in roles)
            entry_contacts = {test for atom in necessary.values() if atom.key() in common
                              for test in contact_paths(atom)}
            timer_contacts = [name for name, level in contacts - entry_contacts
                              if level and name.endswith('.q') and name[:-2] in self.timers]
            timed = (any(d.get('kind') == 'timer_return' for d in edge.site.get('dependencies', ())) or
                     any(('signal', name) in necessary and
                         not any(zero_preset(t['preset']) for t in self.releases.timers.get(name, ()))
                         for name in timer_contacts))
            sync = len(edges) == 1 and any(r['peer_step_controller'] and r['required'] for r in roles)
            intentional = protocol or timed or sync
            if not gate_known(edge):
                status = 'review'
            elif has_action:
                # An unresolved or zero-time gate still prevents assigning the whole
                # remaining interval to a bound actuator.
                status = 'mixed' if intentional or timer_contacts else 'action'
            elif intentional and not has_unknown_call:
                status = 'wait'
            elif gate == TRUE:
                status = 'transition' if not has_unknown_call else 'review'
            else:
                status = 'review'
            review_reasons = []
            if not gate_known(edge):
                review_reasons.append('incomplete_guard')
            if has_unknown_call:
                review_reasons.append('unclassified_call')
            if edge.site.get('write_conflict'):
                review_reasons.append('competing_write')
            if status == 'review' and not review_reasons:
                review_reasons.append('wait_or_entry_check_undetermined')
            report = dict(id=edge.id, review_reasons=review_reasons, to=edge.end, source=location(edge.site), classification=status,
                          guard=edge.site['guard'], guard_complete=gate_known(edge),
                          competing_write=edge.site.get('write_conflict'), condition=wire_tree(gate),
                          other_entry_writes=[location(s) for s in self.index.entries.get((channel, edge.end), ())],
                          conditions=roles, compatible_effects=local_effects, comment=note,
                          evidence=[s for s,ok in [('peer_handshake',protocol),('peer_step',sync),('timer',timed),
                                    ('actuator_command',has_action)] if ok])
            if delays := timed_inputs(self, edge, roles):
                report['timed_inputs'] = delays
            if flows := self.retained.by_exit.get(edge.id):
                report['retained_signals'] = flows
            if has_action:
                facts, responsibility = command_facts(edge, gate, matched, enabled_on_exit)
                report['command_facts'] = facts
                report['command_required_on_exit'] = responsibility
            conflicts = write_conflicts(edge, matched) if has_action and self.dialect == 'plcopen' else []
            if conflicts:
                report['competing_stores'] = conflicts
            overwritten = [c for c in conflicts if c['relation'] == 'later_write'
                           and str(c['value']).upper() in ('FALSE', 'BOOL#FALSE')
                           and not any(d.get('drive') and d['target'].casefold() == c['request'].casefold()
                                       and same_block(s, edge.site) and position(s) > position(c['competing_source'])
                                       and s.get('guard_complete') and implies_at(gate, ctrl, channel, step)
                                       for s, ctrl, d in matched)]
            if overwritten:
                affected = {c['request'].casefold() for c in overwritten}
                retained_commands = [(s,c,d) for s,c,d in matched if d['target'].casefold() not in affected]
            else:
                retained_commands = matched
            plan = source_plan(self, edge, gate, report, retained_commands)
            if plan is not None:
                report['phase_plan'] = plan
                if plan['phases']:
                    report['classification'] = 'mixed' if any(p['kind']=='等待' for p in plan['phases']) else 'action'
                    report['review_reasons'] = [r for r in report['review_reasons']
                                                if r not in ('unclassified_call', 'wait_or_entry_check_undetermined')]
                    report['evidence'].append('source_bound_completion')
                    if hold := plan.get('process_hold'):
                        report['reading'] = dict(rule='maintained_operation', kind='动作', text=plan['phases'][0]['description'],
                            basis='本步持续驱动机构，本步就绪反馈使能工艺定时，下一步对同组请求换向',
                            timer=hold['timer'], release=hold['release'], successor=hold['successor'], source=plan['source'])
                        if note and plan['phases'][0]['description'] == action_text(note, f'{name}={step}'):
                            report['reading']['wording_refs'] = [dict(text=note, line=edge.site['source_line'], source='本写点网段')]
                        report['review_reasons'] = [r for r in report['review_reasons'] if r != 'incomplete_guard']
            structure, structural = structural_reading(self, edge, gate, effects, common)
            if structural and structural['rule'] == 'signal_handoff' and report['classification'] != 'wait':
                structural = publication_reading(self, edge, gate, effects, common) or structural
            if (structural and structural['rule'] in ('dispatch_only', 'signal_handoff', 'publish_permission', 'cursor_advance')
                    and report['classification'] == 'wait'):
                # An established peer/timer release carries stronger evidence than
                # the accounting convention for the local flag writes.
                structure['handoff'] = structural
                structural = None
            if structure:
                report['structure'] = structure
            if not report.get('phase_plan', {}).get('phases'):
                fact = (structural if structural and structural['rule'] == 'cursor_advance'
                        else outlet_reading(self, edge, gate, roles, effects, common, note, has_action))
                if not fact and report['classification'] == 'review' and not structural:
                    fact = (self.retained.acknowledgements.get(edge.id)
                            or publication_reading(self, edge, gate, effects, common))
                    if fact:
                        report['evidence'].append(fact['rule'])
                        if path := fact.get('handshake'):
                            peers.add(path['peer']['writer']['controller'])
                            for role in roles:
                                if role['condition'] == path['normal']:
                                    role.update(role='handshake', handshake_peers=[path['peer']['writer']['controller']])
                fact = fact or structural
                if fact:
                    report['reading'] = fact
                    report['classification'] = ('transition' if fact['rule'] in ('data_handoff', 'direct_transition', 'literal_destination', 'signal_handoff', 'publish_permission', 'dispatch_only', 'cursor_advance')
                                                else {'等待': 'wait', '动作': 'action', '其它': 'decision'}[fact['kind']])
                    report['review_reasons'] = [r for r in report['review_reasons'] if r != 'wait_or_entry_check_undetermined']
                    if fact['rule'] == 'data_handoff':
                        report['review_reasons'] = [r for r in report['review_reasons'] if r != 'unclassified_call']
                    if fact['rule'] in ('limit_inspection', 'timer_completion', 'mode_dispatch'):
                        report['review_reasons'] = [r for r in report['review_reasons'] if r != 'incomplete_guard']
            if edge.id in routes and not report.get('reading') and not intentional:
                report['decision'] = routes[edge.id]
                report['classification'] = 'decision'
                report['review_reasons'] = [r for r in report['review_reasons'] if r != 'wait_or_entry_check_undetermined']
            report['signals'] = [r['condition'] for r in roles if r['handshake_peers'] or r['peer_step_controller']]
            existing = report.get('reading', {})
            if (edge.id in external and not has_action and not has_unknown_call and not protocol and not sync
                    and not report.get('phase_plan', {}).get('phases') and (existing is structural or existing.get('rule') in (None, 'monitored_field_input'))
                    and edge.id not in routes):
                report['reading'] = external[edge.id]
                report['classification'] = 'action' if external[edge.id]['kind'] == '动作' else 'wait'
                report['review_reasons'] = [r for r in report['review_reasons'] if r != 'wait_or_entry_check_undetermined']
                if existing.get('rule') == 'monitored_field_input':
                    report['reading']['input_monitor'] = existing
                report['evidence'].append(external[edge.id]['rule'])
            fact = report.get('reading', {})
            for change in fact.get('changes', ()):
                report['signals'].append(change['required'])
                peers.update(w['controller'] for w in change['producers'])
            report['signals'].extend(t['signal'] for key in ('delays', 'blocks') for t in fact.get(key, ()))
            if fact.get('rule') in ('monitored_field_input', 'forwarded_permission'):
                field = fact['rule'] == 'monitored_field_input'
                tags = set(fact['inputs']) if field else {p['relay'] for p in fact['paths']}
                for role in roles:
                    test = bool_test(source_condition(role['condition']))
                    if role['role'] == 'guard' and test and test[0] in tags:
                        role['role'] = 'field_input' if field else 'forwarded_permission'
                report['signals'].append(fact['normal'] if field else fact['condition'])
                for path in fact.get('paths', ()):
                    peers.update(w['controller'] for w in path['grants'])
            if delayed := timed_release(report):
                confirmed = {p['signal'] for p in delayed['timed_inputs']}
                for role in roles:
                    if role['role'] == 'guard' and role['condition'] in confirmed:
                        role['role'] = 'timed_field_input'
                report.update(classification='wait', reading=delayed)
                report['evidence'].append(delayed['rule'])
                report['review_reasons'] = [r for r in report['review_reasons']
                                            if r != 'wait_or_entry_check_undetermined']
            retained = retained_reading(edge, report)
            if retained and retained['proven']:
                report.update(classification='wait', reading=retained)
                report['evidence'].append('retained_peer_release')
                report['review_reasons'] = [r for r in report['review_reasons']
                                            if r != 'wait_or_entry_check_undetermined']
            duty = exit_duty(report, f'{name}={step}', only_exit=len(edges) == 1)
            if duty.flow_default:
                resolved = source_responsibility(self, edge, gate, common, report)
                if resolved:
                    prior = duty
                    duty, report['duty_evidence'] = resolved
                    if duty.confirmed_wait:
                        report['classification'] = 'wait'
                    duty = duty.with_review(*(r for r in prior.review.split('。')
                                              if r != '门控在入步时是否已满足待核'))
                    report['evidence'].append(duty.rule)
                    report['review_reasons'] = [r for r in report['review_reasons'] if r != 'wait_or_entry_check_undetermined']
            candidates = [e['port_candidate'] for e in local_effects if e.get('port_candidate')]
            if candidates:
                report['port_candidates'] = candidates
                if not has_action and duty.flow_default and not (protocol or sync or timed):
                    duty = Duty('动作', '同型设备的互补端口存在重复的请求和回执关联', '暂定',
                                '需核实设备库实现及端口定义，未采用候选反馈划分阶段', rule='paired_ports')
            if overwritten:
                independent = [d for d in local_effects if d['role'] == 'actuator_command'
                               and d['target'].casefold() not in affected]
                reason = '本步存在先发令后复位的写入，设备读取时刻待核'
                if not independent:
                    duty = Duty('动作', '本步写入机构请求', '暂定', rule='overwritten_command')
                    report['classification'] = 'review'
                    report['command_required_on_exit'] = False
                duty = duty.with_review(reason)
                report['review_reasons'].append('command_overwritten')
            if any(p['method'] == 'inferred_member' for e in local_effects
                   for p in e.get('drive', {}).get('proof', ())):
                report['evidence'].append('inferred_member')
                duty = duty.with_review('命令成员由同型接口双向接线推断，库内实现不可见')
            if any(self.command_flow.incoming.get(c['target'].casefold())
                   for c in report.get('command_facts', {}).get('commands', ())):
                report['evidence'].append('shared_command_input')
                duty = duty.with_review('该机构请求同时存在步序写入和同步复制，实际生效来源待核')
            if duty.flow_default and 'wait_or_entry_check_undetermined' in report['review_reasons']:
                # A residual guard alone says nothing about its producer or whether it held up the step.
                reason = '写步条件的信号来源或本步操作职责待核'
                duty = replace(duty, review=duty.review.replace('门控在入步时是否已满足待核', reason))
                report['review_reasons'] = ['unresolved_duty_evidence' if r == 'wait_or_entry_check_undetermined'
                                            else r for r in report['review_reasons']]
            check = None
            if duty.flow_default and duty.level == '待核' and not report.get('reading'):
                check = record_check(self, edge, gate, effects, common)
                if check:
                    duty = replace(duty, basis=check['basis'], rule=check['rule'],
                                   review='正常生产时是否需等待状态变化待核')
                    report['evidence'].append(check['rule'])
            if duty.level in ('暂定', '待核'):
                duty = duty.with_review(*review_structure(structure))
            report['duty'] = asdict(duty)
            if relation := competition(self, edge, report):
                report['write_competition'] = relation
            # Source verdict is final before a heading is used to clarify wording.
            if fact.get('rule') == 'cursor_advance' and note:
                fact['original'] = note
            if plan and plan['phases']:
                display = bound_axis_reading(self, edge, note, plan)
            elif report['classification'] == 'transition' and gate == TRUE and not effects and fact.get('rule') != 'cursor_advance':
                display = direct_write_description(edge, note)
            else:
                display = structural_wording(self, edge, note, report.get('reading'))
            display = (drive_reading(edge, gate, matched, report['duty']) or display
                       or check or retained or pending_peer_reading(self, edge, gate, report))
            if overwritten:
                names = '、'.join(dict.fromkeys(c['request'] for c in overwritten))
                keep = drive_reading(edge, gate, retained_commands, report['duty'])
                prefix = keep['text'] + '。' if keep else ''
                display = dict(rule='command_overwritten', kind=duty.kind, text=f'{prefix}发出后复位 {names}，设备响应待核',
                               basis=reason, source=report['source'])
            if display:
                report['reading'] = display
            # Coverage by the union of enables does not identify which
            # individual call ran. Keep those calls in the source wording.
            commands = report.get('command_facts', {})
            cases = commands.get('activation_cases', {})
            collective_only = (cases.get('status') == 'local_only' and not cases['possible_without_command']
                               and all(c['required_at_write'] is False for c in commands['commands']))
            if (not report.get('reading') and not report.get('phase_plan', {}).get('phases')
                    and (report.get('command_required_on_exit') is False or collective_only)
                    and report['duty']['kind'] == '动作'):
                report['reading'] = conditional_commands(self, edge, local_effects)
            exits.append(Exit(edge, gate, report))
        unresolved = [*self.index.unresolved.get((channel, step), ()), *self.index.unresolved.get((channel, None), ())]
        production = production_route(self, exits) if not unresolved else None
        if not production and not unresolved and (resolved := complementary_bypass(self, exits)):
            outlet, proof = resolved
            fact = dict(kind='其它', basis='此支路与机构启动条件互补，只写入目标步号',
                        text=f'旁路本步机构动作，转步{outlet.write.end}', **proof)
            outlet.report.update(classification='decision', reading=fact, duty_evidence=proof,
                                 duty=asdict(Duty('其它', fact['basis'], rule=proof['rule'])))
            outlet.report['evidence'].append(proof['rule'])
            outlet.report['review_reasons'] = [r for r in outlet.report['review_reasons']
                                               if r not in ('wait_or_entry_check_undetermined', 'unresolved_duty_evidence')]
        if production:
            for outlet in exits:
                bypass = outlet.write.id == production['bypass']
                kind = '其它' if bypass else '动作'
                text = production['bypass_text'] if bypass else production['action_text']
                basis = '选项接通直接写入同一目标步号' if bypass else '选项断开时执行本步机构指令并核对完成反馈'
                outlet.report['reading'] = dict(rule='operator_bypass' if bypass else 'bound_production_action',
                    kind=kind, text=text, basis=basis, selector=production['selector'], source=outlet.report['source'])
                if bypass:
                    outlet.report.update(classification='decision', duty=asdict(Duty(kind, basis)))
                    outlet.report['review_reasons'] = [r for r in outlet.report['review_reasons']
                                                       if r != 'wait_or_entry_check_undetermined']
                else:
                    outlet.report['phase_plan']['phases'][0]['description'] = text
        classes = {e.report['classification'] for e in exits}
        if 'mixed' in classes:
            intent = 'mixed'
        elif 'wait' in classes:
            intent = 'wait' if classes <= {'wait','transition','decision'} else 'mixed'
        elif 'action' in classes:
            intent = 'action'
        elif 'decision' in classes and classes <= {'decision','transition'}:
            intent = 'decision'
        elif classes == {'transition'}:
            intent = 'transition'
        else:
            intent = 'review'
        reports = [e.report for e in exits]
        duty = (Duty('动作', production['basis'], '工时口径') if production
                else start_duty(reports, f'{name}={step}', bool(unresolved)))
        actuator = any('actuator_command' in e['evidence'] or e.get('phase_plan', {}).get('commands') or
                       (e.get('reading', {}).get('rule') == 'request_feedback' and e['duty']['kind'] == '动作')
                       for e in reports)
        return Step(name, step, exits, dict(channel=name, step=step, classification=intent, duty=asdict(duty),
            documented_wait_exits=[], design_evidence=[
                reason for reason, present in (('classified_wait_exit', bool(classes & {'wait','mixed'})),
                ('actuator_command', actuator))
                if present], comments=sorted(notes), entries=entries, exits=reports,
            effects=[e for _,_,e in effects], signal_writers=signals, peer_controllers=sorted(peers),
            unresolved_exits=unresolved, **({'production_route': production} if production else {})))
