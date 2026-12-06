"""Associate PLCopen device requests with the command/status records of a typed FB call."""
from collections import defaultdict
from dataclasses import asdict, dataclass
import re

from plc_trace.analysis.actuator_models import compound_clamp, indexed_bus_motion, motion_wrapper, port_usage
from plc_trace.analysis.boundary_logic import FALSE, TRUE, combine
from plc_trace.analysis.fb_transport import bindings
from plc_trace.analysis.feedback_successor import implies_at
from plc_trace.analysis.branch_semantics import same_block
from plc_trace.analysis.wait_conditions import leaves, replace_atoms, required
from plc_trace.analysis.successor_graph import STParser, WireBody, pin, tag, text
from plc_trace.capture.extract_step_variables import _executable_text
from plc_trace.capture.step_discovery import fixed_path
from plc_trace.source.plcopen_trace_control import ERRORS, _bodies, _program, _scope
from plc_trace.source.source_expressions import call_arguments, required_atoms, source_condition


# These are control interfaces, not word matches on a step, tag or description.
# New libraries can add a command contract without changing step or trace logic.
_FAMILIES = re.compile(r'cylinder|gripper|vacuum|axis|servo|motor', re.I)
_NON_DRIVE = re.compile(r'alarm|monitor|diagnos|display|simulat|status|parameter|recipe|sensor|emulat', re.I)
_PORT = re.compile(r'^(?:(\w+?)_)?(in|out|input|output|inputs|outputs)$', re.I)
_CALL = re.compile(r'(?<![\w.])([^\W\d]\w*)\s*\(')
_OPERATIONS = {
    'axis': {'location_auto': ('定位至{index}号位', 'PosDone', True),
             'stop_auto': ('停止', '', False), 'jog_auto': ('执行{index}号点动指令', '', True),
             'home_auto': ('回原点', '', False)},
    'motor': {'startright': ('正转', '', False), 'startleft': ('反转', '', False),
              'stop_auto': ('停止', '', False)},
    'bus_motion': {'topos': ('请求定位至{index}号位', 'PosDone', True)},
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
        self.local_ports = {}
        self.compound = set()
        self.bus_motion = set()

    def read(self, root, types, address):
        self.models = {name:model for name, units in types.block_types.items() if len(units) == 1
                       and (model := motion_wrapper(units[0], types))}
        self.compound = {name for name, units in types.block_types.items()
                         if len(units) == 1 and not _NON_DRIVE.search(name) and compound_clamp(units[0])}
        self.bus_motion = {name for name, units in types.block_types.items() if len(units) == 1
                       and not _NON_DRIVE.search(name) and indexed_bus_motion(units[0])}
        self.local_ports = {name:port_usage(units[0]) for name, units in types.block_types.items()
                            if len(units) == 1 and (name in self.compound or name in self.bus_motion or family(name))}
        for unit in root.iter('{*}pou', '{*}action', '{*}method'):
            scope = _scope(unit)
            program = _program(unit, scope)
            # A template with unbound formal parameters is not a concrete instance.
            if any(p.get('pouType', '').lower() in ('functionblock', 'function')
                   for p in (unit, *unit.iterancestors())):
                continue
            for body in _bodies(unit):
                if tag(body) == 'ST':
                    self._st(text(body), body.sourceline, TRUE, scope, program, types, address)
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
                                self._st(fragment.text or '', node.sourceline, enabled, scope, program, types, address)
                            continue
                        args, bad = bindings(node, wire)
                        if not bad:
                            self._bind(instance, kind, args, scope, program, node.sourceline, enabled.text(), types, address)

    def recognized(self, kind):
        return kind.casefold() in self.models or kind.casefold() in self.compound or kind.casefold() in self.bus_motion or family(kind)

    def _st(self, source, line, outer, scope, program, types, address):
        code = ''.join(_executable_text(source, keep_positions=True))
        if re.search(r'\b(?:RETURN|EXIT|JMP)\b', code, re.I):
            return
        matches = []
        for match in _CALL.finditer(code):
            name = match[1].casefold()
            decls = types.locals.get(program, {}).get(name, types.globals.get(name, ()))
            kind = decls[0].get('name', '') if len(decls) == 1 else ''
            if self.recognized(kind):
                matches.append((match, kind))
        if not matches:
            return
        parser = STParser(code, condition_parser=source_condition, strict=False, retain_source=True)
        try:
            parser.seq()
        except ERRORS:
            pass  # Only calls for which the parser actually recorded a guard qualify.
        for match, kind in matches:
            enabled = parser.call_guards.get(match.start())
            if enabled is None or enabled == FALSE:
                continue
            args = {}
            for arg in call_arguments(code, match.end()):
                formal = re.fullmatch(r'\s*(\w+)\s*(:=|=>)\s*(.*?)\s*', arg, re.S)
                if not formal or formal[1].casefold() in args:
                    break
                port = _PORT.fullmatch(formal[1])
                model = self.models.get(kind.casefold())
                if formal[2] == '=>' and ((port and port[2].casefold().startswith('in'))
                                         or (model and formal[1].casefold() == model[0])):
                    break
                args[formal[1].casefold()] = formal[3].strip()
            else:
                self._bind(match[1], kind, args, scope, program, line, combine('and', outer, enabled).text(),
                           types, address, st_line=1+code.count('\n', 0, match.start()))

    def _bind(self, instance, kind, args, scope, program, line, enable, types, address, *, st_line=0):
        declarations = types.locals.get(program, {}).get(instance.casefold(), types.globals.get(instance.casefold(), ()))
        if declarations and (len(declarations) != 1 or declarations[0].get('name', '').casefold() != kind.casefold()):
            return
        local = types.block_types.get(kind.casefold(), ())
        if len(local) > 1 or any(args.get(pin, '').upper() in ('FALSE', 'BOOL#FALSE', '0') for pin in ('enable', 'en')):
            return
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
        if kind.casefold() in self.compound:
            category = 'clamp'
        elif kind.casefold() in self.bus_motion:
            category = 'bus_motion'
        bus_input, bus_output = '', ''
        if category in ('clamp', 'bus_motion'):
            banks = {'': banks.get('', {})}
        if category == 'bus_motion':
            bus_input, bus_output = args.get('eip_input', ''), args.get('eip_output', '')
            if not (fixed_path(bus_input) and fixed_path(bus_output) and bus_input.casefold() != bus_output.casefold()):
                return
        site = dict(scope=scope, program=program)
        for pair in banks.values():
            if len(pair.get('input', [])) != 1 or len(pair.get('output', [])) != 1:
                continue
            input_formal, raw_in = pair['input'][0]
            output_formal, raw_out = pair['output'][0]
            inputs, outputs = address(raw_in, site), address(raw_out, site)
            if inputs.casefold() == outputs.casefold():
                continue
            owner = raw_in.rpartition('.')[0]
            _, decls = types.resolve(owner, program) if owner else (None, [])
            label = declaration_label(decls[-1][1]) if decls and decls[-1][0] == owner.count('.') else ''
            binding = Binding(instance=address(instance, site), type=kind, family=category or 'axis',
                              inputs=inputs, outputs=outputs, label=label or owner or instance,
                              scope=scope, line=line, enable=enable, st_line=st_line,
                              input_formal=input_formal, output_formal=output_formal, bus_input=bus_input, bus_output=bus_output,
                              command_member=model[2] if model else '', feedback_member=model[3] if model else '',
                              definition_line=model[4] if model else local[0].sourceline if local else 0)
            self.inputs[inputs.casefold()].append(binding)
            self.outputs[outputs.casefold()].add((binding.instance.casefold(), inputs.casefold()))
            self.instances[binding.instance.casefold()].add((inputs.casefold(), outputs.casefold()))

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
        if binding.command_member:
            if slot is not None or binding.command_member.casefold() != field.casefold():
                return None
            operation = '执行定位'
            feedback = binding.outputs + '.' + binding.feedback_member
        else:
            contract = _OPERATIONS[binding.family].get(field.casefold())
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
        return dict(binding=asdict(binding), request=target, feedback=feedback,
                    operation=operation, text=binding.label + operation)
