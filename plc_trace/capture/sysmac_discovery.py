"""Resolve Sysmac state machines in program scope and through typed writable FB calls."""
import re
from collections import Counter, defaultdict
from functools import lru_cache

from plc_trace.analysis.fb_transport import bound_expr
from plc_trace.analysis.boundary_logic import FALSE, IDENT, TRUE, combine, comparisons, integer, symbol
from plc_trace.analysis.successor_graph import STParser, _st_tokens_with_spans
from plc_trace.capture.extract_step_variables import INSTANCE_STORAGE, _executable_text
from plc_trace.capture.capture_use import _guard_signals
from plc_trace.capture.coordination_scope import sole_cursor_section
from plc_trace.capture.coverage import service_isolation
from plc_trace.capture.step_discovery import Discovery, fixed_path, gated_write, isolate_counted_loops, loop_may_write
from plc_trace.capture.station_scope import required_cursors
from plc_trace.source.omron_native import collect_native
from plc_trace.source.plcopen_trace_control import ERRORS, _bound_guard, _conditions, _states, step_comment_text
from plc_trace.source.smc2_controlflow import collect_smc2
from plc_trace.source.source_expressions import INTEGER_BOUNDS, call_arguments, source_condition, state_write_value


_CALL = re.compile(r'(?<![\w.#])([^\W\d]\w*(?:\s*\[[^\[\]]+\])?)\s*\(')
_PIN = re.compile(rf'([^\W\d]\w*)\s*(:=|=>)\s*({IDENT})')


def _root(path):
    return re.split(r'[.\[]', path, 1)[0].casefold()


