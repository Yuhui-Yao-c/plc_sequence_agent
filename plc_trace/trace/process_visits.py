"""Replay derived entry/leave events on a single cursor, recording and continuous span."""
import csv
import json
from collections import Counter, defaultdict, deque
from functools import lru_cache
from itertools import groupby
from pathlib import Path
from statistics import median

from plc_trace.analysis.atomic_boundaries import stable_id
from plc_trace.analysis.visit_regions import local_edges, visit_plans
from plc_trace.analysis.step_phases import without
from plc_trace.analysis.wait_conditions import factor, operands, required, truth
from plc_trace.source.source_expressions import source_condition
from plc_trace.trace.phase_replay import interval
from plc_trace.trace.wait_observations import RecordingReader, spans

PLAN_FILE = 'trace_process_stages.json'
VISIT_FILE = 'trace_process_visits.jsonl'


def reference_targets(path, *, preserve_order=False):
    if not path:
        return {}
    data = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError('人工判断终点须为从完整起步标签到整数列表的 JSON 对象')
    result = {}
    for label, values in data.items():
        channel, sep, number = label.rpartition('=')
        if not sep or not channel.strip() or not number.strip().lstrip('+-').isdigit():
            raise ValueError(f'无效的判断起步标签 {label}')
        key = f'{channel.strip().casefold()}={int(number)}'
        if key in result or not isinstance(values, list) or not values or any(type(v) is not int for v in values):
            raise ValueError(f'{label} 的判断终点须为非空整数列表且起步唯一')
        result[key] = list(dict.fromkeys(values)) if preserve_order else sorted(set(values))
    return result


def source_candidates(graph, plan, observed, limit=128, avoid=()):
    """Return one concrete local witness per possible option, ending before the next visit."""
    region = plan['decision']
    owner = graph.writes[plan['parent']['id']]
    stop = {plan['step'], region['step'], *region['internal']}
    paths, incomplete = {}, False
    uncertain = {int(n) for row in plan['unpaired'] if row['写点核对'] != '门控恒假'
                 for n in row['上游起步候选'].split('、') if n.lstrip('+-').isdigit()}
    for option in region['options']:
        seen = set()
        todo = deque([(option['end'], [option['id']])])
        while todo:
            val, path = todo.popleft()
            if val in avoid:
                continue
            if val == observed:
                paths[option['id']] = path
                break
            if val in seen or val in stop:
                continue
            seen.add(val)
            incomplete |= val in uncertain
            if len(seen) > limit:
                incomplete = True
                break
            edges = local_edges(graph, owner, val)
            if not edges and (graph.outgoing.get((owner.channel, val)) or graph.unresolved.get((owner.channel, val))):
                incomplete = True
            todo.extend((e.end, [*path, e.id]) for e in edges if e.end not in seen)
    return dict(paths=paths, search_incomplete=incomplete)


def unique_sample(outcomes, channel, before, after):
    outcome = outcomes.get((channel.casefold(), before, after), {})
    if outcome.get('state') == '分支已观测' and not outcome.get('pending_exits') and not outcome.get('unresolved'):
        return outcome.get('branch')


def other_write(plan, dest):
    return (any(e['target'] == dest for e in plan['entry_writes']) or
            any(row['写点核对'] != '门控恒假' and row['写入目标值'] in (None, '', dest)
                for row in plan['unpaired']))


def stats(values):
    return dict(count=len(values), min=min(values), median=median(values), max=max(values)) if values else dict(count=0, min=None, median=None, max=None)


