import csv
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
from argparse import Namespace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from plc_trace.analysis.wait_conditions import bind, operands, truth
from plc_trace.analysis.wait_steps import WaitIndex
from plc_trace.runtime.understanding import run
from plc_trace.source.source_expressions import SourceConditions, source_condition, valid_scalar
from plc_trace.trace.wait_observations import Observations
from tests.test_plcopen_trace_control import compare, ladder, move, network, operand, port, program


def declarations(names, box):
    return f'<{box}>' + ''.join(f'<variable name="{n}"><type><{t}/></type></variable>' for n,t in names) + f'</{box}>'


def st(text):
    return f'<body><ST><![CDATA[{text}]]></ST></body>'


def project(code, peers='', extra=()):
    fields = [('Phase', 'INT'), ('Peer', 'INT'), ('Present', 'BOOL'), ('Permit', 'BOOL'),
              ('Escape', 'BOOL'), ('Spare', 'BOOL'), *extra]
    return ('<project>' + declarations(fields, 'globalVars') + program('Cell', st(code))
            + (program('Feeder', st(peers)) if peers else '') + '</project>')


CONSUMER = '''CASE Phase OF
 1: IF Present THEN Phase:=8; END_IF;
 8: IF Present AND (Permit OR (Escape AND Spare)) THEN Phase:=9; END_IF;
 9: Permit:=FALSE; Phase:=1;
 END_CASE;'''
PRODUCER = '''CASE Peer OF
 11: Permit:=TRUE; Peer:=12;
 12: IF NOT Permit THEN Peer:=11; END_IF;
 END_CASE;'''


class WaitStepsTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.xml = self.root/'fixture.xml'

    def index(self, data):
        self.xml.write_text(data, encoding='utf-8')
        return WaitIndex(self.xml)

    def step(self, index, name='Phase=8'):
        key, = index.targets([name])
        return index.analyze(*key)

    def csv(self, cols, rows, name='20260111000000_00001.csv'):
        path = self.root/name
        with path.open('w', newline='') as stream:
            writer = csv.writer(stream)
            writer.writerows([['TraceType','Continuous'],['SampleTimingType','interval'],['Index','RawTime',*cols]])
            for i, *values in rows:
                writer.writerow([i,1700000000000000000 + 12000000*i,*values])
        return path

    def replay(self, step, path):
        events = []
        recordings = Observations([step], events.append).run(path)
        return events, step.report['trace'], recordings

    def test_unannotated_handshake_optional_arm_and_entry_proof(self):
        index = self.index(project(CONSUMER, PRODUCER))
        s = self.step(index).report
        self.assertEqual(s['classification'], 'wait')
        e, = s['exits']
        roles = {c['condition']: c for c in e['conditions']}
        self.assertEqual(roles['Permit']['handshake_peers'], ['Peer'])
        self.assertFalse(roles['Permit']['required'])
        self.assertTrue(roles['Present']['at_known_entry'])
        self.assertEqual({(w['controller'], w['step'], w['level']) for w in s['signal_writers']['Permit']},
                         {('Phase',9,False), ('Peer',11,True)})
        self.assertEqual(self.step(index,'Peer=12').report['classification'], 'wait')

    def test_active_low_and_separate_unguarded_entry(self):
        model = project(CONSUMER.replace('Permit OR','NOT Permit OR').replace('Permit:=FALSE','Permit:=TRUE'),
                        PRODUCER.replace('NOT Permit','Permit').replace('Permit:=TRUE','Permit:=FALSE') +
                        ' IF ForceEntry AND Peer=20 THEN Phase:=8; END_IF;')
        s = self.step(self.index(model)).report
        roles = {r['condition']:r for r in s['exits'][0]['conditions']}
        self.assertEqual(roles['NOT (Permit)']['handshake_peers'], ['Peer'])
        self.assertFalse(roles['Present']['at_known_entry'])

    def test_unrelated_writer_and_program_local_alias_isolation(self):
        locals_ = '<interface>' + declarations([('Phase','INT'),('Permit','BOOL')], 'localVars') + '</interface>'
        model = '<project>'+program('Cell', locals_ + st(CONSUMER))+program('Feeder',locals_ +
            st(PRODUCER.replace('Peer','Phase')))+ '</project>'
        index = self.index(model)
        s = self.step(index, 'Cell.Phase=8').report
        self.assertFalse(s['peer_controllers'])
        self.assertIn('Cell.Permit',s['signal_writers'])
        self.assertEqual(s['classification'],'review')
        model = project(CONSUMER, PRODUCER.replace('NOT Permit','Spare'))
        self.assertEqual(self.step(self.index(model)).report['classification'], 'review')

    def test_peer_state_requires_a_real_writer_and_a_local_exit_test(self):
        index = self.index(project('CASE Phase OF 1: Phase:=8; 8: IF Peer=12 THEN Phase:=9; END_IF; END_CASE;',PRODUCER))
        s = self.step(index).report
        self.assertIn('peer_step',s['exits'][0]['evidence'])
        self.assertEqual(s['peer_controllers'],['Peer'])

    def test_motion_call_is_distinct_from_position_name(self):
        nodes = (network(100,'8：走交接等待位')+ operand(1,'Phase')+operand(2,'8')+compare(3,1,2)+operand(4,'9')
                 +'<block localId="6" typeName="MC_MoveAbsolute" instanceName="Traverse"><inputVariables>'
                 +port('Execute',3)+'</inputVariables></block>'+move(5,3,4,'Phase'))
        model = '<project>'+program('Line',ladder(nodes))+'</project>'
        s=self.step(self.index(model)).report
        self.assertEqual(s['classification'], 'action')
        self.assertTrue(any(e['kind'].upper()=='MC_MOVEABSOLUTE' for e in s['effects']))
        for heading in ('等待来料', '机构退回', ''):
            mutated=self.step(self.index(model.replace('走交接等待位', heading))).report
            self.assertEqual((mutated['classification'], mutated['duty']), (s['classification'], s['duty']))

    def test_decimal_and_variable_comparisons_propagate_unknown(self):
        expr = bind(source_condition('Pressure >= 2.5 AND (Temp = 3.5 OR Left=Right)'), str.lower)
        self.assertEqual(set(operands(expr)), {'pressure','temp','left','right'})
        self.assertIs(truth(expr, {'pressure':1}), False)
        self.assertIsNone(truth(expr, {'pressure':3.5,'left':1}))
        self.assertIs(truth(expr, {'pressure':3.5,'temp':3.5}), True)

    def test_typed_pressure_limits_preserve_the_guard_without_creating_input_tags(self):
        parser = SourceConditions()
        for literal in ('real#0', 'LREAL#-1.5E+3'):
            pred = parser.relational('Pressure[2]', '=', literal)
            self.assertEqual(parser.definitions[pred.args[0]]['reads'], ['Pressure[2]'])
            self.assertIn(literal, parser.expand(pred.text()))
        self.assertFalse(valid_scalar('REAL#Bad'))
        self.assertFalse(valid_scalar('LREAL#1.5Missing'))

    def test_trace_dwell_and_optional_arm_releases_without_permission(self):
        s=self.step(self.index(project(CONSUMER,PRODUCER)))
        p=self.csv(['phase:INT','Peer:INT','Present:BOOL','Permit:BOOL','Escape:BOOL','Spare:BOOL'],
                   [(0,1,11,1,0,0,1),(1,8,11,1,0,0,1),(2,8,12,1,0,1,1),(3,9,12,1,0,1,1),(4,1,11,1,0,0,1)])
        events,total,_=self.replay(s,p)
        e, = events
        g, = e['direct_exit_candidates']
        self.assertEqual((e['dwell_ms'], total['sampled_release_events'], g['release_index']), (24,1,2))
        self.assertEqual(g['necessary_sampled_changes'], ['Escape'])
        self.assertTrue(g['conditions']['Permit']['seen_false'])
        self.assertEqual(e['peers']['Peer']['entered_before_exit_ms'],12)
        self.assertEqual(e['peers']['Peer']['next_after_exit_ms'],12)

    def test_unmeasured_signals_remain_unknown_and_long_dwell_is_not_a_cause(self):
        s=self.step(self.index(project(CONSUMER,PRODUCER)))
        p=self.csv(['Phase:INT','Peer:INT'],[(0,1,11),(1,8,11),(2,8,12),(3,9,12)])
        e,t,_=self.replay(s,p)
        self.assertEqual(t['observation'],'step_exit_sampled')
        g,=e[0]['direct_exit_candidates']
        self.assertEqual(g['status'],'insufficient_samples')
        self.assertIsNone(g['conditions']['Permit']['at_exit'])
        self.assertEqual(t['observed_condition_waits'],0)

    def test_no_step_or_time_can_cross_a_gap_or_two_capture_boundaries(self):
        s=self.step(self.index(project(CONSUMER,PRODUCER)))
        self.csv(['Phase:INT'],[(0,1),(1,8),(4,8),(5,9)])
        self.csv(['Phase:INT'],[(0,8),(1,9),(2,1),(3,8)],'20260112000000_00001.csv')
        e,t,rec=self.replay(s,self.root)
        self.assertEqual((len(rec),len(e),t['observed_exits'],t['complete_dwells']),(2,4,2,0))
        self.assertTrue(all(i['dwell_ms'] is None for i in e))

    def test_unknown_design_can_have_a_directly_sampled_sensor_wait(self):
        s=self.step(self.index(project('CASE Phase OF 1: Phase:=8; 8: IF Present THEN Phase:=9; END_IF; END_CASE;')))
        self.assertEqual(s.report['classification'],'review')
        p=self.csv(['Phase:INT','Present:BOOL'],[(0,1,'FALSE'),(1,8,'FALSE'),(2,8,'FALSE'),(3,9,'TRUE')])
        e,t,_=self.replay(s,p)
        self.assertEqual(t['observed_condition_waits'],1)
        self.assertEqual(e[0]['direct_exit_candidates'][0]['necessary_sampled_changes'],['Present'])

    def test_native_records_align_only_at_equal_timestamps(self):
        s=self.step(self.index(project('CASE Phase OF 1: Phase:=8; 8: IF Present THEN Phase:=9; END_IF; END_CASE;')))
        def channel(n,values,times):
            return f'<TraceVariable VarName="{n}"><Values>{values}</Values><Timestamps>{times}</Timestamps></TraceVariable>'
        phase=channel('Phase','1,8,8,9','0,10,20,30')
        data='<Data><TraceRecord>'+phase+channel('Present','FALSE,TRUE','10,29')+'</TraceRecord><TraceRecord>'+phase+channel(
            'Present','FALSE,FALSE,FALSE,TRUE','0,10,20,30')+'</TraceRecord></Data>'
        p=self.root/'capture.trace'
        p.write_text(data)
        e,t,_=self.replay(s,p)
        self.assertIsNone(e[0]['direct_exit_candidates'][0]['gate_at_exit'])
        self.assertEqual((t['segments'],t['sampled_release_events']), (2,1))

    def test_smc2_grid_binds_numbered_note_and_inverted_contact(self):
        def arg(key,val):
            return {'__type':'PRM','Arg':key,'Var':val}
        cells=[{'__type':'F','Name':'EQ','X':0,'In':[arg('IN1','Cycle'),arg('IN2','8')]},
               {'__type':'LD','X':1,'Var':'Busy','Not':True},
               {'__type':'F','Name':'MOVE','X':2,'In':[arg('IN','9')],'Out':[arg('OUT','Cycle')]}]
        raw=json.dumps({'CMT':'8-等待设备空闲','CLs':cells},ensure_ascii=False)
        s=self.step(self.index('<smc2><entry type="json" name="Unit"><![CDATA['+raw+']]></entry></smc2>'),'Cycle=8').report
        self.assertEqual((s['classification'],s['duty']['level']),('review','暂定'))
        self.assertIn('NOT (Unit::Busy)',[r['condition'] for r in s['exits'][0]['conditions']])

    def test_ambiguous_unqualified_controller_requires_selection(self):
        decl='<interface>'+declarations([('Phase','INT')],'localVars')+'</interface>'
        body=decl+st('CASE Phase OF 8: Phase:=9; END_CASE;')
        i=self.index('<project>'+program('Alpha',body)+program('Bravo',body)+'</project>')
        with self.assertRaisesRegex(ValueError,'唯一'):
            i.targets(['Phase=8'])
        self.assertEqual(len(i.targets(['Alpha.Phase=8','Alpha.Phase=8'])),1)

    def test_declared_timer_output_and_untyped_q_are_different(self):
        body=st('CASE Phase OF 1: Phase:=8; 8: IF Delay.Q THEN Phase:=9; END_IF; END_CASE;')
        def model(kind):
            timer='<variable name="Delay"><type><derived name="'+kind+'"/></type></variable>'
            return '<project><globalVars>'+timer+'</globalVars>'+program('P',body)+'</project>'
        self.assertEqual(self.step(self.index(model('TON'))).report['classification'],'wait')
        self.assertEqual(self.step(self.index(model('Inspector'))).report['classification'],'review')

    def test_register_updated_by_another_step_does_not_establish_peer_identity(self):
        code='CASE Phase OF 1: Phase:=8; 8: IF Mode=3 THEN Phase:=9; END_IF; END_CASE;'
        peer='CASE Peer OF 1: IF Mode=1 THEN Mode:=3; END_IF; Peer:=2; 2: Peer:=1; END_CASE;'
        s=self.step(self.index(project(code,peer,extra=[('Mode','INT')]))).report
        self.assertEqual(s['classification'],'review')
        self.assertEqual(s['peer_controllers'],[])

    def test_simultaneous_alternative_releases_have_no_single_necessary_signal(self):
        code='CASE Phase OF 1: Phase:=8; 8: IF Permit OR Escape THEN Phase:=9; END_IF; END_CASE;'
        s=self.step(self.index(project(code)))
        p=self.csv(['Phase:INT','Permit:BOOL','Escape:BOOL'],[(0,1,0,0),(1,8,0,0),(2,9,1,1)])
        e,t,_=self.replay(s,p)
        self.assertEqual(t['sampled_release_events'],1)
        self.assertEqual(e[0]['direct_exit_candidates'][0]['necessary_sampled_changes'],[])
        self.assertEqual(t['observed_condition_waits'],1)

    def test_submillisecond_time_and_unknown_sample_do_not_create_a_release(self):
        s=self.step(self.index(project('CASE Phase OF 1: Phase:=8; 8: IF Present THEN Phase:=9; END_IF; END_CASE;')))
        p=self.csv(['Phase:INT','Present:BOOL'],[(0,1,0),(1,8,0),(2,8,''),(3,9,1)])
        data=p.read_text()
        for i in range(4):
            data=data.replace(str(1700000000000000000+i*12000000),str(1700000000000000000+i*125000))
        p.write_text(data)
        e,t,_=self.replay(s,p)
        self.assertEqual(t['dwell_ms']['median'],0.25)
        self.assertEqual(t['sampled_release_events'],0)

    def test_failed_rebuild_keeps_existing_output_and_inputs(self):
        self.xml.write_text(project(CONSUMER,PRODUCER))
        args=Namespace(source=str(self.xml),trace=None,sample_interval_ms=None,out=str(self.root/'out'),
                       step=['Phase=8'],force=False)
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            report = run(args)
            self.assertEqual(report['classifications'], {'wait': 1})
            self.assertEqual({p.name for p in Path(args.out).iterdir()}, {'过程', 'wait_steps.csv'})
            self.assertEqual(Path(report['summary']), Path(args.out) / 'wait_steps.csv')
            self.assertEqual(report['delivery_dir'], report['out'])
            original={p.relative_to(args.out):p.read_bytes() for p in Path(args.out).rglob('*') if p.is_file()}
            args.force=True
            args.step=['Missing=888']
            with self.assertRaises(ValueError):
                run(args)
            self.assertEqual(original,{p.relative_to(args.out):p.read_bytes() for p in Path(args.out).rglob('*') if p.is_file()})
            args.out=str(self.root)
            with self.assertRaisesRegex(ValueError,'分开'):
                run(args)

    def test_legacy_trace_reader_still_reports_malformed_integer_location(self):
        from plc_trace.trace.trace_to_pairs import parse_omron_trace
        trace = self.csv(['Phase:INT'], [(0,1),(1,'broken')])
        with self.assertRaisesRegex(ValueError, '5: Phase 的整型值无效'):
            parse_omron_trace(trace)

    def test_independent_reset_write_prevents_entry_invariant(self):
        source = project(CONSUMER, PRODUCER).replace('</project>',program('Reset',st('IF Restart THEN Phase:=8; END_IF;'))+'</project>')
        step = self.step(self.index(source)).report
        entry = next(item for item in step['entries'] if item['from_step'] is None)
        self.assertEqual(entry['source']['scope'],'Reset')
        check = next(c for c in step['exits'][0]['conditions'] if c['condition'] == 'Present')
        self.assertFalse(check['at_known_entry'])

    def test_heading_cannot_promote_unproved_alternative_guards(self):
        base=network(100,'8：等待放料许可')+operand(1,'Phase')+operand(2,'8')+compare(3,1,2)
        from tests.test_plcopen_trace_control import contact
        branches=(contact(4,[3],'Permit')+operand(5,'9')+move(6,4,5,'Phase')
                  +contact(7,[3],'Skip')+operand(8,'99')+move(9,7,8,'Phase'))
        s=self.step(self.index('<project>'+program('Line',ladder(base+branches))+'</project>')).report
        self.assertEqual(s['classification'],'review')
        self.assertNotIn('scoped_wait_comment_and_guard',s['design_evidence'])
        self.assertTrue(all(e['classification']=='review' for e in s['exits']))