class Bindings:
    def __init__(self, scan, slices, wired_calls=()):
        self.scan = scan
        self.incoming = defaultdict(list)
        self.limits = Counter()
        self.unbound = set()
        self.instance_members = defaultdict(dict)
        for (unit, name), directions in scan.directions.items():
            if len(directions) == 1 and directions <= INSTANCE_STORAGE:
                declared = scan.declaration_sites.get(('variable', unit, name))
                if declared:
                    self.instance_members[unit][name] = declared[0]['name']
        for site in wired_calls:
            caller = self.unit(site['scope'])
            typ = self.type_of(site['instance'], caller)
            if caller and (typ or '').casefold() == site['type'].casefold() and fixed_path(site['instance']):
                self._register(caller, self.unit(typ), site['pins'], {k:v for k,v in site.items() if k != 'pins'})
        for block in slices:
            caller = self.unit(block['scope'])
            if not caller:
                continue
            code = ''.join(_executable_text(block['code'], keep_positions=True))
            gates = None
            for match in _CALL.finditer(code):
                instance = symbol(match[1])
                if not fixed_path(instance):
                    continue
                typ = self.type_of(instance, caller)
                options = scan.units.get((typ or '').casefold(), set())
                if len(options) != 1 or (typ or '').casefold() in scan.ambiguous_units:
                    continue
                callee, = options
                if callee[0] != 'functionblock':
                    continue
                pins = [(m[1], symbol(m[3])) for arg in call_arguments(code, match.end())
                        if (m := _PIN.fullmatch(arg)) and m[2] == ':=']
                if gates is None:
                    parser = STParser(block['code'], condition_parser=source_condition, strict=False, retain_source=True)
                    try:
                        parser.seq()
                    except ERRORS:
                        pass  # Only call sites actually reached by structured parsing have a known enable.
                    gates = parser.call_guards
                inner = gates.get(match.start())
                if inner is None:
                    self.unbound.add((block['scope'], instance, 'unresolved_call_control'))
                    continue
                complete = not block.get('external_issue') and not block.get('symbolic_external')
                gate = combine('and', source_condition(block['external_guard']), inner)
                self._register(caller, callee, pins, {'scope': block['scope'], 'instance': instance,
                    'node': block['node'], 'network': block['network'], 'offset': match.start(),
                    'guard': gate.text(), 'guard_complete': complete,
                    'type': callee[1], 'source_line': block['source_line']})

    def _register(self, caller, callee, pins, site):
        if not callee or callee[0] != 'functionblock' or source_condition(site['guard']) == FALSE:
            return
        mapping = {}
        counts = Counter(formal.casefold() for formal, _ in pins)
        for formal, actual in pins:
            key = formal.casefold()
            if (counts[key] == 1 and self.scan.directions.get((callee, key)) == {'inoutvars'}
                    and fixed_path(actual) and self.type_of(actual, caller)
                    and self.type_of(actual, caller) == self.type_of(formal, callee)):
                mapping[key] = actual
        self.incoming[callee].append((caller, {**site, 'reference_actuals': mapping}))

    @lru_cache(maxsize=None)
    def members_at(self, typename, instance):
        return {key: f'{instance}.{name}' for key, name in self.instance_members[self.unit(typename)].items()}

    def unit(self, scope):
        options = self.scan.units.get(scope.split('::')[0].casefold(), set())
        return next(iter(options)) if len(options) == 1 and scope.split('::')[0].casefold() not in self.scan.ambiguous_units else None

    def type_of(self, name, unit):
        parts = name.split('.')
        root = _root(parts[0])
        declared = self.scan.declarations.get((unit, root)) or self.scan.declarations.get((None, root))
        kind, _ = self.scan._peel_type(declared or (), parts[0])
        for part in parts[1:]:
            if not kind:
                break
            kind, _ = self.scan._peel_type(self.scan.member(kind, _root(part))[0], part)
        return kind

    def standard_loop_trigger(self, unit, instance, index, first, last):
        """The concrete FOR domain must fit the declared standard trigger array."""
        match = re.fullmatch(r'([^\W\d]\w*)\[([^\W\d]\w*)\]', instance)
        if not match or match[2].casefold() != index.casefold() or not unit:
            return False
        types = {self.type_of(f'{match[1]}[{bound}]', unit) for bound in (first, last)}
        if len(types) != 1:
            return False
        kind = (types.pop() or '').casefold()
        return (kind in {'r_trig', 'f_trig'} and kind not in self.scan.units
                and kind not in self.scan.type_bodies)

    def global_port(self, path, unit, calls):
        """Only a declared global or a chain of writable actuals can connect two different POUs."""
        if not fixed_path(path):
            return None
        for call in reversed(calls):
            root = _root(path)
            actual = call['reference_actuals'].get(root)
            if actual:
                path = actual + path[len(re.split(r'[.\[]', path, 1)[0]):]
            elif (unit, root) in self.scan.declarations:
                return None
            unit = self.unit(call['scope'])
        root = _root(path)
        if (unit, root) not in self.scan.declarations and (None, root) in self.scan.declarations:
            return path.casefold()
        return None

    @lru_cache(maxsize=None)
    def paths(self, var, unit, active=()):
        if unit is None or unit in active:
            self.limits['unknown_or_recursive_scope'] += 1
            return []
        if unit[0] == 'program':
            name, kind, issue, _ = self.scan.sysmac_channel(var, unit)
            if issue and '.' in var:
                prefix, field = var.rsplit('.', 1)
                container = self.type_of(prefix, unit)
                if container and not self.scan.member(container, _root(field))[0]:
                    issue = f'缺少 {container}.{field} 的叶声明'
            return [(name, kind, issue, [])]
        root = _root(var)
        persistent = root in self.instance_members[unit]
        reference = self.scan.directions.get((unit, root)) == {'inoutvars'}
        global_address = (unit, root) not in self.scan.declarations and (None, root) in self.scan.declarations
        if unit[0] != 'functionblock' or not (persistent or reference or global_address):
            self.limits['template_local_or_nonreference_parameter'] += 1
            return []
        result = []
        for caller, call in self.incoming[unit]:
            if global_address:
                name, kind, issue, _ = self.scan.sysmac_channel(var, None)
                for _, _, _, chain in self.paths(call['instance'], caller, active + (unit,)):
                    result.append((name, kind, issue, [*chain, call]))
                continue
            elif persistent:
                actual = call['instance'] + '.' + var
            elif root in call['reference_actuals']:
                actual = call['reference_actuals'][root] + var[len(root):]
            else:
                continue
            for name, kind, issue, chain in self.paths(actual, caller, active + (unit,)):
                result.append((name, kind, issue, [*chain, call]))
        if not result:
            self.limits['no_bound_writable_instance'] += 1
            self.unbound.add((unit[1], var, 'no_bound_writable_instance'))
        return result


