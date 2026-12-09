import csv
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from plc_trace.analysis.branch_semantics import compare_exits, condition_text
from plc_trace.analysis.wait_steps import WaitIndex
from plc_trace.cli import main
from plc_trace.description.branch_readings import branch_reading
from plc_trace.source.source_expressions import source_condition
from plc_trace.trace.branch_report import delivery_evidence, observation_display_rows
from plc_trace.trace.branch_visits import BranchVisits, first_writes
from plc_trace.trace.wait_observations import Timeline
from tests.test_plcopen_trace_control import compare, contact, ladder, move, network, operand, program
from tests.test_step_phases import TYPE
from tests.test_wait_steps import project


CODE = '''CASE Phase OF
1: Phase:=8;
8: //夹具移动
    Feed(Execute:=NOT Present, Position:=4);
    IF Present THEN Phase:=9; ELSIF Feed.Done THEN Phase:=12; END_IF;
9: Phase:=20;
12: Phase:=20;
20: Phase:=1;
END_CASE;'''


class BranchSemanticsTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def source(self, code=CODE):
        path = self.root / 'machine.xml'
        path.write_text(project(code).replace('</globalVars>', TYPE % 'Feed' + '</globalVars>'), encoding='utf-8')
        return path

    def profiles(self, code=CODE):
        index = WaitIndex(self.source(code))
        state = ('phase', 8)
        return compare_exits(index, state, index.analyze(*state))

    def entry(self, levels, *, same_target=False):
        code = CODE.replace('THEN Phase:=9;', 'THEN Phase:=12;') if same_target else CODE
        source = self.source(code)
        goal = 12 if same_target else 20
        path = self.root / '20261012080000_00001.csv'
        samples = [(1, 0, 0)]
        for before, after in levels:
            samples.extend([(8, *before), (8, *before), (goal, *after), (1, 0, 0)])
        with path.open('w', newline='') as stream:
            writer = csv.writer(stream)
            writer.writerows([['TraceType', 'Continuous'], ['SampleTimingType', 'interval'],
                              ['Index', 'RawTime', 'Phase:INT', 'Present:BOOL', 'Feed.Done:BOOL']])
            for i, row in enumerate(samples):
                writer.writerow([i, 1700000000000000000 + i * 10000000, *row])
        run = self.root / 'result'
        with patch('sys.argv', ['plc_cli.py', 'trace', '--source', str(source), '--trace', str(path),
                                '--out', str(run)]), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            main()
        return run / '过程'

    def read(self, run, name):
        with (run / name).open(encoding='utf-8-sig', newline='') as stream:
            return list(csv.DictReader(stream))

    def test_st_enable_feedback_and_bypass_belong_to_different_writes(self):
        profiles = {p['to']: p for p in self.profiles().values()}
        move, skip = profiles[12], profiles[9]
        self.assertEqual(move['commands'][0]['relation'], 'enabled')
        self.assertEqual(skip['commands'][0]['relation'], 'bypassed')
        self.assertEqual((move['completion'], skip['completion']), ('Feed.Done', ''))
        self.assertIn('旁路夹具移动', branch_reading(skip, '夹具移动')['text'])
        self.assertIn('Feed.Done', branch_reading(move, '夹具移动')['text'])
        self.assertIn('Feed', branch_reading(skip, '流程判断')['text'])
        self.assertNotIn('旁路流程判断', branch_reading(skip, '流程判断')['text'])
        self.assertNotIn('轴定位，', branch_reading(skip, '轴定位', inferred=True)['text'])
        self.assertNotEqual(move['source']['offset'], skip['source']['offset'])

    def test_plcopen_ld_and_smc2_use_the_same_inverted_contact_semantics(self):
        def parameter(key, value):
            return {'__type':'PRM', 'Arg':key, 'Var':value}

        def rung(target, inverted):
            return {'CMT':'8-夹具放行', 'CLs':[
                {'__type':'F', 'Name':'EQ', 'X':0, 'In':[parameter('IN1','Cycle'), parameter('IN2','8')]},
                {'__type':'LD', 'X':1, 'Var':'Busy', 'Not':inverted},
                {'__type':'F', 'Name':'MOVE', 'X':2, 'In':[parameter('IN',str(target))], 'Out':[parameter('OUT','Cycle')]}]}

        grid = json.dumps([rung(21, False), rung(43, True)], ensure_ascii=False)
        smc = '<smc2><entry type="json" name="Unit"><![CDATA[' + grid + ']]></entry></smc2>'
        ld = (network(90,'8-夹具放行') + operand(1,'Cycle') + operand(2,'8') + compare(3,1,2)
              + contact(4,[3],'Busy') + operand(5,'21') + move(6,4,5,'Cycle')
              + contact(7,[3],'Busy').replace('<contact ', '<contact negated="true" ')
              + operand(8,'43') + move(9,7,8,'Cycle'))
        plcopen = '<project>' + program('Unit', ladder(ld)) + '</project>'
        for raw, symbol in [(smc, 'Unit::Busy'), (plcopen, 'Busy')]:
            with self.subTest(symbol=symbol):
                source = self.root / 'export.xml'
                source.write_text(raw, encoding='utf-8')
                index = WaitIndex(source)
                state, = index.targets(None)
                facts = compare_exits(index, state, index.analyze(*state))
                texts = {f['to']:branch_reading(f, '8-夹具放行')['text'] for f in facts.values()}
                self.assertEqual(texts, {21:'夹具放行（附加放行条件为' + symbol + '）',
                                         43:'夹具放行（附加放行条件为' + symbol + '未置位）'})

    def test_intervening_writes_prevent_attributing_a_device_to_a_later_gate(self):
        profiles = self.profiles(CODE.replace('IF Present THEN', 'Present:=NOT Present; IF Present THEN'))
        self.assertTrue(profiles)
        self.assertTrue(all(c['relation'] == 'unknown' for p in profiles.values() for c in p['commands']))
        self.assertTrue(all('按出口条件放行' in branch_reading(p, '夹具移动')['text'] for p in profiles.values()))

    def test_long_release_names_a_necessary_discriminator_with_its_full_guard_intact(self):
        guard = 'Present AND Permit AND Escape AND Spare AND Feed.Done AND (Feed.Position=4)'
        code = CODE.replace('IF Present THEN', 'IF ' + guard + ' THEN').replace('ELSIF Feed.Done THEN', 'ELSIF NOT Present THEN')
        profiles = {p['to']: p for p in self.profiles(code).values()}
        p = profiles[9]
        self.assertTrue(p['partial_display'])
        self.assertEqual(p['display'], 'Present')
        self.assertIn('Feed.Done', p['guard'])
        prior = {'mode':'exit', 'options':[{'label':'夹具流出', 'write':'fixture'}]}
        note = branch_reading(p, '8-流程判断', prior, repeated_note=True)
        self.assertEqual(note['text'], '选择“夹具流出”分支（必要条件含Present）')
        self.assertEqual(note['options'], prior['options'])
        self.assertIsNone(branch_reading(p, '8-流程判断', prior))

    def test_numeric_declaration_uses_only_the_selected_legend_and_keeps_unknown_codes(self):
        for label, gate, expected in [
                ('料仓选择 1=内仓 2=外仓', 'Recipe=2', '料仓选择=2（外仓）'),
                ('1=OK（双张），2=NG（双张）', 'Recipe=1', 'Recipe=1（OK（双张））'),
                ('1=取料 10=放料', 'Recipe=3', 'Recipe=3'),
                ('分流 1=内仓 1=外仓', 'Recipe<>1', '分流<>1'),
                ('仓位', 'Recipe=10', '仓位=10')]:
            with self.subTest(label=label):
                self.assertEqual(condition_text(source_condition(gate), {'Recipe':{'text':label}}), expected)

    def test_multiline_decision_keeps_programmer_heading_and_shared_name_for_common_paths(self):
        skip = next(p for p in self.profiles().values() if p['to'] == 9)
        text = branch_reading(skip, '8-流程判断\n1.工况甲\n2.工况乙')['text']
        self.assertIn('旁路', text)
        self.assertIn('Feed', text)
        self.assertNotIn('旁路流程判断', text)
        origin = dict(routes=[dict(kind='同段连续写步', steps=[1,2,3,7], hops=[['A'],['B'],['D']]),
                              dict(kind='同段连续写步', steps=[1,2,4,7], hops=[['A'],['C'],['E']])])
        self.assertEqual(first_writes(dict(state='端点已见，分支待辨', origin=origin)), ('A',))

    def test_trace_entry_mixed_missing_and_changing_inputs_preserve_each_measured_visit(self):
        levels = [((1, 0), (1, 0)), ((0, 1), (0, 1)), ((0, ''), (0, '')), ((0, 0), (1, 1))]
        run = self.entry(levels)
        pairs = self.read(run, 'trace_branch_observations.csv')
        row, = [r for r in pairs if r['开始标签'] == 'Phase=8']
        self.assertEqual((row['结束标签'], row['发生次数'], row['源码唯一次数'], row['采样支持次数'], row['首写点待辨次数']),
                         ('Phase=20', '4', '0', '2', '2'))
        self.assertFalse(row['分支ID'] or row['首个源码分支'] or row['采样描述分支'])
        events = [r for r in self.read(run, 'trace_branch_events.csv') if r['from值'] == '8']
        self.assertEqual(len({(r['采集ID'], r['样本索引']) for r in events}), len(levels))
        self.assertEqual([bool(r['首写点']) for r in events], [True, True, False, False])
        self.assertNotEqual(events[0]['首写点'], events[1]['首写点'])
        self.assertIn('Present=True', events[0]['判别信号'])
        self.assertIn('Feed.Done=True', events[1]['判别信号'])
        self.assertIn('分流至 9、12', row['分支核对'])
        info = delivery_evidence(run)[next(observation_display_rows([row]))['描述ID']]
        self.assertIn('按条件执行或旁路', info['dispatch_annotation']['text'])
        self.assertCountEqual(info['semantic_candidates'], [events[0]['首写点'], events[1]['首写点']])

    def test_same_endpoint_writes_and_unanimous_sample_have_cited_source_and_separate_clock(self):
        run = self.entry([((1, 0), (1, 0)), ((1, 1), (1, 1))], same_target=True)
        row, = [r for r in self.read(run, 'trace_branch_observations.csv') if r['开始标签'] == 'Phase=8']
        self.assertEqual((row['采样支持次数'], row['首写点待辨次数'], row['分支ID'], row['首个源码分支']), ('2', '0', '', ''))
        info = delivery_evidence(run)[next(observation_display_rows([row]))['描述ID']]
        self.assertEqual(info['description_source'], 'A档(注释与分支采样)')
        self.assertIn('旁路', info['dispatch_annotation']['text'])
        self.assertTrue(info['description_refs'])
        src = json.loads((run / 'trace_branch_semantics.json').read_bytes())['writes']
        direct = {k: p for k,p in src.items() if p['step'] == 8 and p['to'] == 12}
        self.assertEqual(len(direct), 2)
        selected, = info['semantic_candidates']
        self.assertEqual(direct[selected]['facts']['commands'][0]['relation'], 'bypassed')
        for r in self.read(run, 'trace_action_branches.csv'):
            if r['分支ID'] in direct:
                self.assertFalse(r['中位数时长ms'])

    def replay(self, guards=('Flag', 'NOT Flag'), blocked=(), competing=False):
        key = ('cursor', 2, 7)
        origin = {'routes': [dict(kind='直接写步', steps=[2, 7], hops=[['A', 'B']])]}
        outcome = dict(state='端点已见，分支待辨', origin=origin)
        profiles = {i: dict(guard=g, competing=competing) for i,g in zip(('A', 'B'), guards)}
        return key, BranchVisits({key: outcome}, profiles, {}, blocked)

    def test_native_recording_identity_exact_clocks_and_censored_visits(self):
        key, replay = self.replay()
        cursor = '<TraceVariable VarName="Cursor"><Values>1,2,2,7</Values><Timestamps>0,10,20,30</Timestamps></TraceVariable>'
        def rec(times):
            signal = f'<TraceVariable VarName="Flag"><Values>TRUE,TRUE</Values><Timestamps>{times}</Timestamps></TraceVariable>'
            return '<TraceRecord>' + cursor + signal + '</TraceRecord>'
        trace = self.root / 'machine.trace'
        trace.write_text('<Data>' + rec('19,29') + rec('20,30') + '</Data>')
        replay.run(trace)
        for recording, timing, expected in [(1, '完整', ''), (2, '完整', 'A'), (2, '缺口后', ''), (3, '完整', '')]:
            with self.subTest(recording=recording, timing=timing):
                got = replay.event(key, {'样本索引': 3, '采集ID': recording, '计时状态': timing})
                self.assertEqual(got['首写点'], expected)

    def test_nonexclusive_gaps_foreign_writers_and_incomplete_search_stay_unresolved(self):
        key, replay = self.replay(('Flag', 'Permit'))
        frame = Timeline([6, 7], [12, 24], [], set(), {'cursor':[2, 7], 'Flag':[1, 1], 'Permit':[1, 1]})
        row = {'采集ID':'1', '样本索引':7, '计时状态':'完整'}
        replay.replay('1', frame, ['cursor'])
        self.assertFalse(replay.event(key, row)['首写点'])
        frame.columns['Permit'] = [0, 0]
        frame.signal_cuts['Flag'] = {1}
        replay.replay('1', frame, ['cursor'])
        self.assertFalse(replay.event(key, row)['首写点'])
        for blocked, competing in [([('cursor', None)], False), ([], True)]:
            _, replay = self.replay(blocked=blocked, competing=competing)
            self.assertFalse(replay.gates)
        for flag, value in [('other_routes', 1), ('entry_writers', ['other']), ('local_search_limited', True)]:
            origin = {flag:value, 'routes':[dict(kind='同段连续写步', hops=[['A']], steps=[2, 7])]}
            self.assertFalse(first_writes(dict(state='端点已见，分支待辨', origin=origin)))
