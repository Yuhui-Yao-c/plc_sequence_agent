"""Reaching requests across sequence visits and independent reset networks.

The graph describes PLC program obligations. It never counts scans, assumes
a successful ENO, or treats shared memory as an external task completion.
"""
from collections import defaultdict

from plc_trace.analysis.boundary_logic import Expr, combine, compatible, negate
from plc_trace.analysis.branch_semantics import position, same_block
from plc_trace.analysis.feedback_successor import implies_at
from plc_trace.analysis.command_flow import watched_banks
from plc_trace.analysis.handshake_paths import acknowledgement, return_reading
from plc_trace.analysis.state_checks import groups
from plc_trace.analysis.wait_conditions import bool_test, leaves, replace_atoms, required
from plc_trace.capture.step_discovery import fixed_path
from plc_trace.source.ir.storage import Storage
from plc_trace.source.source_expressions import source_condition


def _public(writer):
    return {k:v for k,v in writer.items() if k != 'comment'}


def _covers(access, writer):
    """Same store, not just the same address or an adjacent XML line."""
    site = writer['source']
    if access['scope'] != site['scope'] or site.get('binding'):
        return False
    if access['kind'] in ('set','reset'):
        return (access['node'] == site.get('node') and access['line'] == site['source_line']
                and writer['operation'] == 'coil_'+access['kind'])
    return (access['kind'] == 'assignment' and access['offset'] == site.get('offset')
            and access['origin'] == site['source_line']
            and access['value'].casefold() == str(writer['value']).casefold())


def _has(gate, name, level, *, mandatory=True):
    atoms = required(gate).values() if mandatory else leaves(gate)
    return any(test and test[0].casefold() == name and test[1] is level
               for test in map(bool_test, atoms))


def _bypasses(edge, gate, request):
    """An exit arm can explicitly inhibit this write. Unknown ENO remains unknown."""
    options = []
    for atom in required(request).values():
        test = bool_test(atom)
        if not test or not _has(gate, test[0].casefold(), not test[1], mandatory=False):
            continue
        other = negate(atom)
        when = replace_atoms(gate, {atom.key():False, other.key():True})
        if compatible(when, edge.channel, edge.start, check_remaining=True):
            options.append(dict(selector=other.text(), remaining=when.text()))
    return options


def _inactive(source, reply, level):
    writer = source['writer']
    guard = source_condition(writer['guard'])
    contact = Expr('signal', (reply,))
    active = contact if level else negate(contact)
    # Treat opaque subexpressions as unconstrained. A contradiction in
    # the other contacts is still a valid necessary-condition proof.
    def possible(expr):
        return compatible(expr, writer['controller'], writer['step'], check_remaining=True)
    return possible(guard) and not possible(combine('and', guard, active))


def _history(index, edge, stop, limit=96):
    """Backward must analysis. Each edge is checked once, including diamond joins.

    The first relevant store kills older definitions. An unknown entry, cycle
    without a definition or a budget cut prevents universal coverage.
    """
    graph = index.index
    paths, reasons, stops = [], set(), []
    active, done = set(), set()

    def visit(step):
        if step in active:
            reasons.add('cycle_before_definition')
            return
        if step in done:
            return
        active.add(step)
        key = edge.channel, step
        entries = graph.incoming.get(key, ())
        if not entries or graph.entries.get(key):
            reasons.add('uncovered_entry')
        for prev in entries:
            if len(paths) >= limit:
                reasons.add('history_budget')
                break
            paths.append(prev.id)
            if prev.body != edge.body:
                reasons.add('different_writer_context')
                continue
            if not prev.complete or graph.unresolved.get((edge.channel, prev.start)):
                reasons.add('incomplete_predecessor')
            if not compatible(index.guards[prev.id], prev.channel, prev.start, check_remaining=True):
                reasons.add('infeasible_predecessor')
                continue
            match = stop(prev)
            if match is None:
                visit(prev.start)
            else:
                found, issues = match
                reasons.update(issues)
                stops.extend(found)
        active.remove(step)
        done.add(step)

    if graph.unresolved.get((edge.channel, None)):
        reasons.add('unresolved_cursor_write')
    visit(edge.start)
    return paths, stops, reasons