class ProcessVisits(RecordingReader):
    def __init__(self, graph, plans, outcomes, aliases, emit, ledger=None):
        self.select = defaultdict(dict)
        self.ledger = ledger
        self.plans, self.outcomes = plans, outcomes
        self.aliases, self.emit, self.recordings = aliases, emit, []
        self.guards, self.selectors = {}, {}
        self.totals = {}
        self.wanted = set()
        for key, plan in plans.items():
            self.select[plan['channel']][plan['step']] = key
            guard = source_condition(plan['parent']['sample_guard'])
            self.guards[key] = guard
            self.wanted.update(operands(guard))
            if region := plan['decision']:
                exprs = {w['id']: factor(source_condition(w['sample_guard'])) for w in region['options']}
                shared = set.intersection(*(set(required(expr)) for expr in exprs.values()))
                self.selectors[key] = {tag: without(expr, shared) for tag, expr in exprs.items()}
                self.wanted.update(n for expr in self.selectors[key].values() for n in operands(expr))
            self.totals[key] = dict(visits=0, left_censored=0, right_censored=0, exits=Counter(),
                                    release_evidence=Counter(), timing_disagreements=0, first_outside=Counter(), windows=Counter(),
                                    decision_status=Counter(), reference_status=Counter(), parent_times=[], decision_times=[],
                                    reference_times=[], reference_same_window=0)
        self.channels = set(self.select)
        self.wanted.update(self.channels)
        self.paths = lru_cache(maxsize=4096)(
            lambda key, dest, avoid=(): source_candidates(graph, plans[key], dest, avoid=avoid))

    def replay(self, recording, frame, channels):
        for channel in channels:
            values = frame.columns[channel]
            for lo, hi in spans(values, frame.cuts):
                # Work in observed state runs. A stable value needs one entry in a decision's path.
                runs = []
                start = lo
                for val, samples in groupby(range(lo, hi), key=values.__getitem__):
                    end = start + sum(1 for _ in samples)
                    runs.append((int(val), start, end))
                    start = end
                for k, (value, a, b) in enumerate(runs):
                    key = self.select[channel].get(value)
                    if key is not None:
                        self.segment(recording, frame, key, runs, k, lo, hi)

    def segment(self, recording, frame, key, runs, k, lo, hi):
        plan, total = self.plans[key], self.totals[key]
        value, a, b = runs[k]
        left, right = a == lo, b == hi
        ident = stable_id('V', [recording, key, frame.indices[a]])
        row = dict(id=ident, plan=plan['id'], channel=plan['channel'], step=value, recording=recording,
                   first_index=frame.indices[a], last_index=frame.indices[b-1], left_censored=left, right_censored=right,
                   estimated_clock=any(frame.estimated[max(lo,a-1):min(hi,b+1)]), entry=None, leave=None, parent_time=None)
        total['visits'] += 1
        total['left_censored'] += left
        total['right_censored'] += right
        if not left:
            row['entry'] = dict(id=ident + '/in', index=frame.indices[a], ms=frame.times[a], previous=runs[k-1][0])
        if not right:
            dest = runs[k+1][0]
            tag = plan['parent']['id']
            supported = (not other_write(plan, dest) and unique_sample(self.outcomes, plan['channel'], value, dest) == tag)
            guard = self.guards[key]
            levels = [truth(guard, {n: frame.columns[n][p] for n in operands(guard) if n in frame.columns})
                      for p in (a, b-1, b)]
            reason = 'normal_write_supported' if supported else 'writer_unresolved'
            row['leave'] = dict(id=ident + '/out', index=frame.indices[b], ms=frame.times[b], to=dest,
                                cause=reason, guard_first_before_after=levels)
            total['release_evidence'][reason] += 1
            total['exits'][dest] += 1
            if not left:
                row['parent_time'] = interval(frame, a, b)
                timing = row['parent_time']
                if self.ledger is not None:
                    event = self.ledger.get((str(recording), key, frame.indices[b]))
                    timing['sample_clock_ms'] = timing['ms']
                    if event and event['to'] == dest and event['ms'] is not None:
                        # The raw endpoint ledger owns the public duration precision.
                        timing['ms'] = event['ms']
                        row['raw_exit_ms'] = event['timestamp']
                    else:
                        timing.update(ms=None, status='raw_event_unmatched')
                        total['timing_disagreements'] += 1
                if timing['ms'] is not None:
                    total['parent_times'].append(timing['ms'])
            if plan['decision']:
                outcome = self.follow(plan, key, frame, runs, k+1, row['leave'])
                row['decision'] = outcome
                total['decision_status'][outcome['status']] += 1
                if 'first_outside' in outcome:
                    total['first_outside'][outcome['first_outside']['value']] += 1
                    total['windows'][outcome['first_outside']['window']] += 1
                if outcome.get('time'):
                    total['decision_times'].append(outcome['time']['ms'])
                if ref := outcome.get('reference'):
                    total['reference_status'][ref['status']] += 1
                    timing = ref.get('time', {})
                    if timing.get('ms') is not None:
                        total['reference_times'].append(timing['ms'])
                    elif timing.get('status') == 'same_window':
                        total['reference_same_window'] += 1
        self.emit(row)

    def sampled_selector(self, key, frame, first, last):
        gates = self.selectors[key]
        tags = {n for expr in gates.values() for n in operands(expr)} & frame.columns.keys()
        stable = {}
        for tag in tags:
            values = frame.columns[tag]
            if (values[first] is not None and all(values[i] == values[first] for i in range(first+1, last+1))
                    and not any(first < cut <= last for cut in frame.signal_cuts.get(tag, ()))):
                stable[tag] = values[first]
        support = {tag: truth(expr, stable) for tag, expr in gates.items()}
        possible = [tag for tag, value in support.items() if value is not False]
        if len(possible) == 1 and support[possible[0]] is True:
            return dict(branch=possible[0], sampled=stable, first=frame.indices[first], last=frame.indices[last])

    def follow(self, plan, key, frame, runs, first, leave):
        region = plan['decision']
        inside = {*region['internal'], region['step']}
        options = {w['id'] for w in region['options']}
        event = dict(start_event=leave['id'], status='span_ended', path=[], time=None)
        start = runs[first][1]
        if targets := plan.get('reference_targets'):
            event['reference'] = dict(status='not_observed_in_visit')
        for i in range(first, len(runs)):
            val, pos, _ = runs[i]
            if val == plan['step']:
                event['status'] = 'parent_reentered'
                break
            event['path'].append([frame.indices[pos], val])
            if targets and val in targets and 'index' not in event['reference']:
                event['reference'] = dict(status='observed', value=val, index=frame.indices[pos], time=interval(frame, start, pos))
            if val in inside:
                continue
            window = 'same_window' if pos == start else 'later_window'
            witness = self.paths(key, val)
            if targets and 'index' not in event['reference'] and witness['paths'] and not witness['search_incomplete']:
                bypass = self.paths(key, val, tuple(targets))
                if not bypass['paths'] and not bypass['search_incomplete']:
                    event['reference']['status'] = 'required_on_normal_local_paths'
            event['first_outside'] = dict(value=val, index=frame.indices[pos], ms=frame.times[pos], window=window,
                                          offset_ms=round(frame.times[pos]-frame.times[start], 6), **witness)
            direct = (unique_sample(self.outcomes, plan['channel'], region['step'], val)
                      if i > first and runs[i-1][0] == region['step'] else None)
            # Stable branch discriminators narrow the normal alternatives. A skipped write
            # still lacks its own sampled timestamp even if the choice is supported.
            proof = self.sampled_selector(key, frame, pos-1 if direct else start-1, pos)
            if proof and proof['branch'] in witness['paths']:
                event['selector_support'] = proof
            uncertain_entry = any(other_write(plan, n) for n in inside)
            if (direct in options and not uncertain_entry and leave['cause'] == 'normal_write_supported' and not other_write(plan, val)
                    and not witness['search_incomplete'] and set(witness['paths']) == {direct}
                    and (not proof or proof['branch'] == direct)):
                event.update(status='sampled_choice', branch=direct, time=interval(frame, start, pos))
            else:
                event['status'] = ('boundary_unobserved' if witness['paths'] else
                                   'path_unresolved' if witness['search_incomplete'] else 'off_local_path')
            break
        if targets and event['status'] == 'span_ended' and 'index' not in event['reference']:
            event['reference']['status'] = 'censored'
        return event


