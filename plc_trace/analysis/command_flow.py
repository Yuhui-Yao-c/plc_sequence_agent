"""Separate the meaning of a command port from the origin of its value."""
from collections import defaultdict

from plc_trace.analysis.boundary_logic import FALSE
from plc_trace.analysis.wait_conditions import leaves, operands
from plc_trace.analysis.writer_conditions import writer_conditions
from plc_trace.capture.step_discovery import fixed_path, loop_may_write, _storage_region
from plc_trace.source.ir.record_calls import RecordCalls
from plc_trace.source.plcopen_trace_control import _root
from plc_trace.source.source_expressions import source_condition


def _identity(adapter, binding):
    return (binding.type.casefold(), binding.input_formal, binding.output_formal,
            adapter.contract_proofs.get(binding, {}).get('contract'))


def _ports(adapter):
    for b, members in adapter.contract_members.items():
        if len(members) == 2 and all(v[1] and not v[2] for v in members.values()):
            yield b, set(members)
    for b, routes in adapter.bound_routes.items():
        fields = {r.request.partition('.')[2].casefold() for r, _ in routes
                  if r.method == 'ld_interlocked_outputs'}
        if fields:
            yield b, fields


def _bound_requests(index):
    """Concrete addresses only. Do not broadcast one axis slot to every controller."""
    for items in index.effects.values():
        for _, _, data in items:
            path = data['target'].casefold()
            if data.get('drive') and fixed_path(path):
                owner, _, field = path.rpartition('.')
                bindings = index.actuators.inputs.get(owner, ())
                if len(bindings) == 1:
                    yield bindings[0], field


def watched_banks(index):
    names = {name.casefold() for b, _ in _ports(index.actuators) for name in (b.inputs, b.outputs)}
    names.update(b.inputs.casefold() for b, _ in _bound_requests(index))
    return names


def _primary(access, binding, index):
    if access['scope'] != binding.scope or access['line'] != binding.line:
        return False
    if access['target'].casefold() not in (binding.inputs.casefold(), binding.outputs.casefold()):
        return False
    return (access['kind'] == 'block_write' or (access['kind'] == 'call_argument' and
            index.address(access['call'], access).casefold() == binding.instance.casefold()))


def _sequence_request(access, writers):
    for w in writers:
        source = w['source']
        if source['scope'] != access['scope'] or w['level'] is not True:
            continue
        if access['kind'] == 'set' and source.get('node') == access['node'] and source['source_line'] == access['line']:
            return True
        if (access['kind'] == 'assignment' and source['source_line'] == access['origin']
                and source.get('offset') == access['offset']):
            return True
    return False


def _assignment(index, access, path):
    if access['indices'] or not fixed_path(access['value']):
        return
    gate = source_condition(access['guard'])
    if gate == FALSE or any(a.kind == 'opaque_cmp' for a in leaves(gate)):
        return
    return dict(method='st_assignment', source=index.address(access['value'], access).casefold(),
                target=path, guard=access['guard'], selectors=sorted(set(operands(gate))),
                scope=access['scope'], program=access['program'], line=access['line'],
                fragment=access['fragment'], ordinal=access['ordinal'])


