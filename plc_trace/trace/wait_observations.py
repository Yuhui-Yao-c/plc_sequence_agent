"""Replay step dwell intervals and their guard operands on recording-local clocks."""
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import groupby, pairwise
import math
from pathlib import Path
from statistics import median

from plc_trace.analysis.wait_conditions import leaves, operands, truth
from plc_trace.trace.exchange_observations import ExchangeObservations
from plc_trace.trace.write_observations import WriteObservations
from plc_trace.trace.external_releases import ExternalReleases, UNKNOWN
from plc_trace.trace.trace_to_pairs import (
    INTEGER_TYPES, NS_PER_MS, _find_tables, _prepare_parts, _sample_period, _specified_period, recording_rows,
)
from plc_trace.trace.trace_jump_analyzer import parse_trace


def numeric(cell, kind):
    if not cell:
        return None
    if kind == 'BOOL':
        return {'true': True, 'false': False, 'on': True, 'off': False, '1': True, '0': False}.get(cell.casefold().removeprefix('bool#'))
    try:
        value = int(cell) if kind in INTEGER_TYPES else float(cell)
        return value if isinstance(value, int) or math.isfinite(value) else None
    except (OverflowError, ValueError):
        return None


@dataclass
class Timeline:
    indices: list
    times: list
    estimated: list
    cuts: set
    columns: dict
    peer_runs: dict = field(default_factory=dict)
    signal_cuts: dict = field(default_factory=dict)

    def peer_at(self, name, pos):
        if name not in self.peer_runs:
            runs = []
            values = self.columns[name]
            for lo, hi in spans(values, self.cuts):
                starts = [lo, *(i for i in range(lo+1, hi) if values[i] != values[i-1]), hi]
                runs.extend((a, b, a != lo, b != hi) for a, b in pairwise(starts))
            self.peer_runs[name] = [r[0] for r in runs], runs
        starts, runs = self.peer_runs[name]
        i = bisect_right(starts, pos)-1
        if i < 0 or pos >= runs[i][1]:
            return {}
        a, b, observed_start, observed_end = runs[i]
        return dict(entered_at_index=self.indices[a] if observed_start else None,
                    entered_before_exit_ms=self.times[pos]-self.times[a] if observed_start else None,
                    next_value=self.columns[name][b] if observed_end else None,
                    next_index=self.indices[b] if observed_end else None,
                    next_after_exit_ms=self.times[b]-self.times[pos] if observed_end else None)


def resolve_columns(available, wanted, aliases):
    """Use exact, case-insensitive addresses or an unambiguous source selector alias."""
    by_name = defaultdict(list)
    for name in available:
        by_name[name.casefold()].append(name)
    result = {}
    for name in wanted:
        direct = by_name.get(name.casefold(), ())
        if len(direct) == 1:
            result[name] = direct[0]
        elif not direct:
            candidates = {raw for alias in aliases.get(name, ()) for raw in by_name.get(alias, ())}
            if len(candidates) == 1:
                result[name] = candidates.pop()
    return result


def spans(values, cuts):
    start = None
    for i, value in enumerate(values):
        valid = value is not None and not isinstance(value, bool) and value == int(value)
        if start is not None and (i in cuts or not valid):
            yield start, i
            start = None
        if valid and start is None:
            start = i
    if start is not None:
        yield start, len(values)


