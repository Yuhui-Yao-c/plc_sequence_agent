"""Associate PLCopen device requests with the command/status records of a typed FB call."""
from collections import defaultdict
from dataclasses import asdict, dataclass
import re

from plc_trace.analysis.actuator_models import compound_clamp, motion_wrapper, port_usage
from plc_trace.analysis.boundary_logic import FALSE, TRUE, combine
from plc_trace.analysis.fb_transport import bindings, interface
from plc_trace.analysis.controller_semantics import summarize
from plc_trace.analysis.library_contracts import LibraryContracts
from plc_trace.source.ir.structured import Lowering
from plc_trace.source.ir.program import CallSite, Program, first_line
from plc_trace.analysis.feedback_successor import implies_at
from plc_trace.analysis.branch_semantics import same_block
from plc_trace.analysis.wait_conditions import asserted, leaves, replace_atoms, required
from plc_trace.analysis.successor_graph import WireBody, pin, pins, tag, text
from plc_trace.capture.extract_step_variables import _executable_text
from plc_trace.capture.step_discovery import fixed_path, loop_may_write, _storage_region
from plc_trace.source.plcopen_trace_control import ERRORS, _bodies, _program, _scope
from plc_trace.source.source_expressions import required_atoms


# These are control interfaces, not word matches on a step, tag or description.
# New libraries can add a command contract without changing step or trace logic.
_FAMILIES = re.compile(r'cylinder|gripper|vacuum|axis|servo|motor', re.I)
_NON_DRIVE = re.compile(r'alarm|monitor|diagnos|display|simulat|status|parameter|recipe|sensor|emulat', re.I)
_PORT = re.compile(r'^(?:(\w+?)_)?(in|out|input|output|inputs|outputs)$', re.I)
_CALL = re.compile(r'(?<![\w.])([^\W\d]\w*)\s*[\[(]')
_OPERATIONS = {
    'axis': {'location_auto': ('定位至{index}号位', 'PosDone', True),
             'stop_auto': ('停止', '', False), 'jog_auto': ('执行{index}号点动指令', '', True),
             'home_auto': ('回原点', '', False)},
    'motor': {'startright': ('正转', '', False), 'startleft': ('反转', '', False),
              'stop_auto': ('停止', '', False)},
    'clamp': {'clamp_auto_r': ('发出夹爪R向指令', 'Clamp_XR', False), 'clamp_auto_v': ('发出夹爪V向指令', 'Clamp_XV', False),
              'press_auto_r': ('发出压紧机构R向指令', '', False), 'press_auto_v': ('发出压紧机构V向指令', '', False)},
    'valve': {'auto_r': ('执行R向指令', 'XR', False), 'auto_v': ('执行V向指令', 'XV', False)},
}


def family(type_name):
    match = _FAMILIES.search(type_name)
    if not match or _NON_DRIVE.search(type_name):
        return None
    if not re.search(r'ctrl?|control|drive|actuat', type_name, re.I):
        return None
    token = match[0].lower()
    return 'axis' if token in ('axis', 'servo') else 'motor' if token == 'motor' else 'valve'


@dataclass(frozen=True)
class Binding:
    instance: str
    type: str
    family: str
    inputs: str
    outputs: str
    label: str
    scope: str
    line: int
    enable: str
    input_formal: str
    output_formal: str
    st_line: int = 0
    command_member: str = ''
    feedback_member: str = ''
    definition_line: int = 0
    bus_input: str = ''
    bus_output: str = ''


def declaration_label(variable):
    doc = variable.find('{*}documentation')
    label = ' '.join(text(doc).split()) if doc is not None else ''
    label = re.sub(r'^(?:[A-Z]+\d+[ _-]+)', '', label)
    label = re.split(r'(?:\s|_)+(?:正转|反转|上升|下降|[XY]\d{4,}).*$|[XY]\d{5,}.*$', label)[0].strip(' _')
    label = re.sub(r'(电机|马达)启动$', r'\1', label)
    return label if 1 < len(label) <= 36 and re.search(r'[\u4e00-\u9fff]', label) else ''


