"""Evidence for the first source write of each observed visit; never allocate parent dwell to it."""
from collections import Counter, defaultdict
import json
from itertools import pairwise

from plc_trace.analysis.step_phases import without
from plc_trace.analysis.wait_conditions import factor, operands, required, truth
from plc_trace.source.source_expressions import source_condition
from plc_trace.trace.phase_replay import association
from plc_trace.trace.exchange_observations import ExchangeObservations, peer_window
from plc_trace.trace.external_releases import ExternalReleases, UNKNOWN
from plc_trace.trace.wait_observations import RecordingReader
from plc_trace.trace.write_observations import WriteObservations


def first_writes(outcome):
    branch, _ = association(outcome)
    if branch:
        return (branch,)
    origin = outcome.get('origin', {})
    if (outcome.get('state') not in ('端点已见，分支待辨', '端点间存在中间步')
            or outcome.get('pending_exits') or outcome.get('unresolved')
            or any(origin.get(x) for x in ('other_routes','local_search_limited','entry_writers','intermediate_writers'))):
        return ()
    routes = origin.get('routes', ())
    if not routes or any(r['kind'] not in ('直接写步', '同段连续写步') or not r['hops'] for r in routes):
        return ()
    return tuple(sorted({key for r in routes for key in r['hops'][0]}))


def route_difference(origin):
    paths = [r['steps'] for r in origin.get('routes', ())]
    if len(paths) < 2:
        return ''
    for i, targets in enumerate(zip(*paths)):
        if i and len(set(targets)) > 1:
            return f"候选路径在 {paths[0][i-1]} 步分流至 " + '、'.join(str(k) for k in sorted(set(targets)))
    return ''


