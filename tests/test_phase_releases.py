"""Exercise independent release families and exclusions under unrelated project symbols."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests import reported_workbook
from openpyxl import load_workbook
from plc_trace.cli import main

from plc_trace.analysis.phase_contracts import CompletionContracts
from plc_trace.analysis.phase_coverage import unpaired_writes
from plc_trace.analysis.wait_steps import WaitIndex
from plc_trace.trace.phase_replay import PhaseTiming
from tests.test_plcopen_trace_control import compare, contact, ladder, network, operand, port, program
from tests.test_step_phases import CALL, TYPE, model, samples

TON = '<variable name="Hold"><type><derived name="TON"/></type></variable>'
PORT = '<variable name="Wire" address="%IW42"><type><WORD/></type></variable>'
WORD = '<variable name="Answer"><type><INT/></type></variable>'


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'cell.xml'

    def analyze(self, xml):
        self.path.write_text(xml, encoding='utf-8')
        index = WaitIndex(self.path)
        report, = index.analyze('phase', 8).report['exits']
        return index, report['phase_plan']

    def timer(self, input_gate='Phase=8 AND Travel.Done', preset='T#225ms', suffix='', optional=False):
        call = f'Hold(IN:={input_gate}, PT:={preset});'
        guard = 'Present AND Travel.Done AND ' + ('(Escape OR Hold.Q)' if optional else 'Hold.Q')
        doc = model(guard=guard, producer='', additions=TON)
        return self.analyze(doc.replace('CASE Phase', call + suffix + ' CASE Phase'))

    def test_timer_after_feedback_and_parallel_bypass(self):
        for optional in (False, True):
            _, p = self.timer(optional=optional)
            self.assertEqual([s['role'] for s in p['phases']], ['action','after'])
            release, = p['releases'].values()
            self.assertEqual((release['conditional'], release['preset']), (optional, 'T#225ms'))
            self.assertEqual('Escape' in p['after'], optional)
            self.assertIn('Travel.Done', release['input'])

    def test_wired_plcopen_timer_uses_input_pin_and_explicit_enable(self):
        base = network(100, '工艺延时') + operand(1, 'Phase') + operand(2, '8') + compare(3,1,2)
        base += contact(4,[3],'Travel.Done') + operand(5,'T#225ms') + contact(6,[0],'Escape')
        for enable, split in ((0,True),(6,False)):
            block = ('<block localId="7" typeName="TON" instanceName="Hold"><inputVariables>'
                     + port('EN',enable)+port('IN',4)+port('PT',5)+'</inputVariables></block>')
            clocks = program('ClockService', ladder(base+block))
            xml = model(guard='Present AND Travel.Done AND Hold.Q', producer='', additions=TON)
            _, plan = self.analyze(xml.replace('</project>', clocks+'</project>'))
            self.assertEqual(len(plan['phases']) == 2, split)
            if split:
                self.assertEqual(plan['releases']['Hold.Q']['source']['node'],'7')

    def test_concurrent_reversed_unrelated_or_reused_timer_does_not_make_a_phase(self):
        for changes in ({'input_gate':'Phase=8'}, {'input_gate':'Phase=8 AND NOT Travel.Done'},
                        {'input_gate':'Phase=1 AND Travel.Done'}, {'input_gate':'Phase=8 AND Other.Done'},
                        {'preset':'T#0ms'}, {'suffix':' Hold.Q := TRUE;'}, {'suffix':' IF Spare THEN Hold(IN:=TRUE, PT:=T#1s); END_IF;'}):
            with self.subTest(changes=changes):
                _, p = self.timer(**changes)
                self.assertEqual(p['phases'], [])
                self.assertTrue(p['review'])
                self.assertIn('Hold.Q', p['remaining'])

    def input_response(self, address='%IW42', rhs='WORD_TO_INT(Wire)', writes='', monitor='Phase=8 AND Answer<>47'):
        code = f'Answer := {rhs};\n Hold(IN:={monitor}, PT:=T#1s);\n'
        doc = model(guard='Present AND Travel.Done AND Answer=47', producer='',
                    additions=TON + WORD + PORT.replace('%IW42',address))
        return self.analyze(doc.replace('CASE Phase', code + writes + ' CASE Phase'))

    def test_input_response_needs_independent_provenance_and_complementary_monitor(self):
        _, p = self.input_response()
        self.assertEqual(p['after'], 'Answer=47')
        self.assertEqual(p['releases']['Answer=47']['mapping'][-1]['address'], '%IW42')
        for changes in ({'address':'%QW42'}, {'address':'%IW42invalid'}, {'rhs':'Wire+1'},
                        {'writes':'IF Escape THEN Answer:=0; END_IF;'},
                        {'writes':'SpareCall(OUT=>Answer);'}, {'monitor':'Phase=8 AND Answer<>51'},
                        {'monitor':'Phase=1 AND Answer<>47'}, {'monitor':'Phase=8 AND (Answer<>47 OR Spare)'}):
            with self.subTest(changes=changes):
                _, p = self.input_response(**changes)
                self.assertEqual(p['after'], 'TRUE')
                self.assertIn('Answer=47',p['remaining'])

    def test_optional_parallel_command_keeps_its_mode_and_only_active_feedback_is_timed(self):
        call = CALL + CALL.replace('Travel','Press').replace('Present','Present AND Spare')
        guard = 'Present AND Travel.Done AND (NOT Spare OR Press.Done) AND Permit'
        _, p = self.analyze(model(calls=call,guard=guard,additions=TYPE % 'Press'))
        self.assertEqual(len(p['phases']),2)
        self.assertIn('NOT (Spare) OR Press.Done',p['done'])
        when = {c['feedback']:c['when'] for c in p['commands']}
        self.assertEqual(when,{'Travel.Done':'TRUE', 'Press.Done':'Spare'})
        base = [0,0,1,1,1,1,1,1]
        release = [0,0,0,0,0,1,1,1]
        def measure(extra):
            frame = samples(base, release, extra=extra)
            return PhaseTiming(p).measure(frame,1,7,'direct')[0]
        self.assertEqual(measure({'Spare':[0]*8})['after']['ms'],36)
        self.assertEqual(measure({'Spare':[1]*8,'Press.Done':[0,0,0,0,1,1,1,1]})['after']['ms'],12)
        self.assertEqual(measure({})['action']['status'],'missing_signal')
        self.assertEqual(measure({'Spare':[0,1,1,0,0,0,0,0]})['after']['status'],'participation_changed')
        _, unsafe = self.analyze(model(calls=call,guard=guard.replace('NOT Spare','Escape'),additions=TYPE % 'Press'))
        self.assertFalse(unsafe['phases'])

    def test_switched_request_and_independent_sensor_inputs_survive_renaming(self):
        unit = ('function','Stroke')
        scan = SimpleNamespace(units={'stroke':{unit}}, ambiguous_units=set(),
            directions={(unit,'head'):{'inoutvars'},(unit,'forward'):{'inputvars'},(unit,'ok'):{'tempvars'}})
        def row(line, op, target, condition):
            return dict(scope='Stroke::body', command=op, arguments=target, guard=condition, definition_guard=condition,
                        guard_complete=True, source_line=line, node=str(line), start='', network='1',comment='')
        rows = [row(1,'coil_set','Head.Request','Forward'), row(2,'coil_reset','Head.Request','NOT Forward'),
                row(3,'coil_write','OK','(Forward AND Head.Front) OR (NOT Forward AND Head.Rear)'),
                row(4,'coil_write','Head.Ack','OK AND EN')]
        def bind(inputs, *, role=False):
            resolver = CompletionContracts(scan)
            resolver.read({'native_commands':inputs})
            site = dict(kind='Stroke', target='Head=Car[2];Forward=1')
            return resolver.request_bindings(site, str) if role else list(resolver.resolve(site,str,{'car[2].ack'}))
        bound, = bind(rows)
        self.assertEqual(bind(rows, role=True), [bound])
        self.assertEqual(bind([*rows[:2], row(3,'coil_write','OK','Head.Request'), rows[3]], role=True), [])
        self.assertEqual((bound['feedback'],bound['ready_when'],bound['requests']),('Car[2].Ack','Car[2].Front',['Car[2].Request']))
        self.assertFalse(bind(rows[:1]+rows[2:]))
        self.assertFalse(bind([*rows, row(5,'coil_write','OK','TRUE')]))

    def test_coverage_tracks_all_exits_even_without_actions_or_with_unresolved_gates(self):
        index, _ = self.timer(input_gate='Phase=8')
        plans, coverage = {}, {}
        index.delivery_kinds(plans, coverage)
        self.assertEqual(set(index.index.writes), set(coverage))
        by_step = {r['起步']:r for r in coverage.values() if r['控制器']=='Phase'}
        self.assertEqual(by_step[8]['拆分核对'], '拆分待核')
        self.assertIn('Hold.Q', by_step[8]['其余门控'])
        self.assertEqual(by_step[1]['拆分核对'], '未见本步调用')
        self.assertLess(set(plans), set(coverage))

    def test_raw_writer_without_a_transition_keeps_its_reason_and_location(self):
        index, _ = self.timer()
        edge = next(e for e in index.index.writes.values() if e.start == 8)
        base = dict(scope='Cell', variable='Phase', target=13, starts=[8], issue='', source_line=40,
                    node='test', guard='FALSE')
        index.raw_move_sites = [base, dict(base, source_line=50, guard='', issue='unresolved device output'),
                                dict(base, source_line=60, starts=[], guard='Alarm', target=0),
                                dict(base, source_line=70, guard='Phase=8 AND Spare AND NOT Spare')]
        audit = {r['XML行']:r for r in unpaired_writes(index)}
        self.assertEqual([audit[n]['写点核对'] for n in (40,50,60,70)],
                         ['门控恒假','门控待核','未限定具体起步','门控恒假'])
        self.assertEqual(audit[50]['上游起步候选'],'8')
        self.assertEqual(audit[60]['写入目标值'],0)
        self.assertEqual(edge.end,9)
        index.channels['bins[1]'] = 'Bins[1]'
        index.globals.add('bins')
        index.raw_move_sites.append(dict(base, source_line=80, variable='Bins[6]', starts=[],target=0,guard='Alarm'))
        orphan, = [r for r in unpaired_writes(index) if r['XML行']==80]
        self.assertEqual(orphan['控制器'],'Bins[6]')
        self.assertIn('未定位到成对出口',orphan['门控或待核原因'])

    def test_public_workbook_splits_every_proven_exit_in_one_renamed_project(self):
        terminal = ('9: Permit:=FALSE; Phase:=13; '
                    '13: Press(Execute:=Present); IF Present AND Press.Done AND Hold.Q THEN Phase:=17; END_IF; '
                    '17: Clamp(Execute:=Present); IF Present AND Clamp.Done AND Clock.Q THEN Phase:=19; END_IF; '
                    '19: Phase:=1;')
        defs = TON + TON.replace('Hold','Clock') + TYPE % 'Press' + TYPE % 'Clamp'
        xml = model(additions=defs).replace('9: Permit:=FALSE; Phase:=1;',terminal)
        clocks = 'Hold(IN:=Phase=13 AND Press.Done, PT:=T#250ms); Clock(IN:=Phase=17, PT:=T#30ms);'
        self.path.write_text(xml.replace('CASE Phase', clocks + 'CASE Phase'), encoding='utf-8')
        trace = self.path.parent / '20260801090000_00001.csv'
        steps = (1,8,8,9,13,13,17,17,19,1)
        trace.write_text('TraceType,Continuous\nSampleTimingType,interval\nIndex,RawTime,Phase:INT\n'
                         + ''.join(f'{n},{1700000000000000000 + n*12000000},{value}\n' for n,value in enumerate(steps)))
        dest = self.path.parent / 'out'
        args = ['plc_cli.py','trace','--source',str(self.path),'--trace',str(trace),'--out',str(dest)]
        with patch('sys.argv', args), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            main()
        book = load_workbook(reported_workbook(dest), read_only=True)
        try:
            coverage = iter(book['拆分核对'].values)
            fields = next(coverage)
            ledger = [dict(zip(fields, r)) for r in coverage]
            cases = {(r['起步'],r['目标步']) for r in ledger if r['控制器']=='Phase' and r['拆分核对']=='已拆分'}
            self.assertEqual(cases, {(8,9),(13,17)})
            main_rows = list(book['时序拆解'].values)[2:]
            starts = {(r[3],r[8],r[9]) for r in main_rows if r[8]}
            for step,end,done in ((8,9,'Travel.Done'),(13,17,'Press.Done')):
                self.assertIn(('动作', f'Phase={step}', done),starts)
                self.assertIn(('等待', f'Phase={step} AND {done}', f'Phase={end}'),starts)
            self.assertFalse(any(r[2]=='Clamp.Done' for r in starts))
            sources = {(r['起步'],r['目标步']) for r in ledger if r['控制器']=='Phase'}
            self.assertEqual(sources,{(1,8),(8,9),(9,13),(13,17),(17,19),(19,1)})
            parents = {tuple(row[1:3]) for row in list(book['实测跳变'].values)[1:]}
            self.assertEqual(parents,{(f'Phase={a}',f'Phase={b}') for a,b in zip(steps,steps[1:]) if a!=b})
        finally:
            book.close()
