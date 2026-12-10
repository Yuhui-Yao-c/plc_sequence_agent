"""Source binding, sampling boundaries and the entry-one phase contracts."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from tests import reported_workbook
from openpyxl import Workbook, load_workbook

from plc_trace.cli import main
from plc_trace.analysis.step_phases import capture_boundaries
from plc_trace.output.gen_workstation_xlsx import generate as workbook

from plc_trace.analysis.wait_steps import WaitIndex
from plc_trace.analysis.phase_contracts import CompletionContracts
from plc_trace.trace.phase_replay import PhaseTiming, PhaseReplay, association, build_phase_report
from plc_trace.trace.wait_observations import Timeline
from plc_trace.output.step_phases import write_phase_sheet
from tests.test_wait_steps import project, PRODUCER, st
from tests.test_plcopen_trace_control import ladder, move, operand, compare, network, port, program

CALL = 'Travel(Execute:=Present, Position:=6);'
BODY = 'CASE Phase OF 1: Phase:=8; 8: %s IF %s THEN Phase:=9; END_IF; 9: Permit:=FALSE; Phase:=1; END_CASE;'
TYPE = '<variable name="%s"><type><derived name="MC_MoveAbsolute"/></type></variable>'


def model(calls=CALL, guard='Present AND Travel.Done AND Permit', additions='', producer=PRODUCER):
    return project(BODY % (calls, guard), producer).replace('</globalVars>', TYPE % 'Travel'+additions+'</globalVars>')


def samples(done, grant, mode=None, *, extra=None):
    n = len(done)
    columns = {'Phase': [1]+[8]*(n-2)+[9], 'Present': mode or [1]*n, 'Travel.Done': done, 'Permit': grant}
    return Timeline(list(range(n)), [12*i for i in range(n)], [False]*n, set(), {**columns, **(extra or {})})


class PhaseTests(unittest.TestCase):
    def setUp(self):
        td = TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)

    def plan(self, xml=None):
        f = self.root/'controls.xml'
        f.write_text(xml or model(), encoding='utf-8')
        index = WaitIndex(f)
        step = index.analyze(*index.targets(['Phase=8'])[0])
        return step.exits[0].report.get('phase_plan')

    def test_instance_bound_normal_exit_and_peer(self):
        p = self.plan()
        self.assertEqual([(v['kind'],v['role']) for v in p['phases']], [('动作','action'),('等待','after')])
        self.assertEqual(p['commands'][0]['feedback'], 'Travel.Done')
        self.assertEqual({w['controller'] for w in p['writers']['Permit']}, {'Peer','Phase'})
        self.assertIn('Permit',p['exit_guard'])
        self.assertNotIn('Permit',p['phases'][0]['start'])
        self.assertEqual(len(self.plan(model(guard='Present AND Travel.Done'))['phases']),1)
        wrong = self.plan(model(guard='Present AND Other.Done AND Permit', additions=TYPE % 'Other'))
        self.assertFalse(wrong and wrong['phases'])

    def test_explicit_output_and_prelaunch_grant(self):
        p = self.plan(model(CALL.replace('Present', 'Present AND Permit').replace(');', ', Done=>Finished);'),
                            'Present AND Permit AND Finished',
                            '<variable name="Finished"><type><BOOL/></type></variable>'))
        self.assertEqual([x['role'] for x in p['phases']],['before','action'])
        self.assertEqual(p['mode'],'Present')
        self.assertEqual(p['commands'][0]['feedback'],'Finished')
        f = samples([0]*8, [0,0,0,1,1,1,1,1], extra={'Finished':[0,0,0,0,0,1,1,1]})
        r, _, _ = PhaseTiming(p).measure(f,1,7,'direct')
        self.assertEqual([r[k]['ms'] for k in ('before','action')],[24,24])

    def test_parallel_last_completion_and_bypasses(self):
        p = self.plan(model(CALL+CALL.replace('Travel','Lift'), 'Present AND Travel.Done AND Lift.Done AND Permit', TYPE % 'Lift'))
        f = samples([0,0,1,1,1,1,1,1], [0,0,0,0,0,1,1,1], extra={'Lift.Done':[0,0,0,0,1,1,1,1]})
        r,_,_ = PhaseTiming(p).measure(f,1,7,'direct')
        self.assertEqual(r['action']['ms'],36)
        self.assertEqual(r['after']['ms'],12)
        for expr in ('Present AND (Travel.Done OR Escape) AND Permit', 'Present AND Travel.Done AND (Permit OR Escape)'):
            with self.subTest(expr=expr):
                bypass = self.plan(model(guard=expr))
                self.assertFalse(bypass['phases'])
                self.assertTrue(bypass['review'])

    def test_confirmed_positive_zero_and_uncertain_same_window(self):
        timing = PhaseTiming(self.plan())
        done = [0,0,0,1,1,1,1,1]
        for grant, expected, bounds, status in (
                ([0,0,0,0,0,1,1,1],24,(12,36),'sampled'),
                ([0,0,1,1,1,1,1,1],0,(0,0),'already_ready'),
                (done,None,(0,12),'same_window')):
            with self.subTest(status=status):
                result,missing,tail = timing.measure(samples(done,grant),1,7,'direct')
                self.assertEqual(result['action']['ms'],24)
                wait = result['after']
                self.assertEqual((wait['ms'],wait['lower_ms'],wait['upper_ms'],wait['status']),
                                 (expected,*bounds,status))
                self.assertTrue(tail['ms']>0)
                self.assertEqual(missing,[])

    def test_missing_or_changed_conditions_no_false_time(self):
        timing = PhaseTiming(self.plan())
        done, grant = [0,0,0,1,1,1,1], [0,0,0,0,1,1,1]
        cases = [('stale_feedback', samples([1]*7,grant)),('signal_withdrawn',samples([0,0,1,0,1,1,1],grant)),
                 ('enable_interrupted',samples(done,grant,[1,1,1,0,1,1,1]))]
        for status, frame in cases:
            self.assertEqual(timing.measure(frame,1,6,'direct')[0]['action'],{'status':status})
        frame = samples(done,grant)
        del frame.columns['Permit']
        phases,missing,tail = timing.measure(frame,1,6,'direct')
        self.assertEqual((phases['action']['ms'],phases['after']['status'],missing,tail),(24,'missing_signal',['Permit'],None))
        frame.signal_cuts={'Travel.Done':{3}}
        self.assertEqual(timing.measure(frame,1,6,'direct')[0]['action']['status'],'sample_gap')

    def test_first_hop_preserves_sampled_internal_boundaries_and_never_attributes_parent_exit(self):
        p = self.plan()
        origin = dict(routes=[{'hops':[[p['branch']],['next']]}])
        co = dict(state='端点间存在中间步',origin=origin)
        self.assertEqual(association(co),(p['branch'],'source_first_hop'))
        self.assertEqual(association({'branch':'known','pending_exits':['unverified']}),(None,'ambiguous'))
        self.assertEqual(association({**co,'origin':{**origin,'other_routes':1}}),(None,'ambiguous'))
        frame = samples([0,0,1,1,1,1], [0,0,0,1,1,1])
        frame.columns['Phase'][-1] = 42
        events=[]
        replay=PhaseReplay({p['branch']:p},{('phase',8,42):co},{},events.append)
        replay.replay('r',frame,['Phase'])
        row, = events
        self.assertEqual(row['dwell_ms'],48)
        self.assertEqual(row['to'],42)
        self.assertEqual(row['phases']['after']['ms'],12)
        self.assertIsNone(row['residual'])
        del frame.columns['Travel.Done']
        events.clear()
        replay.replay('r',frame,['Phase'])
        self.assertIsNone(events[0]['phases']['after'].get('ms'))
        frame.cuts.add(3)
        events.clear()
        replay.replay('r',frame,['Phase'])
        self.assertTrue(all(r['status']=='censored' for r in events))

    def test_ld_real_instance_and_renamed_scope(self):
        def contact(n,prev,label):
            return f'<contact localId="{n}"><connectionPointIn><connection refLocalId="{prev}"/></connectionPointIn><variable>{label}</variable></contact>'
        nodes = network(100,'8-水平轴定位')+operand(1,'Phase')+operand(2,'8')+compare(3,1,2)
        nodes += '<block localId="7" typeName="MC_MoveRelative" instanceName="Cart"><inputVariables>'+port('Execute',3)+'</inputVariables></block>'
        nodes += contact(8,3,'Cart.Done')+operand(4,'9')+move(5,8,4,'Phase')
        p = self.plan('<project>'+program('Unit',ladder(nodes))+'</project>')
        self.assertEqual([x['kind'] for x in p['phases']],['动作'])
        self.assertEqual(p['commands'][0]['feedback'],'Unit.Cart.Done')

    def test_native_function_proof_survives_renaming_and_checks_output_direction(self):
        unit = ('function','LiftCycle')
        scan = SimpleNamespace(units={'liftcycle':{unit}}, ambiguous_units=set(),
                               directions={(unit,'tool'):{'inoutvars'}, (unit,'reached'):{'tempvars'}})
        def row(line, operation, target, guard):
            return dict(scope='LiftCycle::body', command=operation, arguments=target, guard=guard,
                        definition_guard=guard, guard_complete=True, source_line=line, node=str(line),
                        start='', network='1', comment='')
        commands = [row(2,'coil_write','Reached','Tool.At[Slot] AND Tool.Ready'),
                    row(3,'coil_set','Tool.Request','EN AND NOT Reached'),
                    row(4,'coil_reset','Tool.Confirmed','EN AND NOT Reached'),
                    row(5,'coil_reset','Tool.Request','EN AND Reached'),
                    row(6,'coil_set','Tool.Confirmed','EN AND Reached')]
        resolver = CompletionContracts(scan)
        resolver.read({'native_commands':commands})
        site = dict(kind='LiftCycle',target='Tool=Jaw[7];Slot=4')
        def matches():
            return list(resolver.resolve(site,str,{'jaw[7].confirmed'}))
        c, = matches()
        self.assertEqual(resolver.request_bindings(site, str), [c])
        for predicate in ('TRUE', 'Tool.Request', 'Tool.Confirmed', 'Tool.GenericAck'):
            with self.subTest(predicate=predicate):
                altered = CompletionContracts(scan)
                altered.read({'native_commands': [row(2, 'coil_write', 'Reached', predicate), *commands[1:]]})
                self.assertFalse(altered.request_bindings(site, str))
        self.assertEqual(c['feedback'], 'Jaw[7].Confirmed')
        self.assertIn('Jaw[7].At[4]',c['ready_when'])
        self.assertEqual(c['requests'],['Jaw[7].Request'])
        self.assertEqual(list(resolver.resolve(site,str,{'jaw[8].confirmed'})),[])
        scan.directions[unit,'tool']={'inputvars'}
        self.assertEqual(matches(),[])

    def test_other_controller_on_same_output_needs_ownership_evidence(self):
        extra = program('Recovery', st('CASE Peer OF 77: Travel(Execute:=Spare); IF Spare AND Travel.Done THEN Peer:=78; END_IF; END_CASE;'))
        p = self.plan(model().replace('</project>',extra+'</project>'))
        self.assertTrue(any('Peer=77' in w['guard'] for w in p['commands'][0]['other_writers']))
        f=samples([0,0,0,1,1,1,1],[0,0,0,1,1,1,1])
        timer=PhaseTiming(p)
        self.assertEqual(timer.measure(f,1,6,'direct')[0]['action']['status'],'owner_unverified')
        f.columns['Peer']=[20]*7
        self.assertEqual(timer.measure(f,1,6,'direct')[0]['action']['ms'],24)
        f.columns['Peer']=[77]*7
        f.columns['Spare']=[1]*7
        self.assertEqual(timer.measure(f,1,6,'direct')[0]['action']['status'],'concurrent_writer')

    def test_release_and_reset_inside_exit_scan_retains_bounds(self):
        p = self.plan()
        f = samples([0,0,1,1,1,1], [0]*6)
        result,_,tail = PhaseTiming(p).measure(f,1,5,'direct')
        self.assertEqual((result['after']['status'],result['after']['ms']),('exit_window',None))
        self.assertEqual((result['after']['lower_ms'],result['after']['upper_ms']),(24,48))
        self.assertIsNone(tail['ms'])
        f.columns['Travel.Done']=[0]*6
        result,_,_=PhaseTiming(p).measure(f,1,5,'direct')
        self.assertEqual(result['after']['status'],'same_window')
        self.assertIsNone(result['action']['ms'])

    def test_old_high_needs_reconfirmation_of_this_target(self):
        p=self.plan()
        p['commands'][0]['ready_when']='AtSlot6 AND Ready'
        f=samples([1]*6,[0,0,0,1,1,1],extra={'AtSlot6':[0]*6,'Ready':[1]*6})
        t=PhaseTiming(p)
        self.assertEqual(t.measure(f,1,5,'direct')[0]['action']['status'],'stale_feedback')
        f.columns['AtSlot6']=[1]*6
        r=t.measure(f,1,5,'direct')[0]
        self.assertEqual((r['action']['status'],r['action']['upper_ms']),('same_window',12))
        self.assertEqual(r['after']['ms'],24)

    def test_ld_done_connected_to_explicit_alias(self):
        n = network(100,'8-定位')+operand(1,'Phase')+operand(2,'8')+compare(3,1,2)
        n += ('<block localId="7" typeName="MC_MoveAbsolute" instanceName="Jaw"><inputVariables>'
              +port('Execute',3)+'</inputVariables><outputVariables><variable formalParameter="Done">'
              +'<connectionPointOut><expression>AtTarget</expression></connectionPointOut></variable></outputVariables></block>')
        n += '<contact localId="8"><connectionPointIn><connection refLocalId="3"/></connectionPointIn><variable>AtTarget</variable></contact>'
        n += operand(4,'9')+move(5,8,4,'Phase')
        p=self.plan('<project>'+program('Cell',ladder(n))+'</project>')
        self.assertEqual(p['commands'][0]['feedback'],'Cell.AtTarget')

    def test_workbook_and_recording_local_phase_ledger(self):
        plan=self.plan()
        key=plan['branch']
        trace = self.root/'20260111000000_00001.csv'
        trace.write_text('TraceType,Continuous\nSampleTimingType,interval\nIndex,RawTime,Phase:INT,Present:BOOL,Travel.Done:BOOL,Permit:BOOL\n'+
                         ''.join(f'{i},{1700000000000000000+i*12000000},{s},1,{int(i>=3)},{int(i>=5)}\n'
                                 for i,s in enumerate([1,8,8,8,8,8,8,9])), encoding='utf-8')
        build_phase_report(self.root,{key:plan},[key],{('phase',8,9):{'branch':key}},{},trace,None)
        row,=map(json.loads,(self.root/'trace_phase_visits.jsonl').read_text().splitlines())
        self.assertEqual((row['first_index'],row['exit_index'],row['dwell_ms']),(1,7,72))
        book=Workbook()
        cell=book.active.cell(1,1,'动作')
        write_phase_sheet(book,self.root,{key:cell})
        self.assertEqual(cell.hyperlink.location,"'步内拆解'!A2")
        self.assertEqual([(r[3],r[5],r[6]) for r in list(book['步内拆解'].values)[1:]],
                         [('动作',24,1),('等待',24,1)])

    def test_public_workbook_replaces_only_the_associated_parent_and_restores_old_plans(self):
        source = self.root / 'cell.xml'
        source.write_text(model().replace('9: Permit:=FALSE; Phase:=1;', '9: Permit:=FALSE; Phase:=12; 12: Phase:=1;'))
        trace = self.root / '20260111000000_00001.csv'
        # First visit reaches the source destination, the second skips it, the final one has no source route.
        steps = [1,8,8,8,8,8,8,9,12,1,8,8,8,8,8,8,12,1,8,77]
        done = {3,4,5,6,7,12,13,14,15}
        grant = {5,6,7,14,15}
        trace.write_text('TraceType,Continuous\nSampleTimingType,interval\nIndex,RawTime,Phase:INT,Present:BOOL,Travel.Done:BOOL,Permit:BOOL\n'
                         + ''.join(f'{i},{1700000000000000000+i*12000000},{s},1,{int(i in done)},{int(i in grant)}\n'
                                   for i,s in enumerate(steps)))
        out = self.root / 'delivery'
        args = ['plc_cli.py','trace','--source',str(source),'--trace',str(trace),'--out',str(out)]
        with patch('sys.argv', args), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            main()
        def inspect(path):
            book = load_workbook(path)
            try:
                sheet = book['时序拆解']
                self.assertEqual((sheet.max_column, sheet.cell(2,16).value), (16,'证据链'))
                data = [row for row in sheet.iter_rows(min_row=3) if row[8].value]
                target = [(r[3].value,r[8].value,r[9].value,r[6].value) for r in data if
                          r[8].value.startswith('Phase=8') and r[9].value != 'Phase=77']
                self.assertEqual(target, [('动作','Phase=8','Travel.Done',24),
                                          ('等待','Phase=8 AND Travel.Done','Phase=9',24)])
                phases = [r for r in data if r[9].value == 'Travel.Done' or r[8].value == 'Phase=8 AND Travel.Done']
                self.assertEqual(phases[1][3].row, phases[0][3].row+1)
                self.assertEqual([r[13].value for r in phases],[None,1])
                for r in phases:
                    self.assertIn('Permit', r[15].value)
                    link = r[3].hyperlink.location
                    self.assertEqual(book['步内拆解'].cell(int(link.split('!A')[1]),4).value,r[3].value)
                raw = {tuple(row[1:3]):row[3:6] for row in list(book['实测跳变'].values)[1:]}
                self.assertEqual(raw['Phase=8','Phase=9'],(1,1,72))
                self.assertEqual(raw['Phase=8','Phase=12'],(1,1,72))
                unknown, = [r for r in data if r[8].value == 'Phase=8' and r[9].value == 'Phase=77']
                self.assertEqual(unknown[3].value, '动作')
                self.assertIn('动作分类', unknown[15].value)
                return len(data)
            finally:
                book.close()
        size = inspect(reported_workbook(out))
        out = out / '过程'
        stats = json.loads((out/'workflow_status.json').read_bytes())['workstation_xlsx']
        self.assertEqual((stats['rows'],stats['phase_rows']), (size,2))

        # Old snapshots contain the same evidence, with no capture labels or first-hop column.
        plan_path = out/'trace_step_phases.json'
        saved = json.loads(plan_path.read_text())
        saved['schema'] = 1
        for plan in saved['branches'].values():
            for phase in plan['phases']:
                phase.pop('capture_start')
                phase.pop('capture_end')
        plan_path.write_text(json.dumps(saved))
        obs = out/'trace_branch_observations.csv'
        with obs.open(encoding='utf-8-sig', newline='') as stream:
            rows = list(csv.DictReader(stream))
        with obs.open('w', encoding='utf-8-sig', newline='') as stream:
            writer = csv.DictWriter(stream, [k for k in rows[0] if k!='首个源码分支'], extrasaction='ignore')
            writer.writeheader()
            writer.writerows(rows)
        output = self.root/'restored.xlsx'
        workbook(str(out/'trace_action_branches.csv'), out=str(output), run=str(out), sheet='trace步序采集表')
        self.assertEqual(inspect(output), size)

        # Re-render a legacy mixed exit whose saved plan cannot establish a split.
        kinds = out/'trace_step_kinds.json'
        contents = json.loads(kinds.read_text())
        record = contents['phase=8']
        key, = saved['branches']
        record['exit_kinds'][key].pop('duty')
        record['exit_kinds'][key]['classification'] = 'mixed'
        kinds.write_text(json.dumps(contents))
        saved['branches'][key].update(phases=[], review=['本步反馈归属待核'])
        plan_path.write_text(json.dumps(saved))
        workbook(str(out/'trace_action_branches.csv'), out=str(output), run=str(out), sheet='trace步序采集表')
        book = load_workbook(output, read_only=True)
        try:
            source_rows = [r for r in book.active.values if r[8:10] == ('Phase=8','Phase=9')]
            self.assertTrue(source_rows)
            self.assertTrue(all(r[3] == '动作' and '反馈归属待核' in r[14] for r in source_rows),
                            [(r[3], r[14]) for r in source_rows])
            self.assertTrue(all(r[3] in ('动作', '等待', '其它', '第三方动作') for r in list(book.active.values)[2:] if r[8] and r[9]))
        finally:
            book.close()
        plan_path.unlink()
        workbook(str(out/'trace_action_branches.csv'), out=str(output), run=str(out), sheet='trace步序采集表')
        book = load_workbook(output, read_only=True)
        try:
            self.assertNotIn('步内拆解', book.sheetnames)
            self.assertTrue(any(r[8:10] == ('Phase=8','Phase=12') for r in book.active.values))
        finally:
            book.close()

    def test_capture_boundaries_keep_prelaunch_grant_and_parallel_feedback(self):
        # Same command contract, independent permissions on either side of motion.
        xml = model(CALL.replace('Present', 'Present AND Permit')+CALL.replace('Travel','Lift').replace('Present','Present AND Permit'),
                    'Present AND Permit AND Travel.Done AND Lift.Done AND Escape', TYPE % 'Lift' + '<variable name="OtherPeer"><type><INT/></type></variable>',
                    PRODUCER + PRODUCER.replace('Peer','OtherPeer').replace('Permit','Escape')).replace(
                    '9: Permit:=FALSE;', '9: Permit:=FALSE; Escape:=FALSE;')
        p = self.plan(xml)
        phases = list(capture_boundaries(p, 'Phase=8', 'Phase=9'))
        self.assertEqual([(v['role'],v['capture_start'],v['capture_end']) for v in phases], [
            ('before','Phase=8','Permit'), ('action','Phase=8 AND Permit','Lift.Done AND Travel.Done'),
            ('after','Phase=8 AND Lift.Done AND Permit AND Travel.Done','Phase=9')])
        self.assertIn('Escape', phases[-1]['end'])
