"""Resolve a device release when synchronous samples distinguish its possible arms."""
from plc_trace.analysis.boundary_logic import combine
from plc_trace.analysis.wait_conditions import operands, replace_atoms, truth
from plc_trace.source.source_expressions import source_condition


UNKNOWN = '路径待辨'


class ExternalReleases:
    def __init__(self, facts):
        self.paths = []
        for write, fact in facts.items():
            if not fact or fact.get('rule') != 'external_task':
                self.paths.clear()
                break
            gate = source_condition(fact.get('effective_guard', fact['guard']))
            if fact['route'] == 'timed':
                for r in fact['timers']:
                    name = '超时支路' if r['alarms'] else '定时旁路' if r['modes'] else '定时放行'
                    self.paths.append((write, name, combine('and', gate, source_condition(r['condition']))))
            elif fact['route'] == 'fixed_bypass':
                self.paths.append((write, '常通旁路', gate))
            else:
                accepted = [source_condition(t['accepted']) for t in fact['tasks']
                            if t['accepted'] not in fact.get('bypassed_replies', ())]
                replies = combine('or', *accepted)
                self.paths.append((write, '设备回执', combine('and', gate, replies)))
                if without := fact.get('without_feedback'):
                    self.paths.append((write, '旁路', source_condition(without)))
                if len(accepted) > 1 and fact.get('mode_conditions'):
                    # A product/mode bypass may replace one camera while another
                    # still replies. A true reply alone cannot establish which ran.
                    optional = combine('or', *(replace_atoms(gate, {a.key(): False}) for a in accepted))
                    self.paths.append((write, UNKNOWN, combine('and', gate, replies, optional)))
        self.tags = {v for _, _, guard in self.paths for v in operands(guard)}

    def observe(self, frame, end):
        if end < 1 or end in frame.cuts or frame.times[end] <= frame.times[end-1]:
            return None
        stable = {}
        for tag in self.tags & frame.columns.keys():
            a, b = frame.columns[tag][end-1:end+1]
            if end not in frame.signal_cuts.get(tag, ()) and a is not None and a == b:
                stable[tag] = a
        if not stable:
            return None
        candidates = [(write, route, value) for write, route, guard in self.paths
                      if (value := truth(guard, stable)) is not False]
        if len(candidates) == 1 and candidates[0][2] is True:
            write, route, _ = candidates[0]
            return dict(write=write, route=route, values=stable)
        return None
