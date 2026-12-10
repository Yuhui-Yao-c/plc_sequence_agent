"""Bind an action's returned completion to a concrete call and its writable actual."""
from collections import defaultdict
import re

from plc_trace.analysis.boundary_logic import FALSE, BoundarySyntaxError, combine, integer, negate
from plc_trace.analysis.fb_transport import bound_expr
from plc_trace.analysis.wait_conditions import bind, leaves, operands, required
from plc_trace.capture.step_discovery import fixed_path
from plc_trace.source.source_expressions import source_condition
from plc_trace.trace.trace_call_evidence import POSITION_BLOCKS, CallEvidence, bind_call_guard, named_arguments


def constant_indices(text, actuals):
    def index(match):
        value = integer(actuals.get(match[1].casefold(), ''))
        return match[0] if value is None else f'[{value}]'
    return re.sub(r'\[\s*([^\W\d]\w*)\s*\]', index, text)


class CompletionContracts:
    def __init__(self, scan):
        self.scan = scan
        self.calls = CallEvidence()
        self.definitions = defaultdict(lambda: defaultdict(list))
        self.program_sites = []
        self.opaque_bodies = set()

    def read(self, model):
        for fragment in model.get('native_inline_slices', ()):
            self.opaque_bodies.add(fragment['scope'].partition('::')[0].casefold())
        for row in model.get('native_commands', ()):
            name = row['scope'].partition('::')[0].casefold()
            units = self.scan.units.get(name, ())
            if len(units) != 1:
                continue
            unit, = units
            if unit[0] == 'program':
                if row['command'].casefold() in self.scan.units or row['command'].casefold().startswith('coil_'):
                    self.program_sites.append(dict(scope=row['scope'], node=row['node'], network=row['network'],
                        source_line=row['source_line'], guard=row['guard'], guard_complete=row['guard_complete'],
                        kind=row['command'], target=row['arguments']))
            elif unit[0] in ('function', 'functionblock'):
                if row['command'].casefold().startswith('coil_'):
                    self.calls.add(row, definition=True)
                self.definitions[name][row['arguments'].strip().casefold()].append(row)

    def possible_writes(self, site):
        """Index writers even when their command is driven by another sequencer."""
        kind = site['kind'].casefold()
        if kind.startswith('coil_'):
            yield site['target']
        if site.get('phase_output'):
            yield site['phase_output']
            yield from site.get('phase_aliases', ())
        actuals = named_arguments(site['target'])
        if not actuals:
            return
        for member, rows in self.definitions.get(kind, {}).items():
            root = re.split(r'[.\[]', member, 1)[0]
            if root in actuals and any(r['command'].casefold() in ('coil_set','coil_reset','coil_write','move_write') for r in rows):
                yield bound_expr(constant_indices(rows[0]['arguments'], actuals), actuals)

    def maintained_requests(self, site, address):
        """Resolve retained SET/RESET pairs selected by read-only call inputs, across all writable actuals."""
        kind = site['kind'].casefold()
        units = self.scan.units.get(kind, ())
        if len(units) != 1 or kind in self.scan.ambiguous_units or kind in self.opaque_bodies:
            return {}
        unit, = units
        actuals = named_arguments(site['target'])
        result, objects = {}, set()
        for member, rows in self.definitions.get(kind, {}).items():
            root = re.split(r'[.\[]', member, 1)[0]
            if root not in actuals or self.scan.directions.get((unit, root)) != {'inoutvars'}:
                continue
            ops = {r['command'].casefold() for r in rows}
            if member != root and ops & {'coil_set', 'coil_reset', 'coil_write', 'move_write'}:
                objects.add(address(actuals[root]).casefold())
            if not {'coil_set', 'coil_reset'} <= ops:
                continue
            if len(rows) != 2 or any(not r.get('guard_complete') or not r.get('definition_guard')
                                    or r.get('negated') or r.get('coil_edge', 'none') != 'none' for r in rows):
                return {}
            selected = []
            for row in rows:
                guard = source_condition(row['definition_guard'])
                if any(n.casefold() != 'en' and (n.casefold() not in actuals or
                       self.scan.directions.get((unit, n.casefold())) != {'inputvars'}) for n in operands(guard)):
                    return {}
                try:
                    when = bind(bind_call_guard(guard, {**actuals, 'en': 'TRUE'}), address)
                except (BoundarySyntaxError, ValueError):
                    return {}
                if when != FALSE:
                    selected.append((row, when))
            if len(selected) != 1:
                return {}
            row, when = selected[0]
            tag = address(bound_expr(row['arguments'], actuals))
            if not fixed_path(tag) or tag.casefold() in result:
                return {}
            result[tag.casefold()] = dict(signal=tag, object=address(actuals[root]), level=row['command'].casefold() == 'coil_set',
                                          when=when.text(), scope=row['scope'], line=row['source_line'])
        return result if {r['object'].casefold() for r in result.values()} == objects else {}

    def computed_completion(self, kind, unit, root, rows, actuals, address, result):
        """Follow the callee's selected request and its corresponding sensor proof."""
        if len(rows) != 1 or rows[0]['command'].casefold() != 'coil_write':
            return None
        output = rows[0]
        definitions = self.definitions[kind]
        proof = []

        def expand(row):
            if not row.get('definition_guard'):
                raise ValueError('unresolved coil input')
            proof.append(dict(scope=row['scope'], line=row['source_line'], target=row['arguments'],
                              guard=row['definition_guard']))
            def visit(expr):
                if expr.kind in ('and', 'or'):
                    return combine(expr.kind, *(visit(x) for x in expr.args))
                if expr.kind == 'not':
                    return negate(visit(expr.args[0]))
                if expr.kind not in ('signal','const'):
                    raise ValueError('unsupported control expression')
                if expr.kind == 'signal':
                    token = expr.args[0].casefold()
                    base = re.split(r'[.\[]', token, 1)[0]
                    if base not in actuals and token != 'en':
                        sources = definitions.get(token, ())
                        if (self.scan.directions.get((unit, token)) not in ({'localvars'}, {'tempvars'}) or
                                len(sources)!=1 or sources[0]['command'].casefold()!='coil_write' or
                                sources[0]['scope']!=row['scope'] or sources[0]['source_line']>=row['source_line']):
                            raise ValueError('unbound or competing local')
                        return expand(sources[0])
                return expr
            return visit(source_condition(row['definition_guard']))

        try:
            predicate = expand(output)
            for selector in set(n.casefold() for n in operands(predicate)):
                if self.scan.directions.get((unit,selector)) != {'inputvars'} or selector not in actuals:
                    continue
                def sensors(value):
                    selected = bind_call_guard(predicate, {selector:str(value), 'en':'TRUE'})
                    return {a.args[0].casefold() for a in required(selected).values() if a.kind=='signal'
                            and a.args[0].casefold().startswith(root+'.') and a.args[0].casefold() not in definitions}
                low, high = sensors(0), sensors(1)
                if not (low-high and high-low):
                    continue
                requests = []
                for field, writes in definitions.items():
                    if not field.startswith(root+'.'):
                        continue
                    directions = {(w['command'].casefold(), literal.kind) for w in writes
                                  for literal in required(source_condition(w.get('definition_guard') or w.get('guard') or 'FALSE')).values()
                                  if literal.text().casefold() in (selector, f'not ({selector})')}
                    if ({('coil_set','signal'),('coil_reset','not')} <= directions or
                            {('coil_reset','signal'),('coil_set','not')} <= directions):
                        requests.append(bound_expr(writes[0]['arguments'], actuals))
                        proof.extend(dict(scope=w['scope'],line=w['source_line'],target=w['arguments'],write=w['command'],
                                          guard=w.get('definition_guard') or w['guard'])
                                     for w in writes)
                if requests:
                    ready = bind(bind_call_guard(predicate, {**actuals,'en':'TRUE'}), address)
                    return dict(feedback=result, ready_when=ready.text(), method='selected_request_sensor',
                                instance=actuals[root], requests=requests, proof=proof)
        except (BoundarySyntaxError, ValueError):
            return None
        return None

    def request_bindings(self, site, address):
        """Resolve a visible call independently of which feedback a particular exit reads.

        Only use the two complete callee proofs. A pin spelling, a lone Done
        assignment or an opaque block cannot establish an actuator role.
        """
        if site['kind'].casefold() not in self.definitions:
            return []
        bindings = list(self.resolve(site, address, None))
        seen = set()
        for binding in bindings:
            if (binding['method'] not in ('selected_request_sensor', 'bound_request_completion')
                    or not binding.get('requests') or not binding.get('proof')
                    or not fixed_path(binding['instance'])):
                return []
            names = {address(r).casefold() for r in binding['requests']}
            feedback = binding['feedback'].casefold()
            ready = source_condition(binding.get('ready_when') or 'FALSE')
            # A software latch which simply echoes a request has no distinct
            # completion observation. A single untyped acknowledgement bit
            # alone also cannot turn an unknown routine into a drive.
            reads = {n.casefold() for n in operands(ready)}
            if not reads or not reads.isdisjoint(names | {feedback}):
                return []
            if binding['method'] == 'bound_request_completion':
                # Require the callee to test the requested target. An index that
                # merely selects the caller's device instance is not a target.
                pins = {pin for pin, value in named_arguments(site['target']).items()
                        if integer(value) is not None}
                predicate = source_condition(binding['proof'][0]['guard'])
                selected = set()
                for atom in required(predicate).values():
                    for name in operands(atom):
                        selected.update(i.strip().casefold() for i in re.findall(r'\[([^\[\]]+)\]', name))
                        if atom.kind == 'veq':
                            selected.add(name.casefold())
                if not pins.intersection(selected):
                    return []
            if (not all(map(fixed_path, names)) or feedback in names
                    or seen.intersection(names | {feedback})):
                return []
            seen.update(names | {feedback})
        return bindings

    def resolve(self, site, address, contacts):
        kind = site['kind'].casefold()
        if kind in POSITION_BLOCKS and site.get('phase_output'):
            for raw in dict.fromkeys([site['phase_output'], *site.get('phase_aliases', ())]):
                name = address(raw)
                if contacts is not None and name.casefold() in contacts:
                    yield dict(feedback=name, ready_when='', method='declared_motion_output',
                               instance=site['target'], target=site.get('phase_target', ''), proof=[])
            return
        bodies = self.scan.units.get(kind, ())
        if (len(bodies) != 1 or kind in self.scan.ambiguous_units or kind in self.opaque_bodies
                or kind not in self.definitions):
            return
        unit, = bodies
        actuals = named_arguments(site['target'])
        if not actuals:
            return
        effects = list(self.calls.effects({'command': kind}, actuals))
        definitions = self.definitions[kind]
        for target, rows in definitions.items():
            root = re.split(r'[.\[]', target, 1)[0]
            if self.scan.directions.get((unit, root)) != {'inoutvars'} or root not in actuals:
                continue
            result = address(bound_expr(constant_indices(rows[0]['arguments'], actuals), actuals))
            if not fixed_path(result) or (contacts is not None and result.casefold() not in contacts):
                continue
            computed = self.computed_completion(kind, unit, root, rows, actuals, address, result)
            if computed:
                yield dict(computed, target=site['target'])
                continue
            marks = [e for e in effects if address(e['target']).casefold() == result.casefold()]
            # Every writer to the feedback in this definition must be accounted for.
            if len(marks) != len(rows):
                continue
            sets = [e for e in marks if e['write'] == 'coil_set']
            resets = [e for e in marks if e['write'] == 'coil_reset']
            if len(sets) != 1 or not resets or len(sets)+len(resets) != len(marks):
                continue
            success = source_condition(sets[0]['original_guard'])
            for flag in required(success).values():
                if flag.kind != 'signal':
                    continue
                name = flag.args[0].casefold()
                if self.scan.directions.get((unit, name)) not in ({'localvars'}, {'tempvars'}):
                    continue
                defs = definitions.get(name, ())
                if len(defs) != 1 or defs[0]['command'].casefold() != 'coil_write' or not defs[0].get('definition_guard'):
                    continue
                if int(defs[0]['source_line']) >= int(sets[0]['callee_line']):
                    continue
                negative = negate(flag).key()
                opposite = [e for e in resets if negative in required(source_condition(e['original_guard']))]
                if not opposite:
                    continue
                # A distinct writable request starts while incomplete and clears on completion.
                request_set = {e['target'] for e in effects if e['write'] == 'coil_set' and
                               self.scan.directions.get((unit, e['formal'])) == {'inoutvars'} and
                               source_condition(e['original_guard']).key() == source_condition(opposite[0]['original_guard']).key()}
                request_reset = {e['target'] for e in effects if e['write'] == 'coil_reset' and
                                 source_condition(e['original_guard']).key() == success.key()}
                requests = sorted(request_set & request_reset)
                if not requests or not any(r['scope'] == defs[0]['scope'] for r in rows):
                    continue
                guards = [a.text() for a in leaves(success) if a.key() != flag.key()]
                guards.append(defs[0]['definition_guard'])
                expression = ' AND '.join(f'({g})' for g in guards)
                predicate = source_condition(bound_expr(constant_indices(expression, actuals), {**actuals, 'en': 'TRUE'}))
                # Map only meaningful bound addresses. A private temporary cannot be sampled as a global.
                ready = bind(predicate, address)
                if any(a.kind == 'opaque_cmp' for a in leaves(ready)) or any(not fixed_path(n) for n in operands(ready)):
                    ready = None
                yield dict(feedback=result, ready_when=ready.text() if ready else '', method='bound_request_completion',
                           instance=actuals[root], target=site['target'], requests=requests,
                           proof=[dict(scope=defs[0]['scope'], line=defs[0]['source_line'], guard=defs[0]['definition_guard']),
                                  *[dict(scope=e['callee_scope'], line=e['callee_line'], write=e['write'],
                                         guard=e['original_guard'], target=e['target']) for e in effects
                                      if e in marks or e['target'] in requests]])
                break