def timer_keys(timers, guard):
    """Required positive Q outputs, identified by their actual node within this body."""
    names = {f"@wired_output({t['instance']}#{t['node']}.Q)".casefold() for t in timers}
    names |= {f'@condition({name})' for name in names}
    return {key for key, atom in required_atoms(guard, {'opaque_cmp'}).items() if atom.args[0].casefold() in names}


def enabled_on_exit(edge, gate, site, control):
    """A shared timer contact may gate the request and its later completion in one network."""
    if edge.site.get('write_conflict'):
        return False
    if not site.get('guard_complete'):
        if not same_block(site, edge.site):
            return False
        timers = edge.site.get('exit_timers', ())
        shared = timer_keys(timers, gate) & timer_keys(timers, control)
        if not shared or any(a.kind == 'opaque_cmp' and a.key() not in shared for a in leaves(control)):
            return False
        # The exit requires these very same outputs. Only in this implication
        # may they be assumed true, without attributing an actual duration.
        values = dict.fromkeys(shared, True)
        gate, control = replace_atoms(gate, values), replace_atoms(control, values)
    elif not edge.guard_known:
        if not same_block(site, edge.site):
            return False
        gate = combine('and', *required(gate).values())
    return implies_at(gate, control, edge.channel, edge.start)


class ActuatorInterfaces:
    def __init__(self):
        self.inputs = defaultdict(list)
        self.outputs = defaultdict(set)
        self.instances = defaultdict(set)
        self.models = {}
        self.libraries = LibraryContracts()
        self.contract_proofs = {}
        self.contract_members = {}
        self.inferred_members = {}
        self.local_ports = {}
        self.compound = set()
        self.program = Program()
        self.routes = {}
        self.bound_routes = defaultdict(list)

    def read(self, root, types, address):
        self.program.load(root)
        self.libraries.load(root, types)
        for name, units in types.block_types.items():
            if len(units) != 1:
                continue
            unit, = units
            routes, issues = summarize(unit, types)
            for line, issue in issues:
                self.program.issue(_scope(unit), line, issue)
            if routes:
                self.routes[name] = routes
                self.program.definitions[name] = [asdict(route) for route in routes]
        self.models = {name:model for name, units in types.block_types.items() if len(units) == 1
                       and (model := motion_wrapper(units[0], types))}
        self.compound = {name for name, units in types.block_types.items()
                         if len(units) == 1 and not _NON_DRIVE.search(name) and compound_clamp(units[0])}
        self.local_ports = {name:port_usage(units[0]) for name, units in types.block_types.items()
                            if len(units) == 1 and (name in self.routes or name in self.compound or family(name))}
        for unit in root.iter('{*}pou', '{*}action', '{*}method'):
            scope = _scope(unit)
            program = _program(unit, scope)
            # A template with unbound formal parameters is not a concrete instance.
            if any(p.get('pouType', '').lower() in ('functionblock', 'function')
                   for p in (unit, *unit.iterancestors())):
                continue
            for body in _bodies(unit):
                if tag(body) == 'ST':
                    node = next(iter(body), body)
                    self._st(''.join(node.itertext()), first_line(node), TRUE, scope, program, types, address)
                else:
                    wire = WireBody(body)
                    for node in body.findall('{*}block'):
                        instance, kind = node.get('instanceName', ''), node.get('typeName', '')
                        inline = node.findall('.//{*}STCode') if kind.upper() == 'EXECUTE' else []
                        if (not inline and not (instance and (self.recognized(kind)))) or wire.duplicate_ids:
                            continue
                        try:
                            enabled = wire.cp(pin(node, 'inputVariables', 'EN'), TRUE)
                        except ERRORS:
                            continue
                        if enabled == FALSE:
                            continue
                        if inline:
                            for fragment in inline:
                                self._st(fragment.text or '', first_line(fragment), enabled, scope, program, types, address)
                            continue
                        args, bad = bindings(node, wire)
                        if not bad:
                            modes = {}
                            for group, mode in (('inputVariables', ':='), ('outputVariables', '=>'), ('inOutVariables', 'inout')):
                                for p in pins(node, group):
                                    name = p.get('formalParameter','').casefold()
                                    if name in args:
                                        modes[name] = mode if name not in modes else 'ambiguous'
                            self._bind(instance, kind, args, scope, program, node.sourceline, enabled.text(),
                                       types, address, modes=modes)

    def recognized(self, kind):
        key = kind.casefold()
        return (key in self.routes or key in self.models or key in self.compound
                or key in self.libraries.by_type or family(kind))

    def _st(self, source, line, outer, scope, program, types, address):
        code = ''.join(_executable_text(source, keep_positions=True))
        # Filter on declarations only. A call through an array has no
        # derived name on the array node itself.
        local = types.locals.get(program, {})
        def relevant(root):
            decl = local.get(root, types.globals.get(root, ()))
            if len(decl) != 1:
                return False
            if tag(decl[0]) == 'array':
                return any(self.recognized(n.get('name','')) for n in decl[0].iter('{*}derived'))
            return self.recognized(decl[0].get('name', ''))
        if not any(relevant(m[1].casefold()) for m in _CALL.finditer(code)):
            return
        lower = Lowering()
        for op in lower.read(code, line, outer):
            if op.arguments is None:
                continue
            name = op.target.casefold()
            base = name.partition('[')[0]
            declarations = local.get(base, types.globals.get(base, ()))
            if len(declarations) != 1 or not relevant(base):
                continue
            decl = declarations[0]
            if '[' in name:
                decl, _ = types.resolve(name, program)
                if decl is None:
                    self.program.issue(scope, op.line, 'unresolved_instance_index')
                    continue
            kind = decl.get('name','')
            if not self.recognized(kind):
                continue
            params = op.ports()
            if params is None:
                self.program.issue(scope, op.line, 'unknown_call_signature')
                continue
            if kind.casefold() in self.libraries.by_type:
                self._bind(op.target, kind, {k:v for k,(_,v) in params.items()}, scope, program,
                           op.line, op.guard.text(), types, address, st_line=1+op.line-line, indices=op.loops,
                           modes={k:mode for k,(mode,_) in params.items()})
                continue
            model = self.models.get(kind.casefold())
            formals = types.block_types.get(kind.casefold(), ())
            ports = interface(formals[0]) if len(formals) == 1 else {}
            for key,(mode, value) in params.items():
                port = _PORT.fullmatch(key)
                direction = ports.get(key, {}).get('direction')
                input_only = (direction == 'inputVars' or
                              (direction == 'inOutVars' and kind.casefold() in self.routes) or
                              (not direction and port and port[2].casefold().startswith('in')) or
                              (model and key == model[0]))
                if (mode == '=>' and input_only) or (mode == ':=' and direction == 'outputVars'):
                    self.program.issue(scope, op.line, 'inverted_formal')
                    break
            else:
                self._bind(op.target, kind, {k:v for k,(_,v) in params.items()}, scope, program,
                           op.line, op.guard.text(), types, address, st_line=1+op.line-line, indices=op.loops)
        for pos, issue in lower.issues:
            self.program.issue(scope, pos, issue)

    def _bind(self, instance, kind, args, scope, program, line, enable, types, address, *, st_line=0, indices=(), modes=None):
        declarations = types.locals.get(program, {}).get(instance.casefold(), types.globals.get(instance.casefold(), ()))
        if '[' in instance:
            resolved, _ = types.resolve(instance, program)
            if resolved is None or resolved.get('name','').casefold() != kind.casefold():
                self.program.issue(scope, line, 'unresolved_instance_type')
                return
        elif declarations and (len(declarations) != 1 or declarations[0].get('name', '').casefold() != kind.casefold()):
            return
        local = types.block_types.get(kind.casefold(), ())
        if len(local) > 1 or any(args.get(pin, '').upper() in ('FALSE', 'BOOL#FALSE', '0') for pin in ('enable', 'en')):
            return
        call = CallSite(instance, kind, program, scope, line, enable, indices)
        self.program.calls.add(call)
        banks = defaultdict(dict)
        for formal, value in args.items():
            port = _PORT.fullmatch(formal)
            if port and fixed_path(value) and (port[1] or '').casefold() not in ('h', 'hmi', 'sim'):
                direction = 'input' if port[2].casefold().startswith('in') else 'output'
                banks[(port[1] or '').casefold()].setdefault(direction, []).append((formal, value))
        model = self.models.get(kind.casefold())
        if model:
            source, sink = (args.get(p, '') for p in model[:2])
            if not fixed_path(source) or not fixed_path(sink):
                return
            banks = {'': {'input': [(model[0], source)], 'output': [(model[1], sink)]}}
        category = family(kind)
        contract = None
        if kind.casefold() in self.libraries.by_type:
            profile = self.libraries.match(kind, instance, scope, line, args, modes or {},
                                           bool(declarations) or '[' in instance)
            if not profile:
                self.program.issue(scope, line, self.libraries.audit[-1]['status'])
                return
            spec, src, dst, contract = profile
            category = spec['family']
            if not fixed_path(args.get(src,'')) or not fixed_path(args.get(dst,'')):
                self.program.issue(scope, line, 'unresolved_actual_port')
                return
            banks = {'': {'input': [(src, args[src])], 'output': [(dst, args[dst])]}}
        if kind.casefold() in self.compound:
            category = 'clamp'
        routes = self.routes.get(kind.casefold(), ())
        bus_input, bus_output = '', ''
        if category == 'clamp':
            banks = {'': banks.get('', {})}
        if any(r.method == 'indexed_bus' for r in routes):
            bus_input, bus_output = args.get('eip_input', ''), args.get('eip_output', '')
            if not (fixed_path(bus_input) and fixed_path(bus_output) and bus_input.casefold() != bus_output.casefold()):
                return
        site = dict(scope=scope, program=program)
        if routes:
            banks = {}
            for r in routes:
                i, o = (x.partition('.')[0].casefold() for x in (r.request, r.feedback))
                if not fixed_path(args.get(i,'')) or not fixed_path(args.get(o,'')):
                    continue
                if r.method == 'ld_interlocked_outputs':
                    if modes is not None and (modes.get(i) not in (':=', 'inout') or modes.get(o) != '=>'):
                        continue
                    if any(loop_may_write(args[k], {_storage_region(raw)}) for k in (i, o)
                           for other, raw in args.items() if k != other and fixed_path(raw)):
                        self.program.issue(scope, line, 'aliased_controller_port')
                        continue
                banks[i,o] = {'input':[(i,args[i])], 'output':[(o,args[o])]}
            if not banks:
                self.program.issue(scope, line, 'unresolved_actual_port')
        for pair in banks.values():
            if len(pair.get('input', [])) != 1 or len(pair.get('output', [])) != 1:
                continue
            input_formal, raw_in = pair['input'][0]
            output_formal, raw_out = pair['output'][0]
            if not all(types.valid_actual(raw, program) for raw in (raw_in, raw_out)):
                self.program.issue(scope, line, 'invalid_actual_index')
                continue
            inputs, outputs = address(raw_in, site), address(raw_out, site)
            if inputs.casefold() == outputs.casefold() and (not routes or input_formal != output_formal):
                continue
            owner = raw_in.rpartition('.')[0]
            _, decls = types.resolve(owner, program) if owner else (None, [])
            label = declaration_label(decls[-1][1]) if decls and decls[-1][0] == owner.count('.') else ''
            if routes:
                category = 'controller'
            binding = Binding(instance=address(instance, site), type=kind, family=category or 'axis',
                              inputs=inputs, outputs=outputs, label=label or owner or instance,
                              scope=scope, line=line, enable=enable, st_line=st_line,
                              input_formal=input_formal, output_formal=output_formal, bus_input=bus_input, bus_output=bus_output,
                              command_member=model[2] if model else '', feedback_member=model[3] if model else '',
                              definition_line=model[4] if model else local[0].sourceline if local else 0)
            for route in routes:
                if (route.request.partition('.')[0].casefold(), route.feedback.partition('.')[0].casefold()) != (input_formal,output_formal):
                    continue
                terminals = []
                for path in route.terminals:
                    formal, suffix = re.match(r'^(\w+)(.*)$', path).groups()
                    actual = args.get(formal.casefold(), '')
                    if fixed_path(actual) and types.valid_actual(actual, program):
                        terminals.append(address(actual+suffix, site))
                if route.method == 'indexed_bus' and len(terminals) != 2:
                    self.program.issue(scope, line, 'unresolved_bus_terminals')
                    continue
                mapping = ()
                if route.method == 'mapped_pair':
                    if len(terminals) == 2:
                        mapping = self.program.physical_pair(*terminals)
                    if not mapping:
                        self.program.issue(scope, line, 'missing_io_direction_pair')
                        continue
                self.bound_routes[binding].append((route, dict(
                    method=route.method, source_lines=route.lines, terminal_paths=terminals,
                    controller=kind, call_line=line, call_guard=enable, scope=scope,
                    request_formal=route.request, feedback_formal=route.feedback,
                    mapping_lines=mapping, primitive=route.instance, indices=call.indices,
                    program=program, task=self.program.schedule(program), slots=route.slots)))
            if contract:
                self.contract_proofs[binding] = contract
                self.contract_members[binding] = {m['member'].casefold():(m['operation'], m['feedback'], False)
                                                  for m in spec['commands']}
            self.inputs[inputs.casefold()].append(binding)
            self.outputs[outputs.casefold()].add((binding.instance.casefold(), inputs.casefold()))
            self.instances[binding.instance.casefold()].add((inputs.casefold(), outputs.casefold()))

    def infer_port_candidates(self, index):
        """Find repeated request/response pairs at an opaque control boundary.

        A candidate never creates a device command, a completion or a timing
        boundary. Keep the template, formal pair and operation distinct. Both
        conflicting directions and independent writers defeat a pairing.
        """
        records = defaultdict(list)
        families = defaultdict(set)
        for state, items in index.effects.items():
            for site, gate, effect in items:
                if asserted(site) is not True or not site.get('guard_complete'):
                    continue
                owner, _, field = effect['target'].casefold().rpartition('.')
                bindings = self.inputs.get(owner, ())
                if len(bindings) != 1:
                    continue
                binding, = bindings
                if ((binding.family not in _OPERATIONS and binding not in self.contract_members) or binding.command_member or
                        len(self.outputs[binding.outputs.casefold()]) != 1 or
                        len(self.instances[binding.instance.casefold()]) != 1):
                    continue
                # Only complementary scalar command banks with a feedback
                # contract. Do not infer fields for a generic status record.
                members = self.contract_members.get(binding) or _OPERATIONS[binding.family]
                contract = {k:v[1].casefold() for k,v in members.items()
                            if v[1] and not v[2]}
                if len(set(contract.values())) != 2:
                    continue
                group = (binding.type.casefold(), binding.input_formal, binding.output_formal,
                         binding.family, site['kind'])
                if effect.get('drive'):
                    if field in contract:
                        families[group].add(contract[field])
                    continue
                if field in contract or not field.isidentifier():
                    continue
                usage = self.local_ports.get(binding.type.casefold())
                if usage and (binding.input_formal, field) not in usage[0]:
                    continue
                hits = set()
                for edge in index.index.outgoing[state]:
                    control = index.guards[edge.id]
                    if (edge.complete and site.get('scope') == edge.site.get('scope') and
                            enabled_on_exit(edge, control, site, gate)):
                        for atom in required(control).values():
                            if atom.kind != 'signal':
                                continue
                            prefix, _, member = atom.args[0].casefold().rpartition('.')
                            if prefix == binding.outputs.casefold() and member in contract.values():
                                hits.add(member)
                records[group, field].append((effect, binding, hits))
        proposals = defaultdict(list)
        for (group, field), entries in records.items():
            replies = set().union(*(hits for _,_,hits in entries))
            owners = {b.instance for _,b,hits in entries if hits}
            if len(replies) != 1 or len(owners) < 2 or replies & families[group] or not families[group]:
                continue
            reply, = replies
            proposals[group, reply].append((field, entries, owners))
        for (_, reply), options in proposals.items():
            if len(options) != 1:
                continue
            _, entries, owners = options[0]
            for effect, binding, hits in entries:
                effect['port_candidate'] = dict(instance=binding.instance, type=binding.type,
                    call_line=binding.line, request=effect['target'], possible_reply=binding.outputs+'.'+reply,
                    support_instances=len(owners), same_site=reply in hits,
                    reason='repeated_complementary_port', requires='verify_library_interface')

    def command(self, target):
        if not self.inputs:
            return None
        # Ignore dots inside an index when finding the owning record port.
        path = re.fullmatch(r'(.+)\.(\w+)(?:\[([\w.]+)\])?', target)
        if not path or not fixed_path(path[1]):
            return None
        bank, field, slot = path.groups()
        options = self.inputs.get(bank.casefold(), ())
        if len(options) != 1:
            return None
        binding, = options
        if len(self.outputs[binding.outputs.casefold()]) != 1 or len(self.instances[binding.instance.casefold()]) != 1:
            return None
        category = binding.family
        inferred = self.inferred_members.get((binding, field.casefold()))
        if category == 'controller':
            routes = self.bound_routes.get(binding, ())
            dynamic = slot and not slot.isdecimal() and fixed_path(slot)
            matches = [(r, proof) for r,proof in routes if r.accepts(field, slot) or
                       (dynamic and r.method in ('indexed_motion', 'indexed_bus') and
                        r.request.partition('.')[2].casefold() == field.casefold())]
            if matches:
                answers = {r.feedback.casefold() for r,_ in matches}
                if len(answers) != 1:
                    self.program.issue(binding.scope, binding.line, 'ambiguous_feedback')
                    return None
                route = matches[0][0]
                feedback = binding.outputs + '.' + route.feedback.partition('.')[2] + (f'[{slot}]' if slot else '')
                if route.method == 'ld_interlocked_outputs':
                    operation = f'执行 {route.terminals[0].partition(".")[2]} 方向指令'
                else:
                    operation = {'indexed_motion':f'定位至{slot}号位', 'motion_pins':'执行定位',
                                 'indexed_bus':f'请求定位至{slot}号位',
                                 'mapped_pair':f'执行{slot}号位指令', 'opposed_outputs':f'换向至 {feedback} 对应位置'}[route.method]
                if dynamic:
                    feedback, operation = '', f'定位至参数 {slot} 指定的位置'
                return dict(binding=asdict(binding), request=target, feedback=feedback,
                            operation=operation, text=binding.label + operation, proof=[p for _,p in matches])
            # A motion controller may expose additional library actions.
            # A missing/ambiguous/out-of-range primary route must never fall
            # through to a weaker name-based binding.
            if not any(r.method == 'indexed_motion' for r,_ in routes) or any(
                    r.request.partition('.')[2].casefold() == field.casefold() for r,_ in routes):
                return None
            category = 'axis'
            # Only extra commands with no slot-bound completion contract.
            if _OPERATIONS[category].get(field.casefold(), ('', 'unknown'))[1]:
                return None
        if binding.command_member:
            if slot is not None or binding.command_member.casefold() != field.casefold():
                return None
            operation = '执行定位'
            feedback = binding.outputs + '.' + binding.feedback_member
        else:
            members = self.contract_members.get(binding) or _OPERATIONS[category]
            contract = inferred[0] if inferred else members.get(field.casefold())
            if not contract or contract[2] != (slot is not None):
                return None
            phrase, reply, indexed = contract
            usage = self.local_ports.get(binding.type.casefold())
            if usage is not None:
                reads, writes = usage
                if (binding.input_formal, field.casefold()) not in reads:
                    return None
                if (binding.output_formal, reply.casefold()) not in writes:
                    reply = ''
            if slot and not slot.isdecimal():
                if not fixed_path(slot):
                    return None
                operation = phrase.replace('{index}号位', '参数 {index} 指定的位置').format(index=slot)
                # The parameter may change between scans. The device is known,
                # but the selected feedback cell is not a stable timing boundary.
                reply = ''
            else:
                operation = phrase.format(index=slot)
            feedback = binding.outputs + '.' + reply + (f'[{slot}]' if indexed else '') if reply else ''
        origin = 'wired_motion' if binding.command_member else 'library_contract'
        proof = self.contract_proofs.get(binding) or dict(method=origin, source_lines=[binding.line],
                                                          definition_line=binding.definition_line)
        if inferred:
            proof = inferred[1]
        return dict(binding=asdict(binding), request=target, feedback=feedback,
                    operation=operation, text=binding.label + operation, proof=[proof])
