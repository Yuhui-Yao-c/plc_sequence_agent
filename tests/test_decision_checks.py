import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from plc_trace.analysis.wait_steps import WaitIndex
from plc_trace.analysis.phase_coverage import coverage_record
from plc_trace.description.trace_description_report import annotation_evidence_text
from plc_trace.output.time_breakdown import _delivery_rows
from tests.test_wait_steps import project


class DecisionChecksTests(unittest.TestCase):
    def step(self, body, prefix='', timer=False):
        code = prefix + ' CASE Phase OF 36: ' + body + ' END_CASE;'
        xml = project(code, extra=[('Gauge','REAL'), ('Gauge2','REAL'), ('LimitAlarm','BOOL'),
                                   ('AlarmEnable','BOOL')])
        if timer:
            decl = '<variable name="Watch"><type><derived name="TON"/></type></variable>'
            xml = xml.replace('</globalVars>', decl+'</globalVars>')
        with TemporaryDirectory() as root:
            path = Path(root)/'machine.xml'
            path.write_text(xml, encoding='utf-8')
            return WaitIndex(path).analyze('phase',36)

    def test_opposite_fault_and_strict_boundary(self):
        for bad, gaps in [('Gauge>18', ['Gauge = 18']), ('Gauge>=18', [])]:
            with self.subTest(bad=bad):
                e = self.step(f'IF Gauge<18 THEN Phase:=72; END_IF; IF {bad} THEN LimitAlarm:=TRUE; END_IF;').exits[0].report
                f = e['reading']
                self.assertEqual((e['classification'], e['duty']['kind']), ('decision','其它'))
                self.assertEqual(f['unchecked_equalities'], gaps)
                self.assertEqual(coverage_record('Phase',36,e)['拆分核对'], '逻辑判断')
                self.assertIn('LimitAlarm', annotation_evidence_text({'outlet_reading':f,'description_refs':[]}))

    def test_window_accepts_one_fault_coil_with_either_violation(self):
        e = self.step('IF 4<=Gauge AND Gauge<=18 THEN Phase:=72; END_IF; '
                      'IF Gauge<4 OR 18<Gauge THEN LimitAlarm:=TRUE; END_IF;').exits[0].report
        self.assertEqual(e['duty']['kind'],'其它')
        self.assertEqual(len(e['reading']['fault_paths']),2)
        self.assertFalse(e['reading']['unchecked_equalities'])

    def test_one_sided_release_is_not_sufficient(self):
        body = 'IF Gauge<18 THEN Phase:=72; END_IF; '
        for failure in ['', 'IF Gauge2>=18 THEN LimitAlarm:=TRUE; END_IF;',
                        'IF Gauge<18 THEN LimitAlarm:=TRUE; END_IF;',
                        'IF Gauge>=18 THEN AlarmEnable:=TRUE; END_IF;',
                        'IF Gauge>=18 THEN LimitAlarm:=FALSE; END_IF;',
                        'IF Gauge>=18 AND Permit THEN LimitAlarm:=TRUE; END_IF;']:
            with self.subTest(failure=failure):
                self.assertNotEqual(self.step(body+failure).report['duty']['kind'],'其它')
        bad = 'IF Gauge>0 AND Gauge<18 THEN Phase:=72; END_IF; IF Gauge<0 AND Gauge>18 THEN LimitAlarm:=TRUE; END_IF;'
        self.assertNotEqual(self.step(bad).report['duty']['kind'],'其它')

    def test_boolean_result_has_an_immediate_fault_branch(self):
        template = 'IF Present THEN Phase:=72; ELSE LimitAlarm:=%s; END_IF;'
        e = self.step(template % 'TRUE').exits[0].report
        self.assertEqual((e['reading']['rule'],e['duty']['kind']),('boolean_inspection','其它'))
        self.assertNotEqual(self.step(template % 'FALSE').report['duty']['kind'],'其它')

    def test_fault_monitor_is_distinct_from_a_timed_release_or_one_sided_wait(self):
        timer = 'Watch(IN:=Phase=36, PT:=T#750ms);'
        success = 'IF Gauge>=4 AND Gauge<=18 THEN Phase:=72; END_IF; '
        failure = 'IF Watch.Q AND (Gauge<4 OR Gauge>18) THEN LimitAlarm:=TRUE; END_IF;'
        e = self.step(success+failure, timer, True).exits[0].report
        self.assertEqual(e['duty']['kind'],'其它')
        self.assertEqual(e['reading']['fault_paths'][0]['alarms'][0]['monitor']['preset'],'T#750ms')
        for body in [success.replace('Gauge>=4 AND Gauge<=18','Gauge<=18')+failure,
                     success.replace('IF Gauge>=4','IF Watch.Q AND Gauge>=4')+failure,
                     'IF Present THEN Phase:=72; END_IF; IF Watch.Q AND NOT Present THEN LimitAlarm:=TRUE; END_IF;']:
            with self.subTest(body=body):
                self.assertNotEqual(self.step(body,timer,True).report['duty']['kind'],'其它')

    def test_delivery_keeps_sampled_time_without_marking_a_decision_as_wait(self):
        step = self.step('IF Present THEN Phase:=72; ELSE Phase:=88; END_IF;')
        e = step.exits[0].report
        kinds = {'phase=36':{'exit_kinds':{e['id']:e}, 'duty':step.report['duty']}}
        pair = {'开始标签':'Phase=36', '结束标签':'Phase=72', '分支ID':e['id'],
                '本次状态':'源码写点','源码位置':'Cell','收录依据':'源码出口'}
        for observed, expected in [(None,None), ('0',0), ('12',12)]:
            with self.subTest(observed=observed):
                row, = _delivery_rows(dict(pair, 中位数时长ms=observed), {}, {}, {}, None, kinds, None)
                self.assertEqual((row['动作'],row['等待位标识（1：等待步）'],row['时长（ms）']),('其它',None,expected))

    def test_dispatch_requires_both_outcomes_and_no_local_work(self):
        normal = 'IF Present THEN Phase:=72; ELSE Phase:=88; END_IF;'
        s = self.step(normal)
        self.assertEqual((s.report['classification'], s.report['duty']['kind']), ('decision','其它'))
        one, two = s.exits
        self.assertEqual(one.report['decision']['alternative'],two.write.id)
        for body in ['IF Permit THEN '+normal+' END_IF;', normal.replace('Phase:=88','Phase:=36'),
                     normal.replace(' ELSE Phase:=88;', ''),
                     'Spare:=TRUE; '+normal]:
            with self.subTest(body=body):
                self.assertNotIn('其它', [e.report['duty']['kind'] for e in self.step(body).exits])