class CommandFlow:
    """Index direct scalar copies. No inferred executions or assumed task order."""
    def __init__(self):
        self.incoming = defaultdict(list)
        self.outgoing = defaultdict(list)
        self.other = defaultdict(list)
        self.excluded = defaultdict(list)
        self.requests = set()
        self.reads = defaultdict(set)
        self.facts = {}

    def build(self, index):
        adapter = index.actuators
        fields = defaultdict(set)
        banks = {}
        for b, names in _ports(adapter):
            owner = b.inputs.casefold()
            if (len(adapter.inputs[owner]) == 1 and len(adapter.outputs[b.outputs.casefold()]) == 1
                    and len(adapter.instances[b.instance.casefold()]) == 1
                    and source_condition(b.enable) != FALSE):
                fields[_identity(adapter, b)].update(names)
                banks[owner] = b
        for items in index.effects.values():
            for _, _, data in items:
                owner, _, member = data['target'].casefold().rpartition('.')
                if owner in banks and 'port_candidate' in data:
                    fields[_identity(adapter, banks[owner])].add(member)
        concrete = defaultdict(set)
        for b, field in _bound_requests(index):
            if source_condition(b.enable) != FALSE:
                owner = b.inputs.casefold()
                banks[owner] = b
                concrete[owner].add(field)
        calls = RecordCalls()
        for owner, b in banks.items():
            identity = _identity(adapter, b)
            for field in sorted(fields[identity] | concrete[owner]):
                self._scan(index, calls, b, owner+'.'+field, banks, request=True)
            for _, feedback, _ in adapter.contract_members.get(b, {}).values():
                self._scan(index, calls, b, b.outputs.casefold()+'.'+feedback.casefold(), banks, request=False)
        # Store each transfer only at its two endpoints. A chain can span
        # scans. Its intermediate values are not additional step commands.
        for path in sorted(self.requests):
            writers = []
            seen = set()
            for w in index.writers.get(path, ()):
                site = w['source']
                # Selectors in the same guard may index one instruction more
                # than once. Do not make a write compete with itself.
                identity = (site['scope'], site['source_line'], site.get('node'), site.get('offset'),
                            repr(site.get('binding')), w['guard'])
                if w['level'] is not True or identity in seen:
                    continue
                seen.add(identity)
                writers.append(dict(controller=w['controller'], step=w['step'], guard=w['guard'],
                                    guard_complete=w['guard_complete'], scope=site['scope'],
                                    program=site.get('program'), line=site['source_line'],
                                    node=site.get('node'), offset=site.get('offset')))
            incoming, outgoing = self.incoming.get(path, []), self.outgoing.get(path, [])
            other, excluded = self.other.get(path, []), self.excluded.get(path, [])
            if not (incoming or outgoing or other or excluded or len(writers) > 1):
                continue
            status = ('additional_access' if other else 'multiple_copies' if len(incoming) > 1 else
                      'direct_and_copy' if incoming and writers else 'copy_only' if incoming else
                      'copy_source' if outgoing else 'multiple_sequence_writes' if len(writers) > 1
                      else 'no_additional_writer')
            order = []
            if len(incoming) == 1:
                first, = incoming
                for second in outgoing:
                    relative = 'unknown'
                    if first['fragment'] == second['fragment'] and first['ordinal'] != second['ordinal']:
                        relative = ('write_before_read' if first['ordinal'] < second['ordinal']
                                    else 'read_before_write')
                    order.append(dict(source=first['source'], target=second['target'], lexical_order=relative,
                                      **adapter.program.order_between(first, second)))
            self.facts[path] = dict(request=path, status=status, sequence_writers=writers, incoming=incoming,
                                    outgoing=outgoing, transfer_order=order, other_accesses=other,
                                    excluded_accesses=excluded, conditions=writer_conditions(writers, incoming, other),
                                    runtime_writer_proven=False)

    def _scan(self, index, calls, binding, path, banks, *, request):
        storage = index.retained.storage
        if request:
            self.requests.add(path)
        for access in storage.accesses(path):
            target = access['target'].casefold()
            kind = access['kind']
            site = dict(path=path, kind=kind, program=access['program'], scope=access['scope'],
                        source_line=access['line'], target=target, call=access.get('call'))
            for key in ('guard', 'node', 'value', 'offset'):
                if key in access:
                    site[key] = access[key]
            if access.get('fragment') in storage.unbound_fragments:
                site['guard_complete'] = False
            if kind == 'unresolved_fragment':
                key = access['scope'], access['line'], _root(path)
                regions = storage.unresolved_regions.get(key)
                reads = storage.predicate_reads.get(key)
                if (reads or regions) and not loop_may_write(path, regions):
                    if loop_may_write(path, reads):
                        self.excluded[path].append(dict(site, reason='predicate_read_only'))
                    continue
            if kind == 'address_taken' and not loop_may_write(path, {_storage_region(target)}):
                continue
            if _primary(access, binding, index):
                continue
            # Only a proved inactive *write* can be dropped. A reset with an
            # unrelated mode or a mutually exclusive gate may persist between scans.
            if kind in ('set', 'reset') and access.get('disabled'):
                self.excluded[path].append(dict(site, reason='constant_false_enable'))
                continue
            copy = None
            if kind == 'call_argument':
                copy = calls.inspect(index, access, path)
                if copy == 'read':
                    self.reads[path].add((access['call'], access['line'], target))
                    continue
            if request and target == path:
                if _sequence_request(access, index.writers.get(path, ())):
                    continue
                if kind == 'assignment':
                    copy = _assignment(index, access, path)
            if request and copy and access['fragment'] not in storage.unbound_fragments:
                source, _, member = copy['source'].rpartition('.')
                if (source in banks and banks[source] != binding and member == path.rpartition('.')[2]
                        and _identity(index.actuators, banks[source]) == _identity(index.actuators, binding)):
                    self.incoming[path].append(copy)
                    self.outgoing[copy['source']].append(copy)
                    continue
            self.other[path].append(dict(site, reason='possible_additional_write'))

    def paired_source(self, owner, fields):
        """Require two distinct complementary wires from one invocation or ST fragment."""
        pairs = [self.incoming.get(owner+'.'+field, ()) for field in fields]
        if any(len(items) != 1 for items in pairs):
            return
        a, b = (items[0] for items in pairs)
        if any(a[k] != b[k] for k in ('method', 'guard', 'scope', 'fragment')):
            return
        if a['method'] == 'st_reference' and a['ordinal'] != b['ordinal']:
            return
        source = a['source'].rpartition('.')[0]
        if b['source'].rpartition('.')[0] == source:
            return source

    def describe(self, commands, candidates):
        names = {c['target'].casefold() for c in commands} | {c['request'].casefold() for c in candidates}
        return [self.facts[name] for name in sorted(names) if name in self.facts]