def _peer_consumption(index, writer, name, level):
    """Is the remote write preceded by a positive read on every incoming path?"""
    key = writer['controller'].casefold(), writer['step']
    releases = index.index.outgoing.get(key, ())
    if not releases or key[0] not in index.independent_cursors:
        return None
    control = source_condition(writer['guard'])
    if _has(control, name, level):
        return dict(writer=_public(writer), reads=[writer['source']], path=[], mandatory=True)
    def read(prev):
        gate = index.guards[prev.id]
        if _has(gate, name, level, mandatory=False):
            return [prev.id], set() if _has(gate, name, level) else {'optional_read'}
    paths, reads, issues = _history(index, releases[0], read)
    if not reads:
        return None
    if any(r.body != releases[0].body for r in releases) or releases[0].site['scope'] != writer['source']['scope']:
        issues.add('different_writer_context')
    return dict(writer=_public(writer), reads=reads, path=paths, mandatory=not issues, gaps=sorted(issues))


class RetainedSignals:
    def __init__(self):
        self.storage = Storage()
        self.by_exit = defaultdict(list)
        self.by_request = defaultdict(list)
        self.pending = []
        self.acknowledgements = {}
        self.publications = defaultdict(list)

    def build(self, root, index):
        requests = defaultdict(list)
        queries = []
        for tag, entries in index.writers.items():
            for writer in entries:
                if writer['level'] is not None:
                    requests[writer['controller'].casefold(), tag, not writer['level']].append(writer)
        alternatives = []
        for edge in index.index.writes.values():
            gate = index.guards[edge.id]
            for atom in required(gate).values():
                test = bool_test(atom)
                if test and fixed_path(test[0]) and (edge.channel, test[0].casefold(), test[1]) in requests:
                    queries.append((edge, *test))
            # Don't turn an OR operand into a necessary condition for the
            # established must-analysis. Inspect it on its own path instead.
            for branch in gate.args if gate.kind == 'and' else (gate,):
                if branch.kind != 'or' or len(branch.args) != 2:
                    continue
                for arm, other in (branch.args, branch.args[::-1]):
                    test, bypass = bool_test(arm), bool_test(other)
                    if (test and bypass and fixed_path(test[0]) and fixed_path(bypass[0])
                            and (edge.channel, test[0].casefold(), test[1]) in requests):
                        alternatives.append((edge, *test, other))
        contacts = {t[0].casefold() for gate in index.guards.values() for atom in leaves(gate)
                    if (t := bool_test(atom)) and fixed_path(t[0])}
        watched = {name.casefold() for _,name,_ in queries} | watched_banks(index)
        watched.update(name.casefold() for _, name, _, _ in alternatives)
        watched.update(bool_test(b)[0].casefold() for _, _, _, b in alternatives)
        self.storage.monitor_members = {n.casefold() for gate in index.guards.values()
                                        for _, _, group in groups(gate) for n in group.values()}
        watched.update(self.storage.monitor_members)
        self.storage.read(root, index, watched, contacts)
        for edge, name, level, bypass in alternatives:
            self.pending.append((edge, self._resolve(index, edge, name, level), bypass))
        for edge, name, level in queries:
            record = self._resolve(index, edge, name, level)
            if record:
                if any(w.get('after_exit') for w in index.writers[name.casefold()]):
                    self.pending.append((edge, record, None))
                self.by_exit[edge.id].append(record)
                for source in record['requests']:
                    self.by_request[source['exit']].append(dict(signal=name, observation=edge.id,
                        bypasses=source['bypasses'], status=record['status']))

    def link_paths(self, index):
        """Check alternative branches only after mappings and external ports are bound."""
        for edge, flow, bypass in self.pending:
            path = flow and acknowledgement(index, self.storage, edge, flow, bypass)
            if path and (fact := return_reading(index, edge, path)):
                self.acknowledgements[edge.id] = fact
                for request in flow['requests']:
                    self.publications[request['exit']].append(path)
        self.pending.clear()

    def continuous_release(self, edge, name, level):
        """A parallel unconditional store invalidates an exclusive peer attribution."""
        return any(f['signal'].casefold() == name.casefold() and f['required_level'] is level
                   and 'continuous_release' in f['gaps'] for f in self.by_exit.get(edge.id, ()))

    def _resolve(self, index, edge, name, level):
        key = name.casefold()
        writes = index.writers[key]
        local = defaultdict(list)
        for w in writes:
            if w['controller'].casefold() == edge.channel:
                local[w['step']].append(w)

        def issued(prev):
            stores = local.get(prev.start)
            if not stores:
                return None
            possible, issues = [], set()
            gate = index.guards[prev.id]
            for w in stores:
                control = source_condition(w['guard'])
                if w.get('wired_exits') and prev.site.get('source_id') not in w['wired_exits']:
                    issues.add('different_wired_exit')
                    continue
                if w['level'] is None or w['level'] is level:
                    issues.add('intervening_write')
                    continue
                if not compatible(combine('and', gate, control), prev.channel, prev.start, check_remaining=True):
                    issues.add('exclusive_request')
                    continue
                if not w['guard_complete']:
                    issues.add('unresolved_request_enable')
                elif not implies_at(gate, control, prev.channel, prev.start):
                    issues.add('conditional_request')
                if not same_block(w['source'], prev.site) or position(w['source']) >= position(prev.site):
                    issues.add('unproved_request_order')
                excludes = _bypasses(prev, gate, control)
                if excludes:
                    issues.add('request_bypass')
                possible.append(dict(writer=_public(w), exit=prev.id, bypasses=excludes,
                                     dispatch='case_arm' if prev.dispatch else 'network',
                                     wired_after_exit=bool(w.get('wired_exits'))))
            if not possible:
                issues.add('uncovered_entry')
            return possible, issues

        path, sources, gaps = _history(index, edge, issued)
        if not sources:
            return
        if not edge.complete or not compatible(index.guards[edge.id], edge.channel, edge.start):
            gaps.add('incomplete_observation')
        if any(_has(index.guards[p.id], key, level)
               for p in index.index.incoming.get((edge.channel, edge.start), ())):
            gaps.add('level_already_checked')
        if local.get(edge.start):
            gaps.add('observation_step_write')
        if any(p['writer']['source'].get('binding') for p in sources):
            gaps.add('unresolved_reference')
        if index.operand_type(name, edge.site) != 'BOOL':
            gaps.add('unresolved_storage_type')
        peers = []
        for w in writes:
            if w['controller'].casefold() == edge.channel:
                continue
            if w['level'] is not level:
                gaps.add('other_producer')
                continue
            consumer = _peer_consumption(index, w, key, not level)
            if consumer:
                peers.append(consumer)
            if not consumer or not consumer['mandatory']:
                gaps.add('unproved_peer_read')
            if not w['guard_complete']:
                gaps.add('unresolved_peer_enable')
        accesses = self.storage.accesses(key)
        extra = [a for a in accesses if not any(_covers(a, w) for w in writes)]
        if any(not any(_covers(a, w) for a in accesses) for w in writes):
            gaps.add('unmatched_store')
        if any(w['level'] is level or w['level'] is None for group in local.values() for w in group):
            gaps.add('local_release')
        if extra:
            gaps.add('additional_access')
        for access in extra:
            if (access['target'].casefold() == key and access['kind'] == 'assignment'
                    and access['guard'] == 'TRUE'
                    and access['value'].upper() in (('TRUE','BOOL#TRUE') if level else ('FALSE','BOOL#FALSE'))):
                gaps.add('continuous_release')
            if access['kind'] in ('indexed_write','unresolved_fragment','address_taken','call_argument'):
                gaps.add(access['kind'])
        order = index.actuators.program.order_between
        for peer in peers:
            locations = [index.index.writes[r].site if isinstance(r, str) else r for r in peer['reads']]
            peer['request_to_read'] = [dict(request=s['exit'], read=n,
                **order(s['writer']['source'], reader)) for s in sources for n, reader in enumerate(locations)]
            peer['release_to_check'] = order(peer['writer']['source'], edge.site)
        replies = self._routes(index, key, level, extra, sources, edge)
        if replies:
            gaps.add('external_semantics_unverified')
            if any(r['alternatives'] for r in replies):
                gaps.add('alternative_release')
            if any(r['other_accesses'] for r in replies):
                gaps.add('reply_access_not_exclusive')
        if not peers and not replies and not extra:
            return
        if len({p['writer']['controller'].casefold() for p in peers}) > 1:
            gaps.add('multiple_consumers')
        return dict(signal=name, required_level=level, incoming=path, requests=sources, peers=peers,
                    other_accesses=extra, exchanges=replies, gaps=sorted(gaps),
                    status='peer_release' if peers and not gaps else 'candidate',
                    observation=edge.id, visibility='program_order_only')

    def _routes(self, index, key, level, extra, sources, edge):
        """Link addresses by actual reset wiring, never by equal array indices."""
        routes = []
        out = [c for c in self.storage.copies.get(key, ()) if c['direction']=='publish']
        if not out:
            return routes
        for access in extra:
            if access['target'].casefold() != key:
                continue
            if access['kind'] == 'assignment':
                if access.get('value','').upper() not in (('TRUE','BOOL#TRUE') if level else ('FALSE','BOOL#FALSE')):
                    continue
            elif access['kind'] != ('set' if level else 'reset'):
                continue
            for arm in access['arms']:
                if arm['kind'] != 'contact':
                    continue
                reply = arm['signal'].casefold()
                inp = [c for c in self.storage.copies.get(reply, ()) if c['direction']=='sample']
                if reply == key or not inp:
                    continue
                other = [w for w in self.storage.accesses(reply)
                         if not any(w['kind'] == 'assignment' and w['scope'] == c['scope'] and w['line'] == c['line']
                                    and w['target'].casefold() == reply and w['value'].casefold() == c['mapped'].casefold()
                                    for c in inp)]
                alternatives = [a for a in access['arms'] if a != arm]
                inactive = all(_inactive(s, reply, arm['level']) for s in sources)
                order = index.actuators.program.order_between
                stages = dict(reset_to_check=order(access, edge.site))
                # No Cartesian product of unrelated copies. Keep each possible
                # binding, but only compose the unique publish/sample route.
                if len(out) == len(inp) == 1:
                    stages.update(request_to_publish=[dict(request=s['exit'],
                        **order(s['writer']['source'], out[0])) for s in sources],
                        publish_to_sample=order(out[0], inp[0]), sample_to_reset=order(inp[0], access))
                reasons = ['external_response_not_identified']
                if any(s['bypasses'] for s in sources):
                    reasons.append('request_bypass')
                if any(s['writer']['guard_complete'] is False for s in sources):
                    reasons.append('unresolved_request_enable')
                if any(relation['min_task_boundaries'] is None
                       for group in stages.values() for relation in (group if isinstance(group, list) else [group])):
                    reasons.append('incomplete_stage_order')
                if alternatives:
                    reasons.append('alternative_reset')
                if other:
                    reasons.append('multiple_reply_accesses')
                if not inactive:
                    reasons.append('preexisting_reply_possible')
                if len(out) != 1 or len(inp) != 1:
                    reasons.append('ambiguous_transport')
                if any(c['guard'] != 'TRUE' for c in out + inp):
                    reasons.append('conditional_transfer')
                routes.append(dict(outbound=out, inbound=inp, reply=arm['signal'], reply_level=arm['level'],
                                   stage_order=stages, freshness_gaps=reasons,
                                   reset_line=access['line'], alternatives=alternatives, other_accesses=other,
                                   series=arm.get('series',''),
                                   inactive_required_on_request=inactive,
                                   distinct_bases=len(out)==len(inp)==1 and out[0]['base_address'] != inp[0]['base_address'],
                                   request_task=index.actuators.program.schedule(sources[0]['writer']['source']['program']),
                                   reset_task=index.actuators.program.schedule(access['program']),
                                   fresh_reply_proven=False))
        return routes
