import csv
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from plc_trace.analysis.wait_steps import WaitIndex
from plc_trace.analysis.phase_coverage import coverage_record
from plc_trace.output.time_breakdown import _delivery_rows
from types import SimpleNamespace

from plc_trace.trace.branch_visits import BranchVisits
from plc_trace.trace.external_releases import ExternalReleases
from plc_trace.trace.wait_observations import Observations
from tests.test_wait_steps import project


def declared(name, kind, label, address=''):
    mapped = f' address="{address}"' if address else ''
    return f'<variable name="{name}"{mapped}><type><{kind}/></type><documentation>{label}</documentation></variable>'


class ExternalTasksTests(unittest.TestCase):
    def setUp(self):
        d = TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.folder = Path(d.name)

    def step(self, guard='Receipt OR Skip', command='Launch:=TRUE;', *, call_step=18, extra='', peers='', physical=True,
             reply_label='Tray inspection done', request_label='Tray inspection trigger', code=None):
        if code is None:
            code = (f'CASE Phase OF {call_step}: {command} Phase:=72; '
                    f'72: IF {guard} THEN Phase:=81; END_IF; {extra} END_CASE;')
        xml = project(code, peers)
        variables = [declared('Launch','BOOL',request_label,'%QX3.4' if physical else ''),
                     declared('Receipt','BOOL',reply_label,'%IX5.7' if physical else ''),
                     declared('Skip','BOOL','bypass'),declared('TimerAlarm','BOOL','fault'),
                     '<variable name="Delay"><type><derived name="TON"/></type></variable>']
        path = self.folder/'workcell.xml'
        path.write_text(xml.replace('</globalVars>',''.join(variables)+'</globalVars>'), encoding='utf-8')
        index = WaitIndex(path)
        return index.analyze('phase',72)

    def test_request_reply_and_bypass_survive_renumbering(self):
        for previous in (18, 256):
            step = self.step(call_step=previous)
            e, = step.report['exits']
            fact = e['reading']
            self.assertEqual(e['duty']['kind'], '第三方动作')
            self.assertEqual(coverage_record('Phase',72,e)['拆分核对'], '第三方动作')
            self.assertEqual((fact['route'],fact['without_feedback']), ('feedback_or_bypass','Skip'))
            t, = fact['tasks']
            self.assertEqual((t['request']['step'],t['request']['port']['signal'],t['accepted']), (previous,'Launch','Receipt'))
            pair = dict(开始标签='Phase=72',结束标签='Phase=81',分支ID=e['id'],中位数时长ms='12',
                        本次状态='源码写点',源码位置='Cell',收录依据='源码出口')
            kinds = {'phase=72':{'exit_kinds':{e['id']:e}}}
            row, = _delivery_rows(pair, {}, {}, {}, None, kinds, None)
            self.assertEqual((row['动作'],row['等待位标识（1：等待步）'],row['时长（ms）']),('第三方动作',None,12))

    def test_declared_exchange_needs_no_hardware_address_or_vendor_spelling(self):
        step = self.step(guard='Receipt',physical=False,request_label='PLC to Imager alignment trigger',
                         reply_label='Imager to PLC alignment done')
        t, = step.exits[0].report['reading']['tasks']
        self.assertEqual(t['reply']['peer'],'imager')
        self.assertTrue(t['reply']['direction_line'])

    def test_reject_unrelated_ready_local_producer_and_competing_request(self):
        for kw in [dict(command=''),dict(guard='Receipt AND Permit'),dict(guard='Receipt OR Permit'),
                   dict(reply_label='Tray inspection permit'),dict(reply_label='Seal test done'),
                   dict(command='IF Permit THEN Launch:=TRUE; END_IF;'),
                   dict(peers='Receipt:=TRUE;'),dict(command='Launch:=TRUE; Launch:=FALSE;'),
                   dict(code='CASE Phase OF 1: Launch:=TRUE; Phase:=20; 20: Launch:=FALSE; Phase:=72; '
                             '72: IF Receipt THEN Phase:=81; END_IF; END_CASE;'),
                   dict(code='CASE Phase OF 1: Launch:=TRUE; Phase:=72; 2: Phase:=72; '
                             '72: IF Receipt THEN Phase:=81; END_IF; END_CASE;')]:
            with self.subTest(case=kw):
                self.assertNotEqual(self.step(**kw).report['duty']['kind'],'第三方动作')

    def test_external_timeout_needs_the_same_missing_reply(self):
        def verdict(signal, release='Delay.Q'):
            code = (f'Delay(IN:=Phase=72 AND NOT {signal}, PT:=T#3S); CASE Phase OF '
                    '8: Launch:=TRUE; Phase:=72; 72: IF Receipt THEN Phase:=81; END_IF; '
                    f'IF {release} THEN TimerAlarm:=TRUE; Phase:=82; END_IF; END_CASE;')
            return {e.write.end:e.report for e in self.step(code=code).exits}
        es = verdict('Receipt')
        self.assertEqual(es[81]['reading']['route'],'feedback')
        self.assertEqual(es[82]['reading']['route'],'timed')
        route, = es[82]['reading']['timers']
        self.assertEqual((route['timer']['preset'],route['missing']),('T#3S',['Receipt']))
        self.assertIn('TimerAlarm',[a['target'] for a in route['alarms']])
        self.assertNotEqual(verdict('Spare')[82]['duty']['kind'],'第三方动作')
        self.assertNotEqual(verdict('Receipt','Delay.Q AND Permit')[82]['duty']['kind'],'第三方动作')

    def test_multi_device_partial_bypass_keeps_the_outcome_open(self):
        fact = dict(rule='external_task', route='feedback_or_bypass', guard='A AND (B OR SkipB)',
                    tasks=[dict(accepted='A'),dict(accepted='B')], mode_conditions=['SkipB'])
        releases = ExternalReleases({'w':fact})
        for b,mask,expected in ((1,0,'设备回执'),(0,1,None),(1,1,None),(0,0,None)):
            frame = SimpleNamespace(times=[0,12],cuts=set(),signal_cuts={},
                                    columns={'A':[1,1],'B':[b,b],'SkipB':[mask,mask]})
            outcome = releases.observe(frame, 1)
            self.assertEqual(outcome and outcome['route'],expected)

    def test_observation_requires_exclusive_synchronous_evidence(self):
        for before,after,expected in [((1,0),(1,0),'设备回执'),((0,1),(0,1),'旁路'),
                                      ((1,1),(1,1),'路径待辨'),((0,0),(1,0),'路径待辨'),
                                      (('',''),('',''),'路径待辨')]:
            with self.subTest(before=before,after=after):
                step = self.step()
                path = self.folder/'20260111000000_00001.csv'
                with path.open('w',newline='') as f:
                    writer = csv.writer(f)
                    writer.writerows([['TraceType','Continuous'],['SampleTimingType','interval'],
                                      ['Index','RawTime','Phase:INT','Receipt:BOOL','Skip:BOOL']])
                    for i,(s,a,b) in enumerate([(8,0,0),(72,0,0),(72,*before),(81,*after)]):
                        writer.writerow([i,1700000000000000000+i*12000000,s,a,b])
                events=[]
                Observations([step],events.append).run(path)
                self.assertEqual(step.report['trace']['device_release_counts'],{expected:1})
                self.assertEqual(events[0]['device_release']['route'],expected)
                outlet, = step.report['exits']
                key = ('phase',72,81)
                visits = BranchVisits({key:{'branch':outlet['id'],'state':'唯一直接写点'}}, {}, {},
                                      step_kinds={'phase=72':{'exit_kinds':{outlet['id']:outlet}}})
                visits.run(path)
                row = {'采集ID':'20260111000000','样本索引':3,'计时状态':'完整'}
                self.assertEqual(visits.event(key,row)['设备任务放行'],expected)