def signal_evidence(branch, frame, a, b):
    """Track the first observed satisfaction, intervening drops and the last two samples."""
    gate = branch.condition
    names = sorted(set(operands(gate)))
    present = [name for name in names if name in frame.columns]
    missing = sorted(set(names) - set(present))
    atoms = {atom.key(): atom for atom in leaves(gate)}
    tracks = {atom.text(): {'first': None, 'before_exit': None, 'at_exit': None,
                             'first_true_index': None, 'seen_false': False, 'seen_unknown': False}
              for atom in atoms.values()}
    def evaluate(pos):
        sample = {n: frame.columns[n][pos] for n in present}
        return sample, truth(gate, sample)

    _, first = evaluate(a)
    _, before = evaluate(b-1)
    _, last = evaluate(b)
    previous_state = None
    previous_gate = None
    released_at = None
    release_before = release_after = {}
    for pos in range(a, b+1) if present else (a,):
        state = tuple(frame.columns[n][pos] for n in present)
        if pos not in (a, b-1, b) and state == previous_state:
            continue
        sample = dict(zip(present, state))
        open_now = truth(gate, sample)
        if open_now is not True:
            released_at = None
        elif previous_gate is False:
            released_at = pos
            release_before, release_after = dict(zip(present, previous_state)), sample
        previous_state, previous_gate = state, open_now
        for atom in atoms.values():
            track = tracks[atom.text()]
            result = truth(atom, sample)
            if pos == a:
                track['first'] = result
            if pos == b-1:
                track['before_exit'] = result
            if pos == b:
                track['at_exit'] = result
            if result is True and track['first_true_index'] is None:
                track['first_true_index'] = frame.indices[pos]
            track['seen_false'] |= result is False
            track['seen_unknown'] |= result is None
    changed = []
    necessary_changes = []
    release_complete = False
    if released_at is not None:
        changed = [n for n in present if release_before[n] is not None and release_after[n] is not None
                   and release_before[n] != release_after[n]]
        if branch.report['guard_complete'] and not missing and all(
                release_before[n] is not None and release_after[n] is not None for n in present):
            release_complete = True
            necessary_changes = [n for n in changed if truth(gate, {**release_after, n: release_before[n]}) is False]
    if not branch.report['guard_complete']:
        status = 'incomplete_source_guard'
    elif released_at is not None:
        status = 'sampled_gate_release'
    elif before is True and last is True:
        status = 'already_open_at_previous_sample'
    elif last is False:
        status = 'closed_at_exit_sample'
    else:
        status = 'insufficient_samples'
    return dict(branch=branch.write.id, gate_at_first_sample=first, gate_before_exit=before, gate_at_exit=last,
                status=status, missing_channels=missing, conditions=tracks,
                release_index=frame.indices[released_at] if released_at is not None else None,
                release_ms=frame.times[released_at] if released_at is not None else None,
                release_fully_sampled=release_complete, changed_at_release=changed, necessary_sampled_changes=necessary_changes)


class RecordingReader:
    """Decode recording-local samples once for each consumer's selected channels."""

    def sysmac(self, path, period):
        tables, _ = _find_tables(path)
        specified = _specified_period(period)
        recordings, _ = _prepare_parts(tables, specified, auxiliary=True)
        for rec in recordings:
            parts = rec.parts
            mapping = resolve_columns(parts[0].channels, self.wanted, self.aliases)
            selected = self.channels & mapping.keys()
            self.recordings.append(dict(id=rec.recording_id, files=[p.path.name for p in parts],
                samples=sum(p.row_count for p in parts), channels=mapping))
            if not selected:
                continue
            interval, _ = _sample_period(parts, specified)
            if any(p.raw_range is None for p in parts) and (
                    not interval or parts[0].settings[1] not in ('', 'interval', 'cyclic', 'time')):
                raise ValueError(f'{rec.recording_id}: RawTime 精度不足，固定周期采集可指定 --sample-interval-ms')
            frame = Timeline([], [], [], set(), {key: [] for key in mapping})
            last_part = None
            for part, i, ns, estimated, gap, row, cols, _, _line in recording_rows(parts, interval, auxiliary=True):
                if last_part is not part:
                    readers = [(cols[raw], frame.columns[key]) for key, raw in mapping.items()]
                    last_part = part
                if gap:
                    frame.cuts.add(len(frame.indices))
                frame.indices.append(i)
                frame.times.append(round(ns / NS_PER_MS, 6))
                frame.estimated.append(estimated)
                for (column, kind), vector in readers:
                    vector.append(numeric(row[column].strip(), kind) if column < len(row) else None)
            self.replay(rec.recording_id, frame, selected)

    def native(self, recording, variables, gaps):
        mapping = resolve_columns(variables, self.wanted, self.aliases)
        self.recordings.append(dict(id=recording, channels=mapping))
        aligned = {}
        for key, raw in mapping.items():
            v = variables[raw]
            at = {}
            for t, value in zip(v['timestamps'], v['values']):
                # Several samples with one timestamp have no known inter-channel order.
                at[t] = None if t in at else value
            aligned[key] = at
        for channel in self.channels & mapping.keys():
            raw = mapping[channel]
            data = variables[raw]
            times = data['timestamps']
            vectors = {n: [at.get(t) for t in times] for n, at in aligned.items()}
            cuts = {g['right_index'] for g in gaps[raw]}
            extra = {}
            for key, source in mapping.items():
                extra[key] = {bisect_right(times, gap['left_ms']) for gap in gaps[source]}
            self.replay(recording, Timeline(range(len(times)), times, [False]*len(times), cuts, vectors, signal_cuts=extra), [channel])

    def run(self, path, period=None):
        path = Path(path)
        if path.is_file() and path.suffix.casefold() == '.trace':
            parse_trace(path, sample_interval_ms=period, on_record=self.native)
        else:
            self.sysmac(path, period)


