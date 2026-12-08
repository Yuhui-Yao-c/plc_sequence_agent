"""Attribute step-local times only to sampled boundaries of a supported source exit."""
from collections import Counter, defaultdict
from itertools import groupby
import json
from pathlib import Path
from statistics import median

from plc_trace.analysis.step_phases import capture_boundaries
from plc_trace.analysis.wait_conditions import operands, truth
from plc_trace.source.source_expressions import source_condition
from plc_trace.trace.wait_observations import RecordingReader, spans

PLAN_FILE = 'trace_step_phases.json'
VISIT_FILE = 'trace_phase_visits.jsonl'


def association(outcome):
    if outcome.get('unresolved') or outcome.get('pending_exits'):
        return None, 'ambiguous'
    if outcome.get('branch'):
        return outcome['branch'], 'direct'
    origin = outcome.get('origin', {})
    if (outcome.get('state') != '端点间存在中间步' or
            any(origin.get(k) for k in ('other_routes', 'local_search_limited', 'entry_writers', 'intermediate_writers'))):
        return None, 'ambiguous'
    routes = origin.get('routes', ())
    if not routes or any(not r['hops'] for r in routes):
        return None, 'ambiguous'
    first = {ident for r in routes for ident in r['hops'][0]}
    return (first.pop(), 'source_first_hop') if len(first) == 1 else (None, 'ambiguous')


def interval(frame, start, end):
    """Each observed event falls after its preceding sample and at or before its sample."""
    sample = round(frame.times[end]-frame.times[start], 6)
    lower = max(0, round(frame.times[end-1]-frame.times[start], 6))
    upper = round(frame.times[end]-frame.times[start-1], 6)
    return dict(ms=sample if start != end else None, lower_ms=lower, upper_ms=upper,
                start_index=frame.indices[start], end_index=frame.indices[end],
                status='sampled' if start != end else 'same_window')


def zero(frame, pos):
    return dict(ms=0, lower_ms=0, upper_ms=0, status='already_ready',
                start_index=frame.indices[pos], end_index=frame.indices[pos])


class VisitSignals:
    def __init__(self, frame, end):
        self.frame, self.end = frame, end
        self.cache = {}

    def value(self, expr, i):
        return truth(expr, {name: self.frame.columns[name][i] for name in operands(expr)
                            if name in self.frame.columns})

    def edge(self, expr, start):
        """A stable release visible before leaving the parent. No carry or interpolation."""
        key = expr, start
        if key not in self.cache:
            cut = any(start <= i < self.end for name in operands(expr)
                      for i in self.frame.signal_cuts.get(name, ()))
            high, reason = None, 'boundary_not_seen'
            if cut:
                reason = 'sample_gap'
            else:
                for i in range(start, self.end):
                    level = self.value(expr, i)
                    if level is None or (high is not None and not level):
                        high, reason = None, 'missing_signal' if level is None else 'signal_withdrawn'
                        break
                    if level and high is None:
                        high, reason = i, 'sampled'
            self.cache[key] = high, reason
        return self.cache[key]


