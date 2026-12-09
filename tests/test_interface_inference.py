"""Paired ports in opaque, typed controllers. No project names or station rules."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from plc_trace.analysis.wait_steps import WaitIndex
from tests.test_actuator_interfaces import declaration, sample
from tests.test_retained_signals import SPEC
from tests.test_wait_steps import st


PAIR = dict(SPEC, commands=[dict(member='Go', feedback='Home', operation='向原位运行'),
                            dict(member='Back', feedback='Ready', operation='向工作位运行')])


def fixture():
    xml = sample('Bus.Unknown:=TRUE;', 'Reply.Home', kind='Neutral',
                 calls='Unit(A:=Bus,B=>Reply); Twin(A:=Alternate,B=>Other);')
    xml = xml.replace('9: Permit:=FALSE; Phase:=1;', '''
    9: Bus.Back:=TRUE; IF Reply.Ready THEN Phase:=10; END_IF;
    10: Alternate.Unknown:=TRUE; IF Other.Home THEN Phase:=11; END_IF;
    11: Alternate.Back:=TRUE; IF Other.Ready THEN Phase:=1; END_IF;''')
    return xml.replace('</project>', '<Libraries><Library Namespace="V" Name="MotionLab, 4.0.1 (Workshop)"/></Libraries></project>')


class InferenceTests(unittest.TestCase):
    def index(self, xml):
        with TemporaryDirectory() as tmp, patch('plc_trace.analysis.library_contracts.registry', return_value=[PAIR]):
            path = Path(tmp) / 'cell.xml'
            path.write_text(xml, encoding='utf-8')
            return WaitIndex(path)

    def test_inference_is_local_versioned_bidirectional_and_reproducible(self):
        for xml in (fixture(), fixture().replace('Unknown', 'Q17')):
            index = self.index(xml)
            self.assertEqual(len(index.actuators.inferred_members), 2)
            outlet, = index.analyze('phase', 8).exits
            cmd, = outlet.report['command_facts']['commands']
            p, = cmd['proof']
            self.assertEqual((p['method'], p['contract_member'], p['bidirectional_instances']),
                             ('inferred_member', 'go', 2))
            self.assertEqual((cmd['feedback'], p['local_exit']), ('Reply.Home', outlet.write.id))
            self.assertEqual(index.index.writes[p['independent_exit']].start, 10)
            self.assertEqual(index.index.writes[p['complementary_exit']].start, 11)
            self.assertFalse(p['implementation_visible'])
            self.assertNotIn('port_candidates', outlet.report)
            self.assertIn('推断', outlet.report['duty']['review'])
            self.assertEqual(index.actuators.command('Bus.Back')['proof'][0]['method'], 'versioned_interface')
        self.assertFalse(self.index(fixture().replace('Other.Home','Spare')).actuators.inferred_members)

    def test_correlated_flags_rival_writers_and_missing_provenance_are_not_contracts(self):
        xml = fixture()
        for old, new in [
            ('4.0.1', '4.0.2'), ('B=>Other', 'B:=Other'), ('B=>Other', 'B=>Reply'),
            ('Other.Home', 'Other.Ready'), ('Other.Home', 'Other.Home OR Escape'),
            ('Other.Home', 'NOT Other.Home'), ('Other.Ready', 'Spare'),
            ('Bus.Unknown:=TRUE;', 'Bus.Unknown:=TRUE; Bus.Second:=TRUE;'),
            ('Bus.Unknown:=TRUE;', 'Bus.Go:=TRUE; Bus.Unknown:=TRUE;'),
            ('Bus.Unknown:=TRUE;', 'IF Spare THEN Bus.Unknown:=TRUE; END_IF;'),
            ('Unit(A:=Bus', 'Bus.Unknown:=FALSE; Unit(A:=Bus'),
            ('Unit(A:=Bus', 'Bus.Go:=TRUE; Unit(A:=Bus'),
            ('Unit(A:=Bus', 'Reply.Home:=TRUE; Unit(A:=Bus'),
            ('Unit(A:=Bus', 'CopyIt(Bus); Unit(A:=Bus'),
            ('Unit(A:=Bus', 'Somewhere:=ADR(Bus); Unit(A:=Bus'),
            ('Unit(A:=Bus', 'Bus:=Alternate; Unit(A:=Bus')]:
            with self.subTest(change=new):
                self.assertFalse(self.index(xml.replace(old, new)).actuators.inferred_members)

    def test_binding_alone_cannot_supply_an_unwitnessed_phase_boundary(self):
        xml = fixture().replace('IF Other.Ready THEN Phase:=1; END_IF;', '''
        IF Other.Ready THEN Phase:=12; END_IF;
        12: Bus.Unknown:=TRUE; IF Reply.Home OR Escape THEN Phase:=1; END_IF;''')
        index = self.index(xml)
        exit_, = index.analyze('phase', 12).exits
        command, = exit_.report['command_facts']['commands']
        self.assertEqual(command['feedback'], '')
        self.assertFalse(exit_.report.get('phase_plan', {}).get('phases'))
        self.assertEqual(index.analyze('phase',8).exits[0].report['command_facts']['commands'][0]['feedback'],
                         'Reply.Home')

    def test_two_instances_on_one_command_site_do_not_cross_validate(self):
        xml = (fixture().replace('Bus.Unknown:=TRUE;', 'Bus.Unknown:=TRUE; Alternate.Unknown:=TRUE;')
               .replace('IF Reply.Home THEN', 'IF Reply.Home AND Other.Home THEN')
               .replace('10: Alternate.Unknown:=TRUE;', '10:'))
        self.assertFalse(self.index(xml).actuators.inferred_members)

    def test_visible_reference_requires_read_only_member(self):
        model = ('<pou name="Copy" pouType="functionBlock"><interface><inOutVars>'
                 + declaration('R', 'CommandRecord') + '</inOutVars></interface>')
        base = (fixture().replace('</localVars>', declaration('Observer','Copy')+'</localVars>')
                .replace('Unit(A:=Bus', 'Observer(R:=Bus); Unit(A:=Bus'))
        def run(code):
            return self.index(base.replace('</project>', model+st(code)+'</pou></project>'))
        good = run('R.Label:=R.Unknown;')
        self.assertEqual(len(good.actuators.inferred_members), 2)
        proof, = good.actuators.command('Bus.Unknown')['proof']
        self.assertEqual(proof['read_only_calls'][0]['call'], 'Observer')
        for code in ('R.Unknown:=R.Label;', 'R:=Peer;', 'Forward(R);', 'Forward(R.Unknown);',
                     'Destination:=ADR(R);', 'R.Unknown:=FALSE; R.Label:=R.Unknown;'):
            with self.subTest(code=code):
                self.assertFalse(run(code).actuators.inferred_members)