class Observations(RecordingReader):
    def __init__(self, steps, emit, aliases=None, first_writes=None):
        self.steps = defaultdict(dict)
        self.totals = {}
        self.emit = emit
        self.recordings = []
        self.aliases = aliases or {}
        self.external = {}
        self.exchanges = {}
        self.first_writes = first_writes
        for step in steps:
            self.steps[step.channel][step.value] = step
            self.totals[step.channel, step.value] = dict(recordings_with_channel=0, segments=0,
                observed_exits=0, complete_dwells=0, sampled_release_events=0, observed_condition_waits=0, dwell_values=[], exit_counts=Counter(),
                gate_samples=Counter(), peer_at_exit=defaultdict(Counter))
        self.channels = self.steps.keys()
        self.wanted = set(self.channels)
        self.competitions = WriteObservations(
            ((e.write.channel, e.write.start, e.write.end), e.write.id, e.report.get('write_competition'))
            for step in steps for e in step.exits)
        self.wanted.update(self.competitions.tags)
        for step in steps:
            self.wanted.update(step.report['signal_writers'])
            self.wanted.update(step.report['peer_controllers'])
            if not step.report['unresolved_exits']:
                for e in step.exits:
                    replay = ExchangeObservations(e.report.get('retained_signals', ()))
                    if replay.routes:
                        self.exchanges[e.write.id] = replay
                        self.wanted.update(replay.tags)
                        self.totals[step.channel,step.value]['exchange_counts'] = Counter()
            facts = {e.write.id: e.report.get('reading') for e in step.exits}
            if any(f and f.get('rule') == 'external_task' for f in facts.values()):
                self.totals[step.channel,step.value]['device_release_counts'] = Counter()
                for dest in {e.write.end for e in step.exits}:
                    releases = ExternalReleases({e.write.id: facts[e.write.id] for e in step.exits if e.write.end == dest})
                    self.external[step.channel, step.value, dest] = releases
                    self.wanted.update(releases.tags)

    def replay(self, recording, frame, channels):
        for name in channels:
            values = frame.columns[name]
            for value in self.steps[name]:
                self.totals[name, value]['recordings_with_channel'] += 1
            for lo, hi in spans(values, frame.cuts):
                start = lo
                for value, indices in groupby(range(lo, hi), key=values.__getitem__):
                    end = start + sum(1 for _ in indices)
                    step = self.steps[name].get(value)
                    if step is not None:
                        self.segment(recording, frame, step, start, end, lo, hi)
                    start = end

    def segment(self, recording, frame, step, start, end, lo, hi):
        left, right = start == lo, end == hi
        total = self.totals[step.channel, step.value]
        total['segments'] += 1
        dest = None if right else int(frame.columns[step.channel][end])
        duration = None if left or right else round(frame.times[end]-frame.times[start], 6)
        if duration is not None:
            total['complete_dwells'] += 1
            total['dwell_values'].append(duration)
        gates = []
        peers = {}
        if not right:
            total['observed_exits'] += 1
            total['exit_counts'][dest] += 1
            for p in step.report['peer_controllers']:
                if p not in frame.columns:
                    continue
                v = frame.columns[p]
                peers[p] = dict(first=v[start], before_exit=v[end-1], at_exit=v[end], **frame.peer_at(p, end))
                if v[end] is not None:
                    total['peer_at_exit'][p][v[end]] += 1
            for branch in step.exits:
                if branch.write.end == dest:
                    item = signal_evidence(branch, frame, start, end)
                    gates.append(item)
                    total['gate_samples'][item['status']] += 1
            if any(item['status']=='sampled_gate_release' for item in gates):
                total['sampled_release_events'] += 1
            if not left and len(gates) == 1 and len(step.exits) == 1 and not step.report['unresolved_exits']:
                branch = step.exits[0].report
                if (not branch['competing_write'] and not branch['other_entry_writes'] and not branch['compatible_effects'] and
                        gates[0]['gate_at_first_sample'] is False and gates[0]['status'] == 'sampled_gate_release' and
                        gates[0]['release_fully_sampled']):
                    total['observed_condition_waits'] += 1
        device = {}
        if not (left or right) and (step.channel.casefold(), step.value, dest) in self.competitions.by_pair:
            samples = self.competitions.observe(frame, step.channel, end)
            device['competition_samples'] = samples
            total.setdefault('competition_counts', Counter()).update(s['status'] for s in samples)
        if 'exchange_counts' in total and not (left or right):
            writes = (self.first_writes((step.channel.casefold(), step.value, dest)) if self.first_writes
                      else [e.write.id for e in step.exits if e.write.end == dest])
            if len(writes) == 1 and (replay := self.exchanges.get(writes[0])):
                device['exchange_samples'] = replay.observe(frame, step.channel, end)
                total['exchange_counts'].update(s['status'] for s in device['exchange_samples'])
        if not right and 'device_release_counts' in total:
            releases = self.external.get((step.channel, step.value, dest))
            result = (releases.observe(frame, end) if releases and not left and not step.report['unresolved_exits']
                      and not any(e.report['other_entry_writes'] for e in step.exits if e.write.end == dest) else None)
            device['device_release'] = result or dict(route=UNKNOWN)
            total['device_release_counts'][device['device_release']['route']] += 1
        self.emit(dict(recording=recording, channel=step.channel, step=step.value, **device,
            first_index=frame.indices[start], first_ms=frame.times[start], last_index=frame.indices[end-1],
            exit_index=None if right else frame.indices[end], exit_ms=None if right else frame.times[end],
            to=dest, left_censored=left, right_censored=right, dwell_ms=duration,
            estimated_time=any(frame.estimated[start:end+(not right)]), peers=peers,
            direct_exit_candidates=gates))

    def run(self, path, period=None):
        super().run(path, period)
        for key, total in self.totals.items():
            durations = total.pop('dwell_values')
            total['dwell_ms'] = (dict(min=min(durations), median=median(durations), max=max(durations))
                                 if durations else None)
            step = self.steps[key[0]][key[1]]
            total['observation'] = ('condition_wait_sampled' if total['observed_condition_waits'] else
                                    'gate_release_sampled' if total['sampled_release_events'] else
                                    'step_exit_sampled' if total['observed_exits'] else
                                    'partial_dwell_only' if total['segments'] else 'step_not_observed')
            step.report['trace'] = total
        return self.recordings