def read_ledger(path, plans):
    result = {}
    with path.open(encoding='utf-8-sig', newline='') as stream:
        for row in csv.DictReader(stream):
            key = row['变量'].casefold() + '=' + row['from值']
            if key in plans and row['to值'].lstrip('+-').isdigit():
                tag = row['采集ID'], key, int(row['样本索引'])
                ms = row['有效停留ms']
                result[tag] = dict(to=int(row['to值']), ms=float(ms) if ms else None, timestamp=float(row['时间戳ms']))
    return result


def build_process_report(run, graph, observations, cached, names, notes, outcomes, path, period, *, events_file, reference=None, manual_ends=None):
    plans = visit_plans(graph, observations, cached, names, notes) if path else {}
    if reference and manual_ends:
        raise ValueError('人工终点文件只能选择主表计时或独立对照一种用途')
    references = reference_targets(manual_ends or reference, preserve_order=bool(manual_ends))
    for key in plans.keys() & references.keys():
        if plans[key]['decision']:
            plans[key]['reference_targets'] = references[key]
            if manual_ends:
                plans[key]['use_reference_end'] = True
    ledger = read_ledger(run / events_file, plans) if plans else {}
    with (run / VISIT_FILE).open('w', encoding='utf-8') as stream:
        reader = ProcessVisits(graph, plans, outcomes, cached.get('phase_aliases', {}),
                               lambda row: stream.write(json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n'), ledger)
        if plans:
            reader.run(path, period)
    for key, plan in plans.items():
        total = reader.totals[key]
        plan['parent_time'] = stats(total.pop('parent_times'))
        plan['decision_time'] = stats(total.pop('decision_times'))
        values = total.pop('reference_times')
        same_window = total.pop('reference_same_window')
        if plan.get('reference_targets'):
            plan['reference_time'] = dict(**stats(values), same_window=same_window)
        plan['trace'] = total
    unused = sorted(key for key in references if not plans.get(key, {}).get('decision'))
    (run / PLAN_FILE).write_text(json.dumps(dict(schema=1, plans=plans, unmatched_references=unused,
                                        recordings=reader.recordings), ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
    return dict(groups=len(plans), decisions=sum(bool(p['decision']) for p in plans.values()),
                visits=sum(p['trace']['visits'] for p in plans.values()), unmatched_references=unused,
                timing_disagreements=sum(p['trace']['timing_disagreements'] for p in plans.values()))