class PhaseTiming:
    def __init__(self, plan):
        self.plan = plan
        self.gates = {k: source_condition(plan[k]) for k in ('mode', 'before', 'after', 'remaining')}
        self.feedback = [(source_condition(c['feedback']), source_condition(c['ready_when']) if c['ready_when'] else None)
                         for c in plan['commands']]
        self.participation = [source_condition(c.get('when','TRUE')) for c in plan['commands']]
        self.base_required = {n for expr in [*self.gates.values(), *self.participation] for n in operands(expr)}
        self.required = self.base_required.copy()
        if not plan.get('process_hold'):
            self.required.update(n for d, _ in self.feedback for n in operands(d))
        self.other_writers = [[source_condition(w['guard']) if w['complete'] else None
                               for w in c.get('other_writers', ())] for c in plan['commands']]
        self.hold_writers = [source_condition(w['guard']) if w['complete'] else None
                             for w in plan.get('process_hold', {}).get('other_writers', ())]
        self.concurrent = [guard for group in self.other_writers for guard in group] + self.hold_writers
        self.optional = {n for expr in [*(r for _, r in self.feedback), *self.concurrent] if expr for n in operands(expr)}

    def measure(self, frame, a, b, relation):
        phases = {p['role']: {'status': 'boundary_not_seen'} for p in self.plan['phases']}
        # With an unsampled mode a caller needs to know which optional feedback
        # would be required. Refine this set after participation is resolved.
        missing = sorted(self.required-frame.columns.keys())
        def stop(status):
            for role in phases:
                phases[role] = {'status': status}
            return phases, missing, None
        if self.plan.get('process_hold') and relation != 'direct':
            return stop('unobserved_source_exit')
        signals = VisitSignals(frame, b)
        active = []
        for i, predicate in enumerate(self.participation):
            level = signals.value(predicate,a)
            if level is None:
                return stop('missing_signal')
            if predicate.kind != 'const' and any(
                    signals.value(predicate,j) is not level or
                    any(j in frame.signal_cuts.get(n, ()) for n in operands(predicate)) for j in range(a,b)):
                return stop('participation_changed')
            if level:
                active.append(i)
        feedback = [self.feedback[i] for i in active]
        if not self.plan.get('process_hold'):
            missing = sorted((self.base_required | {n for d,_ in feedback for n in operands(d)})-frame.columns.keys())
        if relation != 'direct':
            # A sampled later state cannot date an intermediate write. A unique
            # first hop can support boundaries visible strictly inside the parent.
            if missing or relation != 'source_first_hop' or any(signals.value(expr,b-1) is not True for expr in
                    [*self.gates.values(), *(d for d,_ in feedback)]):
                return stop('missing_signal' if missing else 'unobserved_source_exit')
        mode, status = signals.edge(self.gates['mode'], a)
        if mode != a:
            return stop('missing_signal' if status == 'missing_signal' else 'enable_interrupted')
        enabled, why = signals.edge(self.gates['before'], a)
        if enabled is None:
            return stop(why)
        if 'before' in phases:
            if enabled == a and signals.value(self.gates['before'], a-1) is True:
                phases['before'] = zero(frame, a)
            else:
                phases['before'] = interval(frame, a, enabled)
        for guard in [g for i in active for g in self.other_writers[i]] + self.hold_writers:
            if guard is None:
                return stop('owner_unverified')
            for i in range(enabled,b):
                level = signals.value(guard,i)
                if level is True:
                    return stop('concurrent_writer')
                if level is None or any(i in frame.signal_cuts.get(n, ()) for n in operands(guard)):
                    return stop('owner_unverified')
        if self.plan.get('process_hold'):
            # The process ends at the observed step change. Device readiness only starts its dwell.
            return {'action': interval(frame, enabled, b)}, [], None
        completions = []
        terminal_completion = False
        for signal, ready in feedback:
            pos, why = signals.edge(signal, enabled)
            if pos is None and why == 'boundary_not_seen' and relation == 'direct':
                # The necessary contact was false at the last in-step sample.
                # The unique write proves an intervening release, not its timestamp.
                pos, terminal_completion = b, True
            if pos is None:
                phases['action'] = {'status': why}
                if 'after' in phases:
                    phases['after'] = {'status': why}
                return phases, missing, None
            if pos == enabled and signals.value(signal, enabled-1) is not False:
                if ready is None or signals.value(ready, enabled) is not True:
                    phases['action'] = {'status': 'stale_feedback'}
                    if 'after' in phases:
                        phases['after'] = {'status': 'stale_feedback'}
                    return phases, missing, None
            completions.append(pos)
        done = max(completions)
        phases['action'] = interval(frame, enabled, done)
        if terminal_completion:
            phases['action'].update(ms=None, status='exit_window')
        release = done
        if 'after' in phases:
            granted, why = signals.edge(self.gates['after'], a)
            terminal_grant = granted is None and why == 'boundary_not_seen' and relation == 'direct'
            if terminal_grant:
                granted = b
            if granted is None:
                phases['after'] = {'status': why}
                return phases, missing, None
            release = max(done, granted)
            if granted < done or (granted == done == a and signals.value(self.gates['after'], a-1) is True):
                phases['after'] = zero(frame, done)
            else:
                phases['after'] = interval(frame, done, granted)
                if terminal_grant or terminal_completion:
                    phases['after'].update(ms=None, status='same_window' if done==granted else 'exit_window')
        if relation != 'direct':
            return phases, missing, None
        # Unattributed time contains other conditions and sampling/scan response.
        # It belongs to this complete visit only; never extend the wait to the exit.
        tail = interval(frame, release, b)
        if release == b:
            tail.update(ms=None, status='exit_window')
        tail['remaining_guard_before_exit'] = signals.value(self.gates['remaining'], b-1)
        if tail['remaining_guard_before_exit'] is False:
            tail['status'] = 'residual_gate_unseen'
        return phases, missing, tail


