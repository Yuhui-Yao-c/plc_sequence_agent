"""Timing evidence is attached to source instances and individual sampled visits."""
from copy import deepcopy
import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from lxml import etree

from plc_trace.analysis.wait_steps import WaitIndex
from plc_trace.description.trace_description_report import annotation_evidence_text
from plc_trace.source.ir.program import Program
from plc_trace.trace.branch_visits import BranchVisits
from plc_trace.trace.exchange_observations import ExchangeObservations
from plc_trace.trace.wait_observations import Observations, Timeline
from tests.test_plcopen_trace_control import program
from tests.test_retained_signals import transport
from tests.test_wait_steps import project, st


def task(*programs, name='Main', interval='PT0.004S'):
    units = ''.join(f'<pouInstance name="{p}"/>' for p in programs)
    return f'<resource><task name="{name}" interval="{interval}">{units}</task></resource>'


def bank(name, typ):
    return (f'<variable name="{name}"><type><array><dimension lower="0" upper="5"/>'
            f'<baseType>{typ}</baseType></array></type></variable>')


def filtered(guard='Relay[3]', extra='', call=None):
    fields = bank('Raw','<BOOL/>') + bank('Relay','<BOOL/>')
    machine = project(f'CASE Phase OF 1: Phase:=8; 8: IF {guard} THEN Phase:=9; END_IF; 9: Phase:=1; END_CASE;')
    call = call or 'K[i](In:=Raw[i], Pt:=T#0.01S, Q=>Relay[i+2]);'
    body = st(f'FOR i:=0 TO 3 DO {call} END_FOR; {extra}')
    timer = '<interface><localVars>'+bank('K','<derived name="TON"/>')+'</localVars></interface>'
    sampler = program('Filter',timer+body)
    pins = ''.join(f'<Element>App.Raw[{i}]</Element>' for i in range(4))
    bus = f'<bus><Attributes channel="input"/><Mapping>{pins}</Mapping></bus>'
    return machine.replace('</globalVars>', fields+'</globalVars>').replace(
        '</project>', sampler+bus+task('Cell','Filter')+'</project>')


class LifetimeTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def step(self, xml):
        file = self.folder/'machine.xml'
        file.write_text(xml, encoding='utf8')
        return WaitIndex(file).analyze('phase', 8)

    def outlet(self, xml):
        row, = self.step(xml).report['exits']
        return row

    def test_task_identity_and_nonordering(self):
        def relation(xml):
            model = Program()
            model.load(etree.fromstring('<x>'+xml+'</x>'))
            x = model.order_between(dict(program='Area::A'), dict(program='B'))
            return x['relation'], x['min_task_boundaries']
        self.assertEqual(relation(task('A','B')), ('task_order',0))
        self.assertEqual(relation(task('B','A')), ('task_order',1))
        self.assertEqual(relation(task('A')+task('B')), ('independent_tasks',None))
        self.assertEqual(relation(task('A',interval='PT0.002S')+task('B',name='Low')), ('independent_tasks',None))
        self.assertEqual(relation(task('A','B','B')), ('ambiguous_schedule',None))
        self.assertEqual(relation(task('A','B',interval='')), ('non_cyclic_or_unknown',None))
        self.assertEqual(relation(task('B')), ('unregistered',None))

    def test_loop_specialization_and_schedule(self):
        row = self.outlet(filtered())
        self.assertEqual((row['classification'],row['duty']['level']), ('wait','源码逻辑'))
        p, = row['timed_inputs']
        self.assertEqual((p['signal'],p['instance'],p['input']), ('Relay[3]', 'Filter.K[1]', 'Raw[1]'))
        self.assertEqual((p['preset_ms'],p['order']['min_task_boundaries']), (10,1))
        self.assertIn('预置 10 ms',row['reading']['text'])
        text = annotation_evidence_text(dict(outlet_reading=row['reading'], description_refs=[row['id']]))
        self.assertIn('Raw[1] → Filter.K[1].Q → Relay[3]',text)
        self.assertIn('最早下轮可读',text)
        self.assertEqual(row['conditions'][0]['role'],'timed_field_input')
        other = self.outlet(filtered().replace('Relay','Orange').replace('Raw','Pear').replace('Filter','House'))
        self.assertEqual(other['timed_inputs'][0]['status'],'necessary_delay')
        self.assertEqual(other['duty']['level'], '源码逻辑')
        sibling = self.outlet(filtered(extra='Relay[4]:=FALSE; K[3](IN:=TRUE,PT:=T#1S);'))
        self.assertEqual(sibling['timed_inputs'][0]['gaps'],[])

    def test_never_infer_elapsed_time_or_execution_from_q_alone(self):
        for xml,gap in (
                (filtered('Relay[3] OR Escape'), 'optional_contact'),
                (filtered('NOT Relay[3]'), 'negative_contact'),
                (filtered().replace('1: Phase:=8;', '1: IF Relay[3] THEN Phase:=8; END_IF;'), 'already_checked'),
                (filtered().replace('T#0.01S','T#0ms'), 'unknown_or_zero_preset'),
                (filtered().replace('Raw[i]', 'Raw[i] OR Escape'), 'no_necessary_field_input'),
                (filtered().replace('channel="input"', 'channel="output"'), 'no_necessary_field_input'),
                (filtered().replace(task('Cell','Filter'),task('Cell')), 'no_unique_cyclic_schedule'),
                (filtered(extra='Relay[3]:=TRUE;'), 'other_output_access'),
                (filtered(extra='Relay[Peer]:=TRUE;'), 'other_output_access'),
                (filtered(extra='K[1](IN:=FALSE,PT:=T#10ms);'), 'other_instance_access'),
                (filtered(extra='Raw[1]:=FALSE;'), 'field_input_write'),
                (filtered(call='IF Spare THEN K[i](IN:=Raw[i], PT:=T#2ms, Q=>Relay[i+2]); END_IF;'), 'conditional_timer')):
            with self.subTest(gap=gap):
                row = self.outlet(xml)
                self.assertIn(gap,row['timed_inputs'][0]['gaps'])
                self.assertNotEqual(row.get('reading',{}).get('rule'),'timed_field_release')

    def test_field_delay_never_absorbs_a_parallel_bypass_or_an_effect(self):
        row = self.outlet(filtered('Relay[3] OR Escape'))
        self.assertEqual(row['timed_inputs'][0]['without_contact'], 'Escape')
        direct = filtered().replace('8: IF', '8: Permit:=TRUE; IF')
        self.assertEqual(self.outlet(direct)['timed_inputs'][0]['status'], 'necessary_delay')
        self.assertNotEqual(self.outlet(direct).get('reading',{}).get('rule'),'timed_field_release')
        alias = filtered().replace('name="Relay"', 'name="Relay" address="%MW0"')
        self.assertIn('mapped_output_storage',self.outlet(alias)['timed_inputs'][0]['gaps'])
        opaque = filtered(extra='Unknown(Arg:=Raw[1]);')
        self.assertIn('field_input_write',self.outlet(opaque)['timed_inputs'][0]['gaps'])

    def test_bad_or_shadowed_interfaces(self):
        for xml in (filtered().replace('TON','TOF'), filtered().replace('Q=>','Q:='),
                    filtered().replace('Q=>','IN:=TRUE,Q=>'), filtered().replace('K[i]', 'K[6]'),
                    filtered().replace('i:=0 TO 3','i:=0 TO Peer'),
                    filtered().replace('</project>', '<pou name="TON" pouType="functionBlock"/></project>')):
            self.assertNotIn('timed_inputs', self.outlet(xml))

    def test_transport_execution_order_is_over_concrete_iterations(self):
        xml = transport().replace('</project>',task('Cell','Transfer','Service')+'</project>')
        for source, expected in ((xml,0),(xml.replace('0 TO 11', '11 TO 0 BY -1'),1)):
            route = self.outlet(source)['retained_signals'][0]['exchanges'][0]
            stages = route['stage_order']
            self.assertEqual(stages['publish_to_sample']['relation'],'st_order')
            self.assertEqual(stages['publish_to_sample']['min_task_boundaries'],expected)
            self.assertEqual(stages['sample_to_reset']['min_task_boundaries'],0)
            self.assertEqual(stages['reset_to_check']['min_task_boundaries'],1)
            self.assertIn('alternative_reset',route['freshness_gaps'])
            self.assertFalse(route['fresh_reply_proven'])

    def test_replay_same_frames_through_both_readers(self):
        step = self.step(transport())
        row, = step.report['exits']
        before = deepcopy(row['duty'])
        path = self.folder/'20260111000000_00001.csv'
        with path.open('w',newline='') as stream:
            writer = csv.writer(stream)
            writer.writerows([['TraceType','Continuous'],['SampleTimingType','interval'],
                              ['Index','RawTime','Phase:INT','Box[1]:BOOL','Returns[7]:BOOL']])
            for i,(s,a,b) in enumerate([(1,0,0),(2,1,0),(8,1,0),(8,1,1),(8,0,1),(9,0,0)]):
                writer.writerow([i,1700000000000000000+i*12000000,s,a,b])
        events=[]
        Observations([step],events.append).run(path)
        self.assertEqual(step.report['trace']['exchange_counts'],{'sampled_sequence':1,'missing_channels':1})
        first, missing = events[0]['exchange_samples']
        self.assertEqual((first['request_index'],first['reply_index'],first['reset_index']), (1,3,4))
        self.assertFalse(first['release_source_proven'])
        self.assertEqual(missing['missing'], ['Returns[9]'])
        key = 'phase',8,9
        visits = BranchVisits({key:dict(branch=row['id'],state='唯一直接写点')},{},{},
                              program_exits={row['id']:dict(row,end=9)})
        visits.run(path)
        actual = visits.event(key,{'采集ID':'20260111000000','样本索引':5,'计时状态':'完整'})
        self.assertEqual(json.loads(actual['请求回执采样']),events[0]['exchange_samples'])
        self.assertEqual(row['duty'], before)
        self.assertEqual(row['duty']['level'],'暂定')

    def test_intermediate_step_needs_a_unique_first_write(self):
        step = self.step(transport())
        row, = step.report['exits']
        branch = row['id']
        key = 'phase',8,10
        frame = Timeline(list(range(6)),list(range(6)),[False]*6,set(),
                         {'phase':[1,2,8,8,8,10], 'Box[1]':[0,1,1,1,0,0], 'Returns[7]':[0,0,0,1,1,0]})
        for branches in ([branch],[branch,'unrelated']):
            origin = dict(routes=[dict(kind='同段连续写步',hops=[branches,['next']])])
            visits = BranchVisits({key:dict(state='端点间存在中间步',origin=origin)},{},{},
                                  program_exits={branch:dict(row,end=9)})
            visits.replay(1,frame,['phase'])
            sample = visits.event(key,{'样本索引':5,'计时状态':'完整'})['请求回执采样']
            if len(branches)==1:
                self.assertEqual(json.loads(sample)[0]['status'],'sampled_sequence')
            else:
                self.assertEqual(sample,'')

    def test_no_fresh_response_across_missing_or_coincident_samples(self):
        flow, = self.outlet(transport())['retained_signals']
        reader = ExchangeObservations([flow])
        def check(ack, *, gaps=None, estimated=False, values=None, request=None):
            data = {'Phase':values or [1,2,8,8,8,9], 'Box[1]':request or [0,1,1,1,0,0], 'Returns[7]':ack}
            frame = Timeline(list(range(6)),list(range(6)),[estimated]*6,set(),data,signal_cuts=gaps or {})
            return reader.observe(frame,'Phase',5)[0]['status']
        good = [0,0,0,1,1,0]
        self.assertEqual(check(good,gaps={'Box[1]':{3}}),'discontinuous')
        self.assertEqual(check(good,estimated=True),'missing_or_estimated_sample')
        self.assertEqual(check([0,0,None,1,1,1]),'missing_or_estimated_sample')
        self.assertEqual(check([1,1,1,1,1,1]),'preexisting_reply')
        self.assertEqual(check([0,1,1,1,1,0]),'coincident_edges')
        self.assertEqual(check([0,0,0,0,1,0]),'coincident_edges')
        self.assertEqual(check([0,0,0,0,0,0]),'no_reply_before_reset')
        self.assertEqual(check(good, request=[0,1,1,1,0,1]),'request_reasserted')
        self.assertEqual(check(good, values=[9,2,8,8,8,9]),'request_visit_uncertain')
        self.assertEqual(check(good, values=[1,2,1,8,8,9]),'request_visit_uncertain')
