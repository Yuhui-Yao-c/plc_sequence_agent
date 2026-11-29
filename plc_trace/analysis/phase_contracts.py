"""Bind an action's returned completion to a concrete call and its writable actual."""
from collections import defaultdict
import re

from plc_trace.analysis.boundary_logic import integer, negate
from plc_trace.analysis.fb_transport import bound_expr
from plc_trace.analysis.wait_conditions import bind, leaves, operands, required
from plc_trace.capture.step_discovery import fixed_path
from plc_trace.source.source_expressions import source_condition
from plc_trace.trace.trace_call_evidence import POSITION_BLOCKS, CallEvidence, named_arguments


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

    def resolve(self, site, address, contacts):
        kind = site['kind'].casefold()
        if kind in POSITION_BLOCKS and site.get('phase_output'):
            for raw in dict.fromkeys([site['phase_output'], *site.get('phase_aliases', ())]):
                name = address(raw)
                if name.casefold() in contacts:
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
            if not fixed_path(result) or result.casefold() not in contacts:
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
