"""Permission ownership with different controllers, signal names and step values."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from plc_trace.analysis.phase_releases import indexed_copies
from plc_trace.analysis.step_duty import DUTY_SCHEMA
from plc_trace.analysis.wait_steps import WaitIndex
from plc_trace.description.trace_description_report import annotation_evidence_text
from plc_trace.output.time_breakdown import _row_duty
from tests.test_plcopen_trace_control import compare, contact, ladder, move, network, operand, port, program
from tests.test_wait_steps import declarations, project


def coil(node, tag, source, storage='set', edge='none'):
    return (f'<coil localId="{node}" storage="{storage}" edge="{edge}"><connectionPointIn>'
            f'<connection refLocalId="{source}"/></connectionPointIn><variable>{tag}</variable></coil>')


def section(name, step, operations):
    nodes = [network(99, '操作'), operand(1, name), operand(2, step), compare(3, 1, 2), *operations]
    return program(name+'Control', ladder('\n'.join(nodes)))


def parallel_move(node, inputs, value, target):
    refs = ''.join(f'<connection refLocalId="{i}"/>' for i in inputs)
    return move(node, inputs[0], value, target).replace(port('EN', inputs[0]),
        '<variable formalParameter="EN"><connectionPointIn>'+refs+'</connectionPointIn></variable>')


class PermissionTests(unittest.TestCase):
    def index(self, xml):
        with TemporaryDirectory() as folder:
            f = Path(folder)/'line.xml'
            f.write_text(xml, encoding='utf-8')
            return WaitIndex(f)

    def network_project(self, *units):
        names = [(n, 'INT') for n in ('Feed', 'Dispatch', 'Lift')]
        names.extend((n, 'BOOL') for n in ('Request', 'A', 'B', 'OutA', 'OutB', 'Service'))
        return '<project>'+declarations(names,'globalVars')+'\n'+'\n'.join(units)+'</project>'

    def test_same_step_exchange_requires_one_shot_and_guarded_peer_response(self):
        req = section('Feed', 31, [coil(4,'Request',3,edge='rising'),
            contact(5,[3],'Request').replace('<contact ', '<contact negated="true" '),
            operand(6,34), move(7,5,6,'Feed')])
        ack = section('Lift', 72, [contact(4,[3],'Request'),coil(5,'Request',4,'reset'),operand(6,75),move(7,4,6,'Lift')])
        xml = self.network_project(req,ack)
        for doc, expected in [(xml,True),(xml.replace('edge="rising"','edge="none"'),False),
                (xml.replace('storage="reset"','storage="set"'),False),
                (xml.replace('</project>', program('ServiceProgram',ladder(coil(4,'Request',0)))+'</project>'),False)]:
            index = self.index(doc)
            for channel, step in [('Feed',31),('Lift',72)]:
                e = index.analyze(channel.lower(),step).exits[0].report
                self.assertEqual(e.get('reading',{}).get('rule') == 'same_step_exchange',expected,channel)
                if expected:
                    self.assertEqual(e['duty']['kind'],'等待')

    def test_parallel_relay_group_rejects_an_unconditional_local_arm(self):
        feed = section('Feed',51,[coil(4,'A',3),coil(5,'B',3),contact(6,[3],'A'),contact(7,[3],'B'),
            operand(8,54),parallel_move(9,[6,7],8,'Feed')])
        dispatch = section('Dispatch',18,[contact(4,[3],'A'),coil(5,'OutA',4),contact(6,[3],'B'),
            coil(7,'OutB',6),contact(8,[3],'OutA'),contact(9,[3],'OutB'),operand(10,21),
            parallel_move(11,[8,9],10,'Dispatch')])
        lift = section('Lift',77,[contact(4,[3],'OutA'),contact(5,[3],'OutB'),operand(6,81),
            parallel_move(7,[4,5],6,'Lift'),coil(8,'OutA',4,'reset'),coil(9,'OutB',5,'reset')])
        for local, expected in [(dispatch,True),(dispatch.replace(coil(7,'OutB',6),coil(7,'OutB',3)),False)]:
            e = self.index(self.network_project(feed,local,lift)).analyze('dispatch',18).exits[0].report
            self.assertEqual(e.get('reading',{}).get('rule') == 'forwarded_permission',expected)
            if expected:
                self.assertEqual({p['permission'] for p in e['reading']['paths']},{'A','B'})

    def test_mapped_bool_requires_opposite_watchdog_on_same_outlet(self):
        code = ('Hold(IN:=Phase=24 AND NOT Sense AND NOT Bypass,PT:=T#400ms); '
                'CASE Phase OF 20: Phase:=24; 24: IF Sense OR Bypass THEN Phase:=26; END_IF; END_CASE;')
        defs = ('<variable name="Sense" address="%IX2.3"><type><BOOL/></type></variable>'
                '<variable name="Hold"><type><derived name="TON"/></type></variable>')
        xml = project(code, extra=[('Bypass','BOOL')]).replace('</globalVars>',defs+'</globalVars>')
        for doc,expected in [(xml,True),(xml.replace('%IX2.3','%QX2.3'),False),
                (xml.replace('IN:=Phase=24','IN:=Phase=26'),False),
                (xml.replace(' OR Bypass',' AND Spare'),False)]:
            e=self.index(doc).analyze('phase',24).exits[0].report
            self.assertEqual(e.get('reading',{}).get('rule') == 'monitored_field_input',expected)
            if expected:
                self.assertEqual(e['reading']['inputs']['Sense']['mapping'][-1]['address'],'%IX2.3')

    def test_wait_for_field_input_to_clear_keeps_polarity_and_its_address(self):
        code = ('Hold(IN:=Phase=24 AND Sense,PT:=T#400ms); '
                'CASE Phase OF 24: IF NOT Sense THEN Phase:=26; END_IF; END_CASE;')
        defs = ('<variable name="Sense" address="%IX1.2"><type><BOOL/></type></variable>'
                '<variable name="Hold"><type><derived name="TON"/></type></variable>')
        index = self.index(project(code).replace('</globalVars>', defs+'</globalVars>'))
        e = index.analyze('phase', 24).exits[0].report
        self.assertEqual(e['reading']['rule'], 'monitored_field_input')
        self.assertEqual(e['signals'], ['NOT (Sense)'])
        self.assertIn('未置位', e['reading']['text'])
        self.assertIn('%IX1.2', annotation_evidence_text(dict(outlet_reading=e['reading'], description_refs=[])))

    def test_conflicting_axis_heading_keeps_bound_feedback_in_evidence(self):
        fact = dict(basis='按绑定实例核对', original='A侧定位', source={}, instance={'symbol':'MotorB'},
                    feedback='MotorB.AtPosition')
        text = annotation_evidence_text(dict(outlet_reading=fact, description_refs=[]))
        self.assertIn('A侧定位', text)
        self.assertIn('MotorB.AtPosition', text)

    def test_only_complete_bounded_copy_loops_are_expanded(self):
        loop='FOR slot:=1 TO 2 DO\n Image[slot*8+4] := Bank[slot].Inputs[4];\nEND_FOR;'
        self.assertEqual(indexed_copies(loop),[('Image[12]','Bank[1].Inputs[4]',2),('Image[20]','Bank[2].Inputs[4]',2)])
        for bad in [loop.replace(' TO 2',' TO Limit'),loop.replace('Bank[slot]','Bank[other]'),
                    loop.replace('END_FOR','EXIT; END_FOR'),loop.replace(' TO 2',' TO 99999')]:
            self.assertEqual(indexed_copies(bad),[])

    def test_candidate_duty_is_provisional_and_requires_matching_endpoint_evidence(self):
        pair={'开始标签':'Phase=67','同端点候选分支':'B41','端点唯一源码写点':'B41'}
        fact=dict(kind='第三方动作',basis='设备许可与回执',level='源码逻辑')
        source={'phase=67':{'fact_schema':DUTY_SCHEMA,'classification':'review','exit_kinds':{'B41':{'duty':fact}}}}
        duty = _row_duty(pair,source)
        self.assertEqual((duty.kind,duty.level),('第三方动作','暂定'))
        for change in [dict(同端点候选分支='other'),dict(端点唯一源码写点='')]:
            other = _row_duty(dict(pair,**change),source)
            self.assertEqual((other.kind,other.level),(None,'待核'))
            self.assertNotIn('设备许可', other.basis)

    def test_a_mapped_valve_output_is_an_actuator_and_an_indicator_is_not(self):
        for alias, address, kind in [('ClampSolenoid','%QX1.0','动作'), ('MotorStatusLamp','%QX1.1','等待'),
                                     ('ClampSolenoid','%MX1.0','等待')]:
            unit = section('Feed', 31, [coil(4, alias, 3), operand(6,34), move(7,3,6,'Feed')])
            xml = self.network_project(unit).replace('</globalVars>',
                f'<variable name="{alias}" address="{address}"><type><BOOL/></type></variable></globalVars>')
            e = self.index(xml).analyze('feed',31).exits[0].report
            self.assertEqual(e['duty']['kind'], kind)
            if kind == '动作':
                self.assertIn(address,e['duty']['basis'])
