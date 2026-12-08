from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from plc_trace.analysis.phase_contracts import CompletionContracts
from plc_trace.analysis.wait_steps import WaitIndex
from plc_trace.trace.phase_replay import PhaseTiming
from tests.test_sampled_source_paths import block, element, incoming, operand, outgoing, rung, variable
from tests.test_step_phases import samples


def contact(name, before, after, invert=False):
    attrs = f'operand="{name}"' + (' negated="true"' if invert else '')
    return element('Contact', attrs, incoming(before) + outgoing(after))


def coil(name, port, latch=''):
    attrs = f'operand="{name}"' + (f' latch="{latch}"' if latch else '')
    return element('Coil', attrs, incoming(port))


def stroke_program(*, close_right=0, close_device='Right', extra_timer_input=False, mandatory_peer=False,
                   early_reset=False, bypass=True, preset='T#350ms'):
    rail = element('LeftPowerRail', body=outgoing(1))
    operation = (rail + contact('Forward', 1, 2) + contact('Forward', 1, 3, True)
                 + coil('Head.Request', 2, 'set') + coil('Head.Request', 3, 'reset')
                 + contact('Head.Front', 2, 5) + contact('Head.Rear', 3, 6)
                 + element('Coil', 'operand="Head.Ready"', incoming(5, 6)))
    if early_reset:
        operation += coil('Head.Request', 5, 'reset')
    fb = ('<Function name="SelectStroke"><Parameters><InputVars>' + variable('EN', 'BOOL') + variable('Forward', 'BOOL')
          + '</InputVars><InoutVars>' + variable('Head', 'Fixture') + '</InoutVars></Parameters><MainBody>'
          + '<BodyContent><Rung evaluationOrder="1">' + operation + '</Rung></BodyContent></MainBody></Function>')

    def command(actual, level, pin):
        inout = '<InOutVariables><InOutVariable parameterName="Head">' + incoming(pin) + '</InOutVariable></InOutVariables>'
        return operand(actual, pin) + operand(level, pin+1) + block('SelectStroke', [('EN',[4]), ('Forward',[pin+1])], [], inout=inout)

    ready = contact('Left.Ready', 4, 7) + contact('Right.Ready', 7, 8)
    clock = (contact('Aux', 8, 10) + operand(preset, 11)
             + block('TON', [('IN', [10 if extra_timer_input else 8]), ('PT', [11])], [('Q', 14)], 'instanceName="Clock"'))
    release = contact('Clock.Q', 8, 15) + contact('Early', 8, 16)
    ports = (15, 16) if bypass else (15,)
    if mandatory_peer:
        release += element('Contact', 'operand="Permit"', incoming(*ports) + outgoing(17))
        ports = (17,)
    start = rung(2, 8, 9, command('Left', 1, 20) + command('Right', 1, 24) + ready + clock + release, ports)
    end = rung(3, 9, 1, command('Left', 0, 20) + command(close_device, close_right, 24) + ready, (8,))
    peer = (rung(4, 31, 37, coil('Permit', 4, 'set')) + rung(5, 37, 31, contact('Permit', 4, 9, True), (9,)))
    peer = peer.replace('identifier="Cursor"', 'identifier="Partner"')
    end = end.replace('</Rung>', coil('Permit', 4, 'reset') + '</Rung>') if mandatory_peer else end
    variables = variable('Cursor','INT') + variable('Partner','INT') + variable('Clock','TON')
    variables += ''.join(variable(n,'Fixture') for n in ('Left','Right','Spare'))
    variables += ''.join(variable(n,'BOOL') for n in ('Early','Aux','Permit'))
    return ('<Project xmlns="www.iec.ch/public/TC65SC65BWG7TF10" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
            + '<GlobalVars>' + variables + '</GlobalVars>' + fb + '<Program name="Cell"><BodyContent name="Work">'
            + rung(1,1,8) + start + end + peer + '</BodyContent></Program></Project>').replace('><','>\n<')


class ProcessHoldTests(unittest.TestCase):
    def analyze(self, **kwargs):
        with TemporaryDirectory() as folder:
            xml = Path(folder) / 'machine.xml'
            xml.write_text(stroke_program(**kwargs), encoding='utf-8')
            return WaitIndex(xml).analyze('cursor', 8).exits[0].report

    def test_both_outputs_stay_active_until_the_opposite_stroke(self):
        for bypass in (True, False):
            with self.subTest(bypass=bypass):
                exit = self.analyze(bypass=bypass)
                plan = exit['phase_plan']
                self.assertEqual(exit['reading']['rule'], 'maintained_operation')
                self.assertEqual([s['kind'] for s in plan['phases']], ['动作'])
                proof = plan['process_hold']
                self.assertEqual({r['active']['object'] for r in proof['requests']}, {'Left','Right'})
                self.assertTrue(all(r['active']['level'] and not r['reverse']['level'] for r in proof['requests']))
                self.assertEqual(('Early' in proof['release'], proof['timer']['preset']), (bypass, 'T#350ms'))
                self.assertIn('Clock.Q', plan['done'])
                self.assertEqual(plan['after'], 'TRUE')
                frame = samples([0,0,1,1,1,1], [0]*6)
                phases, missing, tail = PhaseTiming(plan).measure(frame, 1, 5, 'direct')
                self.assertEqual((phases['action']['ms'], missing, tail), (48, [], None))
                phases, _, _ = PhaseTiming(plan).measure(frame, 1, 5, 'source_first_hop')
                self.assertNotIn('ms', phases['action'])
                plan['process_hold']['other_writers'].append(dict(guard='Present', complete=True))
                phases, _, _ = PhaseTiming(plan).measure(frame, 1, 5, 'direct')
                self.assertEqual(phases['action']['status'], 'concurrent_writer')

    def test_independent_condition_or_unproved_retention_keeps_the_boundary(self):
        for change in (dict(close_right=1), dict(close_device='Spare'), dict(early_reset=True),
                       dict(extra_timer_input=True), dict(mandatory_peer=True), dict(preset='T#0s')):
            with self.subTest(change=change):
                exit = self.analyze(**change)
                self.assertNotEqual((exit.get('reading') or {}).get('rule'), 'maintained_operation')
                if change.get('mandatory_peer'):
                    self.assertIn('Permit', exit['phase_plan']['after'])

    def test_unobserved_secondary_output_needs_its_own_retention_proof(self):
        unit = ('function','Ganged')
        scan = SimpleNamespace(units={'ganged':{unit}}, ambiguous_units=set(), directions={
            (unit,'left'):{'inoutvars'}, (unit,'right'):{'inoutvars'}, (unit,'direction'):{'inputvars'}})
        contracts = CompletionContracts(scan)
        site = dict(kind='ganged', target='Left=A;Right=B;Direction=1')
        for root in ('Left','Right'):
            member = root + '.Request'
            rows = contracts.definitions['ganged'][member.casefold()]
            for op, guard in [('coil_set','Direction'), ('coil_reset','NOT Direction')]:
                rows.append(dict(scope='Ganged::body', command=op, arguments=member, guard_complete=True,
                                 definition_guard=guard, source_line=len(rows)+1))
        written = contracts.maintained_requests(site, str)
        self.assertEqual({w['object'] for w in written.values()}, {'A','B'})
        contracts.definitions['ganged']['right.request'].pop()
        self.assertFalse(contracts.maintained_requests(site, str))
