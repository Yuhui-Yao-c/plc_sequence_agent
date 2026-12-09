"""Check simultaneous step-write guards at two samples, never infer a scan winner."""
from collections import defaultdict

from plc_trace.analysis.wait_conditions import operands, truth
from plc_trace.source.source_expressions import source_condition


class WriteObservations:
    def __init__(self, records, selected=None):
        self.by_pair = defaultdict(list)
        self.tags = set()
        for key, branch, relation in records:
            if not relation or (selected is not None and key not in selected):
                continue
            guards = {branch: source_condition(relation['guard'])}
            guards.update((r['id'], source_condition(r['guard'])) for r in relation['rivals'])
            names = sorted({n for g in guards.values() for n in operands(g)})
            self.tags.update(names)
            self.by_pair[key].append((branch, relation['status'], guards, names))

    def observe(self, frame, channel, end):
        values = frame.columns[channel]
        key = channel.casefold(), values[end-1], values[end]
        return [dict(candidate=branch, winner_proven=False,
                     **_window(frame, channel, end, branch, status, guards, names))
                for branch, status, guards, names in sorted(self.by_pair.get(key, ()))]


def _window(frame, channel, end, branch, status, guards, names):
    if status != 'local_only':
        return dict(status=status)
    missing = [n for n in names if n not in frame.columns]
    if missing:
        return dict(status='missing_channels', missing=missing)
    if (end in frame.cuts or frame.times[end] <= frame.times[end-1] or
            any(end in frame.signal_cuts.get(n, ()) for n in (channel, *names))):
        return dict(status='discontinuous')
    window = end-1, end
    if any(frame.estimated[i] or any(frame.columns[n][i] is None for n in names) for i in window):
        return dict(status='missing_or_estimated_sample')
    states = [{n:frame.columns[n][i] for n in names} for i in window]
    if states[0] != states[1]:
        return dict(status='changing_window', changed=[n for n in names if states[0][n] != states[1][n]])
    levels = {k:truth(g, states[0]) for k,g in guards.items()}
    if None in levels.values():
        return dict(status='unknown_value')
    active = sorted(k for k, value in levels.items() if value)
    result = ('candidate_closed' if not levels[branch] else
              'coenabled' if len(active) > 1 else 'candidate_alone')
    return dict(status=result, active=active, values=states[0])
