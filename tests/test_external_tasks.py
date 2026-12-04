import csv
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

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
             reply_label='Tray inspection done', request_label='Tray inspection trigger', code=None, ports=(), native_flags=False):
        if code is None:
            code = (f'CASE Phase OF {call_step}: {command} Phase:=72; '
                    f'72: IF {guard} THEN Phase:=81; END_IF; {extra} END_CASE;')
        xml = project(code, peers)
        variables = [declared('Launch','BOOL',request_label,'%QX3.4' if physical else ''),
                     declared('Receipt','BOOL',reply_label,'%IX5.7' if physical else ''),
                     declared('Skip','BOOL','bypass'),declared('TimerAlarm','BOOL','fault'),
                     '<variable name="Delay"><type><derived name="TON"/></type></variable>']
        path = self.folder/'workcell.xml'
        path.write_text(xml.replace('</globalVars>',''.join([*variables, *ports])+'</globalVars>'), encoding='utf-8')
        index = WaitIndex(path)
        if native_flags:
            with patch.object(index, 'dialect', 'omron_iec61131_10'):
                return index.analyze('phase',72)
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

    def test_encoded_motion_command_and_receipt_use_only_executable_evidence(self):
        def analyze(head, target, result, field='PickerInPosition', mapped=True, readback=True):
            send = 'PickerTargetPosition'
            gate = f'{send}={target}' if readback else 'Permit'
            code = (f'CASE Phase OF 41: (* {head} *) {send}:={target}; '
                    f'IF {gate} THEN Phase:=86; END_IF; '
                    f'86: IF {field}={result} THEN {send}:=0; Phase:=5; END_IF; END_CASE;')
            declarations = declared(send,'INT',head,'%QW7' if mapped else '') + declared(field,'INT',head,'%IW11' if mapped else '')
            path = self.folder/'encoded.xml'
            path.write_text(project(code).replace('</globalVars>',declarations+'</globalVars>'),encoding='utf-8')
            index = WaitIndex(path)
            return [index.analyze('phase',k).exits[0].report for k in (41,86)]
        for target, result in [(15,215), (37,6)]:
            for head in ('', '等待下游许可', '立即报警', '气缸夹紧'):
                send, receipt = analyze(head,target,result)
                self.assertEqual((send['duty']['kind'],receipt['duty']['kind']), ('动作','第三方动作'))
                self.assertEqual(send['reading']['command']['value'],target)
                self.assertEqual(send['reading']['receipts'][0]['accepted'],f'PickerInPosition={result}')
        for kw in [dict(mapped=False),dict(field='OtherInPosition'),dict(readback=False)]:
            send, _ = analyze('机器人走取料位',37,6,**kw)
            self.assertNotEqual(send['duty']['kind'],'动作')

    def test_directions_and_device_roles_in_documentation_do_not_establish_an_interface(self):
        step = self.step(guard='Receipt', physical=False, request_label='PLC to Imager alignment trigger',
                         reply_label='Imager to PLC alignment done')
        self.assertNotEqual(step.report['duty']['kind'],'第三方动作')
        for reply, command in [('', ''), ('Tray inspection permit', 'waiting'), ('Other station trip','alarm')]:
            self.assertEqual(self.step(reply_label=reply, request_label=command).report['duty']['kind'],'第三方动作')

    def test_reject_unrelated_ready_local_producer_and_competing_request(self):
        for kw in [dict(command=''),dict(guard='Receipt AND Permit'),dict(guard='Receipt OR Permit'),
                   dict(command='IF Permit THEN Launch:=TRUE; END_IF;'),
                   dict(peers='Receipt:=TRUE;'),dict(command='Launch:=TRUE; Launch:=FALSE;'),
                   dict(code='CASE Phase OF 1: Launch:=TRUE; Phase:=20; 20: Launch:=FALSE; Phase:=72; '
                             '72: IF Receipt THEN Phase:=81; END_IF; END_CASE;'),
                   dict(code='CASE Phase OF 1: Launch:=TRUE; Phase:=72; 2: Phase:=72; '
                             '72: IF Receipt THEN Phase:=81; END_IF; END_CASE;')]:
            with self.subTest(case=kw):
                self.assertNotEqual(self.step(**kw).report['duty']['kind'],'第三方动作')

    def test_preparation_and_final_reply_share_one_task_across_pulse_reset(self):
        ready = declared('Ready', 'BOOL', 'Tray inspection ready', '%IX5.1')
        for n in (31, 104):
            code = (f'CASE Phase OF 3: Launch:=TRUE; Phase:={n}; '
                    f'{n}: IF Ready OR Skip THEN Phase:=66; END_IF; '
                    '66: Launch:=FALSE; Phase:=72; 72: IF Receipt THEN Phase:=81; END_IF; END_CASE;')
            with self.subTest(n=n):
                step = self.step(code=code, ports=[ready])
                fact = step.exits[0].report['reading']
                task, = fact['tasks']
                req = task['request']
                self.assertEqual((req['step'], req['port']['signal'], task['accepted'], fact['route']), (3, 'Launch', 'Receipt', 'feedback'))
                self.assertEqual([(m['step'], m['signal']) for m in req['preparation']], [(n, 'Ready')])
                self.assertEqual([m['step'] for m in req['intermediate_writes']], [66])

    def test_preparation_proof_stops_at_ambiguous_or_unrelated_work(self):
        template = ('CASE Phase OF 3: Launch:=TRUE; Phase:=31; 31: IF Ready THEN Phase:=66; END_IF; '
                    '66: {bridge} Phase:=72; 72: IF Receipt THEN Phase:=81; END_IF; {extra} END_CASE;')
        for signal, bridge, extra in [('UnrelatedDone', '', ''), ('OtherStationReady', '', ''),
                                     ('Ready', 'Launch:=TRUE; Launch:=FALSE;', ''),
                                     ('Ready', '', '5: Phase:=66;'),
                                     ('Ready', 'IF Escape THEN Phase:=55; END_IF;', '')]:
            with self.subTest(signal=signal, bridge=bridge, extra=extra):
                step = self.step(code=template.format(bridge=bridge, extra=extra).replace('IF Ready', 'IF '+signal),
                                 ports=[declared(signal, 'BOOL', 'Tray inspection ready', '%IX5.1')])
                self.assertNotEqual(step.report['duty']['kind'], '第三方动作')

    def test_fixed_contacts_are_scoped_and_keep_the_remaining_gate(self):
        from plc_trace.analysis.device_stages import effective_gate, powered_contacts, system_flags
        from plc_trace.source.source_expressions import source_condition
        from plc_trace.analysis.wait_conditions import bind
        unit = ('program', 'Cell')
        index = SimpleNamespace(dialect='omron_iec61131_10', scan=SimpleNamespace(programs={'cell':unit}, declarations={}),
                                address=lambda name, site: 'Cell.'+name)
        def check(text):
            site = dict(scope='Cell', guard=text)
            gate = bind(source_condition(text), lambda n: index.address(n,site))
            flags = system_flags(index, site)
            return effective_gate(gate, flags, ('phase',72)).text(), [a.text() for a in powered_contacts(gate, flags, ('phase',72))]
        for text, expected in [('Receipt OR P_On','TRUE'), ('(Receipt OR P_On) AND Permit','Cell.Permit'),
                               ('Receipt AND P_On','Cell.Receipt'), ('Receipt AND P_Off','FALSE'),
                               ('Receipt OR NOT P_Off','TRUE'), ('(Receipt OR P_On) AND OtherReply','Cell.OtherReply')]:
            self.assertEqual(check(text)[0], expected)
        self.assertNotIn('Cell.Receipt',check('(P_Off AND Receipt) OR Skip')[1])
        self.assertEqual(check('Job.P_On')[0],'Cell.Job.P_On')
        index.scan.declarations[unit, 'p_on'] = {'BOOL'}
        self.assertEqual(check('P_On')[0],'Cell.P_On')
        del index.scan.declarations[unit, 'p_on']
        index.scan.declarations[None, 'p_on'] = {'BOOL'}
        self.assertEqual(check('P_On')[0],'Cell.P_On')
        index.scan.declarations.clear()
        index.dialect = 'plcopen'
        self.assertEqual(check('P_On')[0],'Cell.P_On')
        self.assertNotEqual(self.step(guard='Receipt OR P_On').report['duty']['kind'], '第三方动作')

    def test_wired_fixed_bypass_series_contact_and_inactive_arm(self):
        for guard, route, effective in [('Receipt OR P_On', 'fixed_bypass', 'TRUE'),
                                        ('Receipt AND P_On', 'feedback', 'Receipt'),
                                        ('(Receipt AND P_Off) OR Skip', None, None),
                                        ('(Receipt OR P_On) AND Skip', 'fixed_bypass', 'Skip')]:
            with self.subTest(guard=guard):
                fact = self.step(guard=guard, native_flags=True).exits[0].report.get('reading') or {}
                self.assertEqual((fact.get('route'),fact.get('effective_guard')), (route,effective))

    def test_constant_bypass_never_claims_a_sampled_device_reply(self):
        fact = dict(rule='external_task',route='fixed_bypass',guard='Receipt OR P_On',effective_guard='TRUE',
                    tasks=[dict(accepted='Receipt')])
        frame = SimpleNamespace(times=[0,12], cuts=set(), signal_cuts={}, columns={'Receipt':[1,1]})
        self.assertIsNone(ExternalReleases({'w':fact}).observe(frame,1))
        fact['effective_guard'] = 'Run'
        frame.columns['Run'] = [1,1]
        self.assertEqual(ExternalReleases({'w':fact}).observe(frame,1)['route'], '常通旁路')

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