class PhaseReplay(RecordingReader):
    def __init__(self, plans, outcomes, aliases, emit):
        self.timing = {k: PhaseTiming(p) for k, p in plans.items() if p['phases']}
        self.steps = defaultdict(lambda: defaultdict(list))
        for key, timer in self.timing.items():
            p = timer.plan
            self.steps[p['channel']][p['step']].append(key)
        self.channels = self.steps.keys()
        self.wanted = set(self.channels)
        for timer in self.timing.values():
            self.wanted.update(timer.required | timer.optional)
        self.recordings, self.aliases, self.emit = [], aliases, emit
        self.outcomes = {k: association(v) for k, v in outcomes.items()}
        self.stats = defaultdict(lambda: dict(complete=Counter(), excluded=Counter(), missing=Counter(),
                                              values=defaultdict(list), status=defaultdict(Counter)))

    def replay(self, recording, frame, channels):
        for name in channels:
            values = frame.columns[name]
            for lo, hi in spans(values, frame.cuts):
                a = lo
                for step, group in groupby(range(lo, hi), key=values.__getitem__):
                    b = a + sum(1 for _ in group)
                    ids = self.steps[name].get(step)
                    if ids:
                        dest = None if b == hi else int(values[b])
                        key, relation = self.outcomes.get((name.casefold(), step, dest), (None, 'ambiguous'))
                        row = dict(recording=recording, channel=name, step=int(step), to=dest,
                                   first_index=frame.indices[a], first_ms=frame.times[a],
                                   exit_index=None if b == hi else frame.indices[b],
                                   exit_ms=None if b == hi else frame.times[b],
                                   estimated=any(frame.estimated[max(lo,a-1):min(hi,b+1)]),
                                   relation=relation, branch=key)
                        if a == lo or b == hi or key not in ids:
                            reason = 'censored' if a == lo or b == hi else 'unassigned_exit'
                            row.update(status=reason, candidate_branches=ids)
                            for ident in ids:
                                self.stats[ident]['excluded'][reason] += 1
                        else:
                            phases, missing, tail = self.timing[key].measure(frame, a, b, relation)
                            row.update(dwell_ms=round(frame.times[b]-frame.times[a],6), phases=phases,
                                       missing=missing, residual=tail)
                            if any(v['status']=='owner_unverified' for v in phases.values()):
                                row['ownership_channels_missing'] = sorted({n for expr in self.timing[key].concurrent
                                    if expr for n in operands(expr)} - frame.columns.keys())
                            stat = self.stats[key]
                            stat['complete'][relation] += 1
                            stat['missing'].update(missing)
                            for role, item in phases.items():
                                stat['status'][role][item['status']] += 1
                                if item.get('ms') is not None:
                                    stat['values'][role].append(item['ms'])
                        self.emit(row)
                    a = b


def build_phase_report(run, plans, admitted, outcomes, aliases, path, period):
    selected = {k: plans[k] for k in admitted if k in plans}
    run = Path(run)
    with (run/VISIT_FILE).open('w', encoding='utf-8') as stream:
        replay = PhaseReplay(selected, outcomes, aliases,
                             lambda row: stream.write(json.dumps(row, ensure_ascii=False, separators=(',', ':'))+'\n'))
        if path and replay.timing:
            replay.run(path, period)
    for key, plan in selected.items():
        stat = replay.stats[key]
        timer = replay.timing.get(key)
        owner_tags = sorted({n for expr in timer.concurrent if expr for n in operands(expr)}) if timer else []
        plan = {**plan, 'ownership_channels': owner_tags, 'visits': dict(stat['complete']), 'excluded': dict(stat['excluded']),
                'missing': sorted(stat['missing']), 'phases': list(capture_boundaries(plan, f"{plan['channel']}={plan['step']}",
                                                  f"{plan['channel']}={plan['to']}"))}
        for phase in plan['phases']:
            role = phase['role']
            values = stat['values'][role]
            phase.update(timed=len(values), median_ms=median(values) if values else None,
                         status=dict(stat['status'][role]))
        selected[key] = plan
    (run/PLAN_FILE).write_text(json.dumps(dict(schema=2, branches=selected, recordings=replay.recordings),
                                         ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
    return dict(source_exits=len(selected), phases=sum(len(p['phases']) for p in selected.values()),
                review_exits=sum(bool(p['review']) for p in selected.values()))