def _case_regions(code):
    stack, ranges = [], defaultdict(list)
    tokens = list(_st_tokens_with_spans(code))
    for idx, (word, span) in enumerate(tokens):
        if word.upper() == 'CASE':
            end = idx + 1
            while end < len(tokens) and tokens[end][0].upper() not in ('OF', ';', 'END_CASE'):
                end += 1
            selector = symbol(''.join(w for w, _ in tokens[idx+1:end]))
            stack.append((selector.casefold(), span[0]))
        elif word.upper() == 'END_CASE' and stack:
            name, start = stack.pop()
            ranges[name].append((start, span[1]))
    return ranges


def _numbered_network_notes(transitions):
    """A shared rung heading can identify a step only for one state variable."""
    owners = defaultdict(set)
    notes = {}
    for rel in transitions:
        raw = rel.get('network_comment')
        if not raw:
            continue
        key = (rel['scope'], rel['body'].split(';', 1)[0], rel['from'])
        owners[key].add(rel['variable'].casefold())
        note = step_comment_text(raw, rel['from'], require_numbered=True)
        if note:
            notes[rel['id']] = (key, note)
    return {ident: note for ident, (key, note) in notes.items() if len(owners[key]) == 1}


def discover(source, scan, *, on_transition=None, on_unresolved=None, on_entry=None, include_scalar_writes=False, on_commands=None):
    grid = scan.source_format == 'smc2'
    model = collect_smc2(source, include_effects=include_scalar_writes) if grid else collect_native(source, instance_types=scan.units.keys(), include_scalar_writes=include_scalar_writes)
    if on_commands is not None:
        on_commands(model)
    slices = model.get('native_inline_slices', [])
    binding = Bindings(scan, slices, model.get('native_fb_calls', ()))
    result = Discovery()
    result.visible.update(name for name, _, _ in scan.references.values())
    result.visible.update(scan.dynamic.values())
    for (_, unit), (name, _, _) in scan.references.items():
        if unit and unit[0] == 'program' and (unit, _root(name)) in scan.declarations:
            result.visible.add(f'{unit[1]}.{name}')
    limits = Counter()
    unresolved_selectors = set()

    def bound_site(scope, site, chain):
        bound = {**site, 'scope': scope, **({'binding': chain} if chain else {})}
        if chain and 'guard' in site:
            gate = source_condition(site['guard'])
            operating = source_condition(site.get('operating_guard') or 'TRUE')
            for call in reversed(chain):
                invoke = source_condition(call['guard'])
                aliases = binding.members_at(call['type'], call['instance']) | call['reference_actuals']
                gate = combine('and', invoke, _bound_guard(gate, aliases))
                operating = combine('and', invoke, _bound_guard(operating, aliases))
            bound.update(guard=gate.text(), operating_guard='' if operating == TRUE else operating.text(),
                         guard_complete=site.get('guard_complete', False) and all(c['guard_complete'] for c in chain))
        if include_scalar_writes and chain and fixed_path(site.get('target', '')):
            target = site['target']
            for call in reversed(chain):
                target = bound_expr(target, binding.members_at(call['type'], call['instance']) | call['reference_actuals'])
            bound['target'] = target
        host = binding.unit(chain[0]['scope'] if chain else scope)
        if host and host[0] == 'program':
            bound['program'] = host[1]
        return bound

    def records(var, scope, site, co_names=()):
        paths = ([(f'{scope}::{var}', None, 'SMC2 中缺少可核实的作用域及整数声明', [])] if grid
                 else binding.paths(var, binding.unit(scope)))
        for name, kind, issue, chain in paths:
            row = result.candidate(name)
            row.declared, row.type_issue = kind, issue
            bound = bound_site(scope, site, chain)
            if not grid and co_names:
                peers = set()
                for peer in co_names - {var.casefold()}:
                    for address, _, _, calls in binding.paths(peer, binding.unit(scope)):
                        if calls == chain and address.casefold() != name.casefold():
                            peers.add(address.casefold())
                bound['co_cursors'] = sorted(peers)
            yield row, bound

    def control_links(scope, site, target, number, tests, previous, reads_target, local_guard):
        """Resolve both operands along one invocation, including nested FB instances."""
        unit = binding.unit(scope)
        for address, _, _, chain in binding.paths(target, unit):
            for operand, value in tests:
                for peer, _, _, calls in binding.paths(operand, unit):
                    if chain != calls:
                        continue
                    location = bound_site(scope, site, chain)
                    if not reads_target:
                        if location['guard'] != local_guard:
                            location['local_guard'] = local_guard
                        yield peer, value, address, number, 'starts_child', location
                    for step in previous:
                        yield address, step, peer, value, 'waits_for_child', location

    # Either adapter may see the same ST instruction. Match its actual token within
    # the original XML fragment. Distinct instructions on one line keep separate IDs.
    native_st = {}
    separate_writes = {}
    wired = {operand for values in scan.wired_operands.values() for operand in values}
    network_notes = _numbered_network_notes(model['transitions']) if on_transition is not None and (not grid or include_scalar_writes) else {}
    # Native weak connectivity can be enough for an audit but never proves an
    # input state when another arm bypasses its comparison.
    for rel in model['transitions']:
        if rel['from'] == rel['to']:
            continue
        var, scope = rel['variable'], rel['scope']
        if not fixed_path(var):
            limits['dynamic_transition_reference'] += 1
            continue
        condition = source_condition(rel['guard'])
        if (var.casefold(), rel['from']) not in _states(condition, {var.casefold()}):
            continue
        line = re.search(r'(?:^|;)line:(\d+)', rel['body'])
        site = {'source_line': int(line[1]) if line else 0, 'guard': rel['guard'],
                'guard_complete': rel.get('guard_complete', False), 'kind': rel['evidence']}
        if rel.get('phase_timer_guard'):
            site['phase_timer_guard'] = True
        for row, bound in records(var, scope, site, required_cursors(condition)):
            if on_transition is not None:
                network = re.match(r'network:(\d+)', rel['body']) if grid else None
                raw = bound['guard']
                predicates = model.get('source_predicates', {})
                dependencies=[]
                for token in re.findall(r'__source_predicate_[0-9a-f]+', raw):
                    if token in predicates:
                        if predicates[token] not in dependencies:dependencies.append(predicates[token])
                        raw = raw.replace(token, '(' + predicates[token]['expression'] + ')')
                fragment, _, node = rel['body'].partition(';line:')
                node = node.partition(';')[2]
                location = dict(bound, guard=raw, locator=rel['body'], network=fragment, node=node,
                                selector=var, selector_ports=rel.get('selector_ports', ()))
                if not grid and not any(str(p).startswith('token:') for p in rel['path']):
                    location['rung_order']=int(fragment) if fragment.isdigit() else None
                if rel.get('selector_enable') and not bound.get('binding'):
                    location['selector_enable'] = rel['selector_enable']
                if dependencies:location['dependencies']=dependencies
                if rel['id'] in network_notes:
                    location['comment'] = network_notes[rel['id']]
                    raw_note = rel['network_comment']
                    if '\n' in raw_note and raw_note != location['comment']:
                        location['network_comment'] = raw_note
                if network:
                    location['grid_network'] = int(network[1])
                token = next((p for p in rel['path'] if str(p).startswith('token:')), None)
                if token:
                    key = (row.name.casefold(), scope, fragment, node, int(token[6:]), rel['from'], rel['to'],
                           tuple((c['instance'], c['source_line'], c.get('node'), c.get('offset')) for c in location.get('binding', ())))
                    native_st[key] = (row.name, rel['from'], rel['to'], location)
                else:
                    on_transition(row.name, rel['from'], rel['to'], location)
            row.edge(rel['from'], rel['to'], bound)

    # Retain locations and non-monitor instructions in the same executable ST
    # branch. A bounded loop can be masked only when its writes are localized;
    # otherwise the structured parser stops at the first unsupported statement.
    for block in slices:
        if block.get('external_issue'):
            continue
        code = block['code']
        available, omissions = code, []
        unit = binding.unit(block['scope'])
        if block.get('issue', '').startswith('ST unsupported flow FOR'):
            available, _ = isolate_counted_loops(
                code, allow_early_exit=on_transition is None, omissions=omissions,
                trigger_type=lambda *args: binding.standard_loop_trigger(unit, *args))
        if omissions:
            limits['counted_loop_contents_omitted'] += 1
        parser = STParser(available, condition_parser=source_condition, strict=False, retain_source=True)
        try:
            parser.seq()
        except ERRORS as exc:
            limits[str(exc).split(':')[0][:100]] += 1
        original = list(_st_tokens_with_spans(code)) if on_transition is not None else []
        token_at = {span[0]: i for i, (_, span) in enumerate(original)}
        unsupported = {'FOR', 'WHILE', 'REPEAT', 'JMP', 'RETURN', 'EXIT', 'CONTINUE', 'GOTO'}
        intact_prefix = next((span[0] for word, span in original if word.upper() in unsupported), 0)
        regions = _case_regions(code)
        if on_transition is None:
            unresolved_selectors.update(f"{block['scope']}::{name}" for name in regions if not fixed_path(name))
        outer = source_condition(block['external_guard'])
        def external_writer(lhs,rhs,gate,scope_site):
            if not on_entry or not fixed_path(lhs):return
            try:number=integer(rhs)
            except ValueError:return
            if number is None or any(symbol(m[0]).casefold()==lhs.casefold() for m in re.finditer(IDENT,gate.text())):return
            controls=sorted(_states(gate,required_cursors(gate)))
            if controls:
                for row,bound in records(lhs,block['scope'],scope_site):
                    if row.declared and row.declared.upper() in INTEGER_BOUNDS:
                        on_entry(row.name,number,{**bound,'kind':'external_state_write',
                            'controllers':controls,'write_value':rhs})
        # A source location after a loop can explain who writes a child even
        # when loop effects preclude a local state edge or timing attribution.
        if on_entry and block.get('issue','').startswith('ST unsupported flow FOR'):
            masked,_=isolate_counted_loops(code,writer_locations=True)
            if masked!=available:
                locations=STParser(masked,condition_parser=source_condition,strict=False,retain_source=True)
                try:locations.seq()
                except ERRORS:pass
                known={s[3] for s in parser.statements}
                for lhs,rhs,condition,offset,_ in locations.statements:
                    if offset not in known:
                        gate=combine('and',outer,condition)
                        external_writer(lhs,rhs,gate,{'source_line':block['source_line'],'st_line':1+code.count('\n',0,offset),
                            'network':str(block['network']),'node':block['node'],'offset':offset,
                            'guard':gate.text(),'guard_complete':False,'limit':'前序循环的效果未经求值'})
        states = defaultdict(set)
        entries = []
        def uncertain_write(path, offset):
            # CASE reads its selector on entry. Earlier CASEs and earlier
            # sibling arms cannot mutate it between this arm and this write.
            key = path.casefold()
            arm = max((start for kind, _, start, var in parser.frames.get(offset, ())
                       if kind == 'case' and var.casefold() == key), default=-1)
            return any(arm < start < offset and loop_may_write(key, writes) for start, writes in omissions)

        def same_type(lhs, rhs):
            kind = binding.type_of(lhs, unit) if unit else None
            return bool(kind and kind.upper() in INTEGER_BOUNDS and kind == binding.type_of(rhs, unit))
        statements = parser.staged_writes(parser.statements, same_type) if block['flow_complete'] else parser.statements
        if include_scalar_writes:
            if not block['flow_complete'] or omissions:
                for var in regions:
                    for row, _ in records(var, block['scope'], {}):
                        row.other_step_work.add(None)
            for control, target in parser.guarded_operations():
                for atom in comparisons(combine('and', outer, control)):
                    if atom.kind == 'eq' and atom.args[0].casefold() != target.casefold():
                        for row, _ in records(atom.args[0], block['scope'], {}):
                            row.other_step_work.add(atom.args[1])
        pure_cursor = sole_cursor_section(parser) if on_transition is None and block['flow_complete'] and not omissions else None
        # A request is consumed by this body if it reads a Boolean input and explicitly
        # clears it. Look at parsed expressions, including edge-trigger input assignments.
        reset_inputs = {lhs.casefold() for lhs, rhs, *_ in statements
                        if on_transition is None and unit and unit[0] == 'functionblock' and rhs.upper() == 'FALSE'
                        and scan.directions.get((unit, _root(lhs))) == {'inoutvars'}}
        if reset_inputs:
            read_inputs = set()
            for _, rhs, guard, *_ in statements:
                read_inputs.update(_guard_signals(guard.text()))
                if any(path in rhs.casefold() for path in reset_inputs):
                    read_inputs.update(_guard_signals(rhs))
            reset_inputs.intersection_update(read_inputs)
        for lhs, rhs, condition, offset, note in statements:
            if not fixed_path(lhs) or uncertain_write(lhs, offset):
                continue
            gate = combine('and', outer, condition)
            anchors = {a.args[0].casefold() for a in comparisons(gate) if a.kind == 'eq'}
            src = list(_states(gate, anchors)) if anchors else []
            operating = combine('and', outer, parser.operating_condition(offset, lhs))
            site = {'operating_guard': '' if operating == TRUE else operating.text(),
                    'commit': getattr(parser, 'commit_sites', {}).get(offset, {}),
                    'source_line': block['source_line'], 'st_line': code.count('\n', 0, offset) + 1,
                    'kind': 'native_structured_st', 'guard': gate.text(),
                    'guard_complete': not block.get('symbolic_external') and (block['flow_complete'] or (block.get('issue', '').startswith('ST unsupported flow ') and offset < intact_prefix)),
                    'network': str(block['network']), 'node': block['node'], 'offset': offset,
                    'frames': parser.frames.get(offset, ()), 'selector': lhs,
                    'selectors': parser.selector_decisions(offset, lhs),
                    'comment': note[0] if note else ''}
            if pure_cursor == lhs.casefold():
                site['self_only_st'] = True
                if (pure_cursor not in wired and '[' not in pure_cursor
                        and (unit, _root(lhs)) not in scan.declarations and (None, _root(lhs)) in scan.declarations):
                    site['direct_cursor_reads'] = scan.direct_reads[pure_cursor]
            try:
                number = integer(rhs)
            except ValueError:
                number = None
            if (not grid and on_transition is None and number is not None and gate != FALSE
                    and not any(symbol(m[0]).casefold() == lhs.casefold() for m in re.finditer(IDENT, gate.text()))):
                key = block['scope'], lhs, number
                if key not in separate_writes or (gated_write(site) and not gated_write(separate_writes[key])):
                    separate_writes[key] = site
            if not anchors:
                continue
            if any(start <= offset < end for start, end in regions.get(lhs.casefold(), ())):
                site['case_selector'] = lhs
                site['other_condition'] = bool(_conditions(gate, lhs.casefold()))
            current = set()
            for key, step in src:
                if key != lhs.casefold():
                    continue
                for row, bound in records(lhs, block['scope'], site, required_cursors(gate)):
                    destination = state_write_value(rhs, key, step, INTEGER_BOUNDS.get((row.declared or '').upper()))
                    if destination is None:
                        if on_unresolved:
                            on_unresolved(row.name, step, dict(bound, write_value=rhs))
                        continue
                    if destination == step:
                        continue
                    current.add(step)
                    states[key].add(step)
                    if on_transition is None:
                        chain = bound.get('binding', ())
                        for port in reset_inputs:
                            actual = binding.global_port(port, unit, chain)
                            if actual:
                                row.request_inputs.add(actual)
                        # Store identities as seen at the original site; two program
                        # locals with identical spelling cannot satisfy a cross-reference.
                        inputs = {binding.global_port(port, unit, chain)
                                  for port in _guard_signals(site['guard'])}
                        for i, call in enumerate(chain):
                            inputs.update(binding.global_port(port, binding.unit(call['scope']), chain[:i])
                                          for port in _guard_signals(call['guard']))
                        bound['global_reads'] = sorted(inputs - {None})
                    if on_transition is not None:
                        identity = (row.name.casefold(), block['scope'], str(block['network']), block['node'],
                                    token_at.get(offset), step, destination,
                                    tuple((c['instance'], c['source_line'], c.get('node'), c.get('offset')) for c in bound.get('binding', ())))
                        native = native_st.pop(identity, None)
                        if native and native[-1].get('comment') and not bound.get('comment'):
                            bound = dict(bound, comment=native[-1]['comment'])
                            if raw_note := native[-1].get('network_comment'):
                                bound['network_comment'] = raw_note
                        on_transition(row.name, step, destination, bound)
                    row.edge(step, destination, bound)
            if number is not None and unit and not grid:
                if lhs.casefold() not in anchors:
                    external_writer(lhs, rhs, gate, site)
                if on_transition is None:
                    # Pair operands only within the same concrete invocation. Reading a
                    # child's completion to advance its parent does not start the parent.
                    selectors = required_cursors(gate) - {lhs.casefold()}
                    if current:
                        selectors.difference_update(required_cursors(operating))
                    tests = [(other, value) for other, value in src if other in selectors and
                             not uncertain_write(other, offset)]
                    if tests:
                        result.possible_links.extend(control_links(block['scope'], site, lhs, number, tests,
                                                                   current, lhs.casefold() in anchors, condition.text()))
            if not current and (include_scalar_writes or reset_inputs or rhs.strip().upper() in ('TRUE', 'FALSE')):
                entries.append((src, lhs, rhs, site))
        if include_scalar_writes:
            for offset, condition in parser.call_guards.items():
                match = re.compile(IDENT).match(code, offset)
                if match:
                    gate = combine('and', outer, condition)
                    for var, step in _states(gate, states.keys()):
                        if step in states[var.casefold()]:
                            site = dict(kind='st_call', source_line=block['source_line'], st_line=1+code.count('\n', 0, offset),
                                        offset=offset, network=str(block['network']), node=block['node'], guard=gate.text())
                            for row, bound in records(var, block['scope'], site):
                                row.effect(step, {**bound, 'target': match[0]})
        for src, lhs, rhs, site in entries:
            for var, step in src:
                local_edge = step in states.get(var, ())
                if local_edge or (on_transition is None and not grid):
                    # Preserve the source spelling, especially a program-local reference.
                    key = next((a.args[0] for a in comparisons(source_condition(site['guard']))
                                if a.args[0].casefold() == var), var)
                    for row, bound in records(key, block['scope'], dict(site, target=lhs) if include_scalar_writes else site):
                        target = bound.get('target', lhs)
                        port = binding.global_port(lhs, unit, bound.get('binding', ())) if on_transition is None else None
                        if rhs.strip().upper() not in ('TRUE', 'FALSE'):
                            if include_scalar_writes and local_edge and integer(rhs) is not None:
                                row.effect(step, {**bound, 'target': target, 'value': rhs})
                            if port:
                                row.other_outputs.add(port)
                            continue
                        if not local_edge:
                            row.dispatch(step, {**bound, 'target': lhs}, var, site)
                            continue
                        row.effect(step, {**bound, 'target': target, 'value': rhs,
                                          **({'global_target': port} if port else {})})

    if separate_writes:
        wanted = {r.name.casefold() for r in result.candidates.values() if (r.dispatches and not r.edges) or len(r.edges) == 1}
        # A parent can be re-armed by an ordinary Boolean request, outside a
        # parent/child CASE link. Keep that concrete writer on multi-child launches.
        children = defaultdict(set)
        for parent, step, child, _, role, _ in result.possible_links:
            if role == 'starts_child':
                children[parent.casefold(), step].add(child.casefold())
        launchers = defaultdict(set)
        for (parent, step), channels in children.items():
            if len(channels) > 1:
                launchers[parent].add(step)
        watched = wanted | launchers.keys()
        for (scope, lhs, value), site in separate_writes.items():
            unit = binding.unit(scope)
            if unit and not watched.isdisjoint(name.casefold() for name, *_ in binding.paths(lhs, unit)):
                for row, bound in records(lhs, scope, site):
                    if row.name.casefold() in wanted and (value in row.dispatches or any(a == value for a, _ in row.edges)):
                        row.external_write(value, bound)
                    if row.name.casefold() in launchers and any(a == value for a, _ in row.edges):
                        for transition in row.sites.values():
                            if transition['from'] in launchers[row.name.casefold()]:
                                transition.setdefault('independent_entry', {
                                    'scope': bound['scope'], 'source_line': bound['source_line'],
                                    'st_line': bound.get('st_line'), 'value': value})

    for scope, var, step in model.get('other_step_uses', ()):
        for row, _ in records(var, scope, {}):
            row.other_step_work.add(step)

    for args in native_st.values():
        on_transition(*args)

    if on_entry:
        watched={r['variable'] for r in model['transitions'] if fixed_path(r['variable'])}
        for site in model.get('range_writes',()):
            for var in sorted(watched):
                sub=re.fullmatch(re.escape(site['base'])+r'\[(-?\d+)\]',var,re.I)
                if sub and site['first']<=int(sub[1])<site['first']+site['count']:
                    for row,bound in records(var,site['scope'],site):
                        if row.declared and row.declared.upper() in INTEGER_BOUNDS:
                            on_entry(row.name,site['value'],bound)

    for item in model.get('native_commands', []):
        if not item['guard_complete'] or not item.get('start'):
            continue
        anchor = re.fullmatch(rf'({IDENT})=(-?\d+)', item['start'])
        if not anchor:
            continue
        var, step = symbol(anchor[1]), int(anchor[2])
        if (var.casefold(), step) not in _states(source_condition(item['guard']), {var.casefold()}):
            continue
        for row, site in records(var, item['scope'], {'source_line': item['source_line'],
                                  'guard': item['guard'], 'kind': item['command'], 'comment': item['comment'],
                                  **({'network': item['network'], 'node': item['node'], 'guard_complete': True, 'target': item['arguments']}
                                     if include_scalar_writes else {})}):
            row.effect(step, {**site, 'target': site.get('target', item['arguments']), **({'value': item['value']} if 'value' in item else {})})
    result.issues = {'unsupported': dict(limits), 'binding': dict(binding.limits),
                     'unbound_references': [{'scope': scope, 'reference': name, 'reason': reason}
                                            for scope, name, reason in sorted(binding.unbound)],
                     'adapter_counts': model.get('native_parse_audit', {}).get('counts', model['summary'])}
    if unresolved_selectors:
        result.issues['unresolved_selectors'] = sorted(unresolved_selectors)
    if not grid:
        for row in result.candidates.values():
            row.declarations = scan.channel_declarations(row.name)
            if on_transition is None:
                row.service_isolation = service_isolation(row, scan.channel_declarations)
    binding.paths.cache_clear()
    binding.members_at.cache_clear()
    return result