class BranchVisits(RecordingReader):
    def __init__(self, outcomes, profiles, aliases, blocked=(), step_kinds=None, program_exits=None):
        self.first = {}
        self.gates = {}
        self.channels = set()
        self.wanted = set()
        self.recordings, self.aliases = [], aliases
        self.samples = {}
        self.counts = defaultdict(Counter)
        self.support = defaultdict(Counter)
        self.external = {}
        self.external_samples = {}
        self.exchanges = {}
        self.exchange_samples = {}
        self.peer_paths = {}
        self.peer_samples = {}
        self.peer_lags = defaultdict(Counter)
        self.competition_samples = {}
        self.competitions = WriteObservations(
            (((e['channel'].casefold(), e['start'], e['end']), k, e['write_competition'])
             for k, e in (program_exits or {}).items() if e.get('write_competition')), outcomes)
        self.channels.update(k[0] for k in self.competitions.by_pair)
        self.wanted.update(self.competitions.tags)
        self.device_steps = {key for key, step in (step_kinds or {}).items()
                             if any((e.get('reading') or {}).get('rule') == 'external_task'
                                    for e in step.get('exit_kinds', {}).values())}
        for key, outcome in outcomes.items():
            first = first_writes(outcome)
            if (key[0], None) in blocked or key[:2] in blocked:
                first = ()
            self.first[key] = first
            if len(first) == 1 and program_exits:
                outlet = program_exits.get(first[0], {})
                replay = ExchangeObservations(outlet.get('retained_signals', ()))
                if replay.routes:
                    self.exchanges[key] = replay
                    self.channels.add(key[0])
                    self.wanted.update(replay.tags)
            start = f'{key[0]}={key[1]}'
            if len(first) == 1:
                step = (step_kinds or {}).get(start, {})
                reading = step.get('exit_kinds', {}).get(first[0], {}).get('reading') or {}
                link = reading.get('handshake')
                if link and link.get('peer_end') is not None:
                    peer = link['peer']['writer']['controller']
                    self.peer_paths[key] = (peer, link['peer_end'])
                    self.channels.add(key[0])
                    self.wanted.add(peer)
            if start in self.device_steps and first:
                facts = step_kinds[start]['exit_kinds']
                releases = ExternalReleases({k: facts.get(k, {}).get('reading') for k in first})
                if releases.paths:
                    self.external[key] = releases
                    self.channels.add(key[0])
                    self.wanted.update(releases.tags)
            if len(first) < 2 or any(i not in profiles or profiles[i]['competing'] for i in first):
                continue
            controls = {i: factor(source_condition(profiles[i]['guard'])) for i in first}
            shared = set.intersection(*(set(required(expr)) for expr in controls.values()))
            # A source path to this endpoint has already been observed. Only the
            # predicates that distinguish its possible first writes can select one.
            gates = {i: without(expr, shared) for i, expr in controls.items()}
            if len({g.key() for g in gates.values()}) < 2:
                continue
            self.gates[key] = gates
            self.channels.add(key[0])
            self.wanted.update(n for g in gates.values() for n in operands(g))
        self.wanted.update(self.channels)

    def replay(self, recording, frame, channels):
        for name in channels:
            values = frame.columns[name]
            for i, (start, end) in enumerate(pairwise(values), 1):
                key = name.casefold(), start, end
                if start == end or i in frame.cuts or frame.times[i] <= frame.times[i-1]:
                    continue
                if key in self.competitions.by_pair:
                    self.competition_samples[(*key, str(recording), frame.indices[i])] = (
                        self.competitions.observe(frame, name, i))
                if key in self.peer_paths:
                    self.peer_samples[(*key, str(recording), frame.indices[i])] = peer_window(
                        frame, name, i, *self.peer_paths[key])
                if key in self.exchanges:
                    self.exchange_samples[(*key, str(recording), frame.indices[i])] = (
                        self.exchanges[key].observe(frame, name, i))
                if key in self.external and (result := self.external[key].observe(frame, i)):
                    self.external_samples[(*key, str(recording), frame.indices[i])] = result
                if key not in self.gates:
                    continue
                gates = self.gates[key]
                tags = {tag for expr in gates.values() for tag in operands(expr)}
                # Only synchronized, equal readings on both sides of the exit
                # window can support a discriminator. Missing/changed inputs stay unknown.
                stable = {}
                for tag in tags & frame.columns.keys():
                    a, b = frame.columns[tag][i-1:i+1]
                    if i not in frame.signal_cuts.get(tag, ()) and a is not None and a == b:
                        stable[tag] = a
                if not stable:
                    continue
                levels = {ident: truth(guard, stable) for ident, guard in gates.items()}
                possible = [ident for ident, level in levels.items() if level is not False]
                if len(possible) == 1 and levels[possible[0]] is True:
                    proof = '、'.join(f'{t}={stable[t]}' for t in sorted(stable))
                    self.samples[(*key, str(recording), frame.indices[i])] = (possible[0], proof)

    def peer_summary(self, key, total):
        if key not in self.peer_paths or not total:
            return ''
        lags = self.peer_lags[key]
        name, end = self.peer_paths[key]
        if not lags:
            return f'未取得 {name} 变为 {end} 的唯一同步样本，保留源码归属'
        lo, hi = min(lags), max(lags)
        span = f'{lo:g}' if lo == hi else f'{lo:g}～{hi:g}'
        timing = '与本侧跳变在同一采样点' if hi == 0 else f'比本侧跳变早 {span} ms'
        return (f'完整计时中 {sum(lags.values())}/{total} 次可对齐 {name} 变为 {end}，'
                f'{timing}。仅核对步号时序，未据此判定复位原因')

    def event(self, key, row):
        candidates = self.first.get(key, ())
        if len(candidates) == 1:
            kind, ident, proof = '源码唯一路径首写点', candidates[0], ''
        else:
            sample = self.samples.get((*key, str(row.get('采集ID') or '1'), row['样本索引']))
            if sample and row.get('计时状态') == '完整':
                ident, proof = sample
                kind = '退出窗口两侧采样支持'
                self.support[key][ident] += 1
            else:
                kind, ident, proof = '分支待辨', '', ''
        self.counts[key][kind] += 1
        ref = (*key, str(row.get('采集ID') or '1'), row['样本索引'])
        complete = row.get('计时状态') == '完整'
        result = self.external_samples.get(ref) if complete else None
        exchange = self.exchange_samples.get(ref) if complete else None
        if complete and key in self.peer_paths:
            peer = self.peer_samples.get(ref)
            if peer:
                exchange = [*(exchange or ()), peer]
                if peer['status'] == 'one_peer_change':
                    self.peer_lags[key][peer['lead_ms']] += 1
        competing = self.competition_samples.get(ref) if complete else None
        route = UNKNOWN if f'{key[0]}={key[1]}' in self.device_steps else ''
        return {'首写点依据': kind, '首写点': ident, '判别信号': proof,
                '请求回执采样': json.dumps(exchange, ensure_ascii=False, separators=(',', ':')) if exchange else '',
                '竞争写入采样': json.dumps(competing, ensure_ascii=False, separators=(',', ':')) if competing else '',
                '设备任务放行': result['route'] if result else route,
                '设备放行依据': (result['write']+' '+ '、'.join(f'{k}={v}' for k,v in sorted(result['values'].items()))) if result else ''}
