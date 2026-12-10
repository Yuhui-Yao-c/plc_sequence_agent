import csv
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from tests import reported_workbook
from openpyxl import load_workbook

from plc_trace.capture.step_discovery import discover_source_writes
from plc_trace.capture.write_index import write_index
from plc_trace.capture.sysmac_discovery import _numbered_network_notes
from plc_trace.cli import main
from plc_trace.trace.action_branches import BranchIndex, Write
from tests.test_plcopen_trace_control import compare, contact, ladder, move, network, operand, program


SCENARIO = """CASE Phase OF
100: IF Need THEN Phase:=110; ELSIF Skip THEN Phase:=120; ELSE Phase:=200; END_IF;
110: Phase:=120;
200: IF Choice THEN Phase:=205; ELSE Phase:=210; END_IF;
205,210: Phase:=120;
120: Phase:=0;
0: IF Other THEN Phase:=300; END_IF;
300: Phase:=310;
END_CASE;"""


def audit_rows(book, title):
    rows = iter(book[title].values)
    headers = next(rows)
    return [dict(zip(headers, row)) for row in rows]


class ActionBranchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'line.xml'

    def source_body(self, body, globals_=''):
        self.source.write_text('<project>' + globals_ + program('Line', body) + '</project>')

    def st(self, code, globals_=''):
        self.source_body('<body><ST><![CDATA[' + code + ']]></ST></body>', globals_)

    def index(self):
        writes, unknown = [], {}
        def blocker(name, start, site):
            unknown.setdefault((name.casefold(), start), []).append(site)
        discover_source_writes(self.source, 'plcopen', lambda *x: writes.append(Write(*x)), blocker)
        return BranchIndex(writes, unknown)

    def project(self, a, b):
        index = self.index()
        anchor = ('phase', a, b)
        admitted, outcomes = index.project([anchor])
        return [(index.writes[i].start, index.writes[i].end) for i in admitted], outcomes[anchor]

    def test_unobserved_arm_continues_to_join_only(self):
        self.st(SCENARIO)
        rows, outcome = self.project(100, 110)
        self.assertEqual(outcome['state'], '分支已观测')
        self.assertEqual(set(rows), {(100,110), (100,120), (100,200), (200,205), (200,210), (205,120), (210,120)})
        self.assertNotIn((300,310), rows)
        self.assertEqual(self.project(300,310)[0], [(300,310)])

    def test_direct_and_multistep_candidates_compete(self):
        self.st(SCENARIO)
        rows, outcome = self.project(100,120)
        self.assertEqual(outcome['state'], '端点已见，分支待辨')
        self.assertNotIn('branch', outcome)
        self.assertIn((100,120), rows)

    def test_joins_and_external_entries_cut_off_a_private_arm(self):
        self.st(SCENARIO.replace('300: Phase:=310;', '300: Phase:=310; 310: Phase:=200;'))
        rows, _ = self.project(100,110)
        self.assertIn((100,200), rows)
        self.assertNotIn((200,205), rows)

    def test_distinct_case_and_writer_identity(self):
        self.st('''IF M THEN CASE Phase OF 10: IF A THEN Phase:=11; ELSE Phase:=12; END_IF; END_CASE;
                    ELSE CASE Phase OF 10: Phase:=13; END_CASE; END_IF;''')
        self.assertEqual(set(self.project(10,11)[0]), {(10,11), (10,12)})
        self.st('CASE Phase OF 10: IF A THEN Phase:=11; ELSE Phase:=11; END_IF; END_CASE;')
        rows, outcome = self.project(10,11)
        self.assertEqual(rows, [(10,11)] * 2)
        self.assertEqual(len(set(outcome['candidates'])), 2)
        self.assertNotIn('branch', outcome)

    def test_sequential_overwrite_and_dynamic_targets_are_unresolved(self):
        self.st('CASE Phase OF 10: IF A THEN Phase:=11; END_IF; IF B THEN Phase:=12; END_IF; END_CASE;')
        self.assertNotIn('branch', self.project(10,11)[1])
        self.st('CASE Phase OF 10: IF A THEN Phase:=11; ELSE Phase:=RecipeNext; END_IF; END_CASE;')
        self.assertEqual(self.project(10,11)[1]['state'], '动态写步目标待核')

    def test_private_retry_survives_and_ambiguous_duration_is_withheld(self):
        self.st('CASE Phase OF 10: IF A THEN Phase:=20; ELSE Phase:=15; END_IF; 15: Phase:=10; END_CASE;')
        rows, outcome = self.project(10,20)
        self.assertIn((15,10), rows)
        self.assertEqual(outcome['state'], '端点间可能重试')
        self.assertNotIn('branch', outcome)

    def test_typed_staging_and_self_relative_write(self):
        declarations = '<globalVars>' + ''.join(
            f'<variable name="{name}"><type><INT/></type></variable>' for name in ('Phase','Next')) + '</globalVars>'
        self.st('Next:=Phase; CASE Phase OF 100: IF A THEN Next:=Phase+10; ELSE Next:=120; END_IF; END_CASE; Phase:=Next;', declarations)
        index = self.index()
        self.assertEqual({(e.start,e.end) for e in index.writes.values()}, {(100,110),(100,120)})
        self.assertTrue(all(e.site['commit']['temporary'] == 'Next' for e in index.writes.values()))
        self.assertEqual(self.project(100,110)[1]['state'], '分支已观测')

    def test_ld_fork_requires_same_physical_selector(self):
        rungs = (operand(1,'Phase') + operand(2,'100') + compare(3,1,2)
                 + contact(4,[3],'Ready') + contact(5,[3],'Ready').replace('<contact ', '<contact negated="true" ')
                 + operand(6,'110') + operand(7,'120') + move(8,4,6,'Phase') + move(9,5,7,'Phase')
                 + compare(13,1,2) + operand(14,'999') + move(15,13,14,'Phase'))
        self.source_body(ladder(rungs))
        self.assertEqual(set(self.project(100,110)[0]), {(100,110),(100,120)})

    def test_unrecorded_fb_requires_concrete_caller_and_child_selector(self):
        callee = ('<pou name="Unit" pouType="functionBlock"><interface><inOutVars>'
                  '<variable name="Cursor"><type><INT/></type></variable></inOutVars></interface>'
                  '<body><ST>CASE Cursor OF 20: Cursor:=25; 300: Cursor:=310; END_CASE;</ST></body></pou>')
        rungs = (operand(1,'Phase') + operand(2,'100') + compare(3,1,2) + operand(4,'110') + move(5,3,4,'Phase')
                 + operand(6,'Child') + operand(7,'20') + compare(8,6,7).replace('refLocalId="0"', 'refLocalId="3"'))
        from tests.test_plcopen_trace_control import port
        writable = port('Cursor',6).replace('</variable>', '<addData><data><IsInout>true</IsInout></data></addData></variable>')
        rungs += '<block localId="9" typeName="Unit" instanceName="Slot"><inputVariables>' + port('EN',8) + writable + '</inputVariables><inOutVariables/></block>'
        self.source_body(ladder(rungs), callee)
        index = self.index()
        admitted, _ = index.project([('phase',100,110)])
        self.assertEqual({(index.writes[i].channel,index.writes[i].end) for i in admitted}, {('phase',110),('child',25)})

    def test_sysmac_network_note_requires_matching_step_and_unambiguous_channel(self):
        def write(ident, network, variable, step, text):
            return dict(id=ident, scope='Station', body=f'{network};line:42;node:2', variable=variable,
                        **{'from': step, 'network_comment': text})

        rows = [write('a', 1, 'Phase', 20, '10-松开\n20-夹紧'), write('b', 1, 'Phase', 30, '10-松开\n20-夹紧'),
                write('c', 2, 'Phase', 20, '20-顶升'), write('d', 2, 'Other', 20, '20-顶升'),
                write('e', 3, 'Phase', 20, '整个模组'), write('f', 4, 'Phase', 20, '20-伸出\n20-缩回')]
        self.assertEqual(_numbered_network_notes(rows), {'a': '20-夹紧'})

    def test_sysmac_runtime_array_write_preserves_other_station_transitions(self):
        def variable(name, kind):
            return f'<Variable name="{name}"><Type><TypeName>{kind}</TypeName></Type></Variable>'

        declarations = ''.join(variable(name, kind) for name, kind in
                               [('Phase', 'INT'), ('Buffer', 'ARRAY[0..9] OF INT'), ('Index', 'INT')])
        bodies = ('<BodyContent name="Station"><ST>CASE Phase OF 10: Phase:=20; END_CASE;</ST></BodyContent>'
                  '<BodyContent name="Log"><ST>Buffer[Index]:=Phase;</ST></BodyContent>'
                  '<BodyContent name="Lookup"><ST>Buffer[Buffer[0]]:=Phase;</ST></BodyContent>')
        self.source.write_text('<Project xmlns="www.iec.ch/public/TC65SC65BWG7TF10"><GlobalVars>'
                               + declarations + '</GlobalVars><Program name="Line">' + bodies + '</Program></Project>')
        writes = []
        discover_source_writes(self.source, 'omron_iec61131_10', lambda *args: writes.append(Write(*args)))
        self.assertEqual([(edge.channel, edge.start, edge.end) for edge in writes], [('phase', 10, 20)])

    def test_sysmac_repeated_call_on_one_line_keeps_mode_and_instance(self):
        def var(n, t):
            return f'<Variable name="{n}"><Type><TypeName>{t}</TypeName></Type></Variable>'
        def st(code):
            return '<BodyContent name="Cycle"><ST>' + code + '</ST></BodyContent>'
        self.source.write_text('<Project xmlns="www.iec.ch/public/TC65SC65BWG7TF10"><GlobalVars>'
            + var('Phase','INT') + '</GlobalVars><FunctionBlock name="Worker"><InOutVars>' + var('v','INT')
            + '</InOutVars>' + st('CASE v OF 10: v:=20; END_CASE;') + '</FunctionBlock><Program name="Site"><LocalVars>'
            + var('obj','Worker') + '</LocalVars>' + st('IF Mode THEN (* operator note *) obj(v:=Phase); ELSE obj(v:=Phase); END_IF;')
            + '</Program></Project>')
        writes = []
        discover_source_writes(self.source, 'omron_iec61131_10', lambda *x: writes.append(Write(*x)))
        self.assertEqual(len({e.id for e in writes}), 2)
        self.assertEqual({e.site['operating_guard'] for e in writes}, {'Mode', 'NOT (Mode)'})
        self.assertFalse(BranchIndex(writes).project([('phase',10,20)])[0])

    def test_station_uses_source_routine_even_when_trace_skips_a_step(self):
        def action(name, logic):
            return f'<action name="{name}"><body><ST>{logic}</ST></body></action>'

        init = action('Init', 'CASE Phase OF 0: Phase:=100; END_CASE;')
        run = action('Run自动', 'CASE Phase OF 100: Phase:=110; 110: Phase:=120; 120: Phase:=100; END_CASE;')
        body = f'<actions>{init}{run}</actions><body><ST>Init(); Run自动();</ST></body>'
        self.source.write_text('<project>' + program('Area03_搬送外', body) + '</project>', encoding='utf-8')
        trace = self.root / '20260101080000_00001.csv'
        base = 1700000000000000000
        trace.write_text(f'TraceType,Continuous\nSampleTimingType,interval\nStartRawTime,{base}\n'
                         'Index,RawTime,Phase:INT\n' + ''.join(
                             f'{i},{base+10**7*i},{v}\n' for i, v in enumerate((0, 100, 120, 100, 110))))
        out = self.root / 'run'
        argv = ['plc_cli.py', 'trace', '--source', str(self.source), '--trace', str(trace), '--out', str(out)]
        with patch('sys.argv', argv), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            main()
        book = load_workbook(reported_workbook(out))
        self.addCleanup(book.close)
        blocks = [r[0] for r in list(book['时序拆解'].values)[2:] if r[0] and r[8]]
        self.assertEqual(blocks, ['Area03_搬送外_Init', 'Area03_搬送外_Run自动'])
        for title in ('实测跳变', '分支待核'):
            jump, = [r for r in audit_rows(book, title)
                     if r['开始标签'] == 'Phase=100' and r['结束标签'] == 'Phase=120']
            self.assertEqual(jump['构成要素'], blocks[1])
            self.assertNotEqual(jump['分支判定'], '分支已观测')

    def test_normal_entry_retains_measurements_and_blank_branch_cells(self):
        self.st(SCENARIO)
        trace = self.root / '20260101080000_00001.csv'
        base = 1700000000000000000
        trace.write_text('TraceType,Continuous\nSampleTimingType,interval\nStartRawTime,' + str(base)
                         + '\nIndex,RawTime,Phase:INT\n' + ''.join(
                             f'{i},{base+10**7*i},{value}\n' for i, value in enumerate((99,100,100,110,120))))
        out = self.root/'run'
        argv = ['plc_cli.py','trace','--source',str(self.source),'--trace',str(trace),'--out',str(out)]
        with patch('sys.argv', argv), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            main()
        book = load_workbook(reported_workbook(out))
        sheet = book['时序拆解']
        rows = {(r[8],r[9]):r for r in sheet.values if r[8] and r[9]}
        self.assertEqual(sheet.max_column, 16)
        self.assertEqual(sheet.cell(2, 16).value, '证据链')
        raw = audit_rows(book, '实测跳变')
        item, = [r for r in raw if r['开始标签'] == 'Phase=99']
        self.assertEqual((item['结束标签'], item['发生次数'], item['有效计时次数']), ('Phase=100', 1, 0))
        self.assertIsNone(rows['Phase=99','Phase=100'][6])
        self.assertEqual(rows['Phase=100','Phase=110'][6],20)
        self.assertIsNone(rows['Phase=100','Phase=120'][6])
        self.assertTrue(any(r['开始标签'] == 'Phase=200' and r['结束标签'] == 'Phase=205' and r['本次状态'] == '本次未观测'
                            for r in audit_rows(book, '源码分支')))
        self.assertNotIn(('Phase=300','Phase=310'),rows)
        self.assertEqual(book['实测跳变'].max_row,4)
        self.assertEqual(book['分支待核'].max_row,2)
        with (out/'过程/trace_branch_events.csv').open(encoding='utf-8-sig') as stream:
            events = list(csv.DictReader(stream))
        self.assertEqual(len(events),3)
        self.assertEqual(sum(bool(r['分支ID']) for r in events),2)
        book.close()
        cached = out/'过程/source_branch_index.json'
        copy = self.root/'second'
        copy.mkdir()
        with patch('plc_trace.capture.write_index.discover_source_writes', side_effect=AssertionError), \
                patch('plc_trace.capture.write_index.WaitIndex', side_effect=AssertionError):
            self.assertTrue(write_index(self.source,copy,cached)['writes'])
        data = json.loads(cached.read_text())
        data['records']['writes'].clear()
        cached.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError,'校验'):
            write_index(self.source,copy,cached)

    def test_workbook_uses_start_step_handshake_even_on_skipped_observation_and_resume(self):
        from tests.test_wait_steps import CONSUMER, PRODUCER, project

        self.source.write_text(project(CONSUMER, PRODUCER))
        trace = self.root / '20260101080000_00001.csv'
        sequence = (1, 8, 8, 9, 1, 8, 1, 8, 9)
        trace.write_text('TraceType,Continuous\nSampleTimingType,interval\nIndex,RawTime,phase:INT\n' +
                         ''.join(f'{i},{1700000000000000000 + i * 10000000},{step}\n'
                                 for i, step in enumerate(sequence)))
        out = self.root / 'run'
        args = ['plc_cli.py', 'trace', '--source', str(self.source), '--trace', str(trace), '--out', str(out)]
        with patch('sys.argv', args), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            main()
        with patch('plc_trace.capture.write_index.WaitIndex', side_effect=AssertionError), \
                patch('sys.argv', args + ['--resume']), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            main()
        run = json.loads((out/'过程/workflow_status.json').read_bytes())
        self.assertTrue(run['preparation_reused'])
        book = load_workbook(reported_workbook(out))
        self.addCleanup(book.close)
        rows = list(book['时序拆解'].values)
        self.assertEqual(rows[1][3:5], ('动作', '动作描述'))
        data = [dict(zip(rows[1], row)) for row in rows[2:] if row[8]]
        eights = [r for r in data if r['开始标签'] == 'phase=8']
        self.assertEqual([r['结束标签'] for r in eights], ['NOT (phase=8)'])
        self.assertEqual(eights[0]['时长（ms）'], 10)
        visits = [json.loads(s) for s in (out/'过程/trace_process_visits.jsonl').read_text().splitlines()]
        self.assertEqual([v['leave']['to'] for v in visits], [9, 1, 9])
        self.assertEqual(rows[1][-1], '证据链')
        self.assertTrue(any(r['开始标签'] == 'phase=8' and r['结束标签'] == 'phase=1' for r in audit_rows(book, '实测跳变')))
        for r in eights:
            self.assertEqual((r['动作'], r['等待位标识（1：等待步）']), ('等待', 1))
            self.assertIn('Permit', r['证据链'])
        entries = [r for r in data if r['开始标签'] == 'phase=1' and r['结束标签'] == 'phase=8']
        self.assertTrue(entries)
        self.assertTrue(all(r['动作'] == '待核' and r['等待位标识（1：等待步）'] is None for r in entries))
        self.assertTrue(all(row[3] is None for row in rows[2:] if not row[8]))
        stats = run['workstation_xlsx']
        pending = [r for r in data if r['动作'] == '待核']
        self.assertEqual(set(stats['action_kind_rows']), {r['动作'] for r in data} - {'待核'})
        review = audit_rows(book, '职责待核')
        for r in review:
            record = rows[r['主表行'] - 1]
            self.assertEqual((r['开始标签'], r['结束标签'], r['时长（ms）']), (record[8], record[9], record[6]))
        self.assertEqual(len(pending), stats['action_kind_unassigned_rows'])
        self.assertEqual(sum(stats['action_kind_rows'].values()) + len(pending), len(data))
        self.assertEqual(stats['action_kind_review_rows'], len(pending) + sum('暂定归属' in (r['备注'] or '') for r in data))

        snapshot = out/'过程/trace_step_kinds.json'
        snapshot.write_text('{}')
        with patch('sys.argv', args + ['--resume']), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            with self.assertRaisesRegex(SystemExit, '无法续跑'):
                main()

    def test_sampled_rows_describe_only_the_start_across_endpoints_and_resume(self):
        def rung(base, start, end, comment, guard=''):
            enable = base + 4 if guard else base + 3
            return (network(base + 90, comment) + operand(base + 1, 'Phase')
                    + operand(base + 2, str(start)) + compare(base + 3, base + 1, base + 2)
                    + (contact(enable, [base + 3], guard) if guard else '')
                    + operand(base + 5, str(end)) + move(base + 6, enable, base + 5, 'Phase'))

        self.source_body(ladder(rung(10, 10, 20, '10-夹具夹紧') + rung(20, 20, 30, '20-移至放料位')
                                + rung(30, 30, 40, '30-升降台下降') + rung(40, 50, 60, '', 'Release')
                                + rung(50, 60, 70, '60-夹具松开') + rung(60, 70, 80, '70-顶升气缸伸出')
                                + rung(70, 90, 91, '90-内侧夹具夹紧', 'Left')
                                + rung(80, 90, 92, '90-外侧夹具松开', 'Right')))
        trace = self.root / '20260101080000_00001.csv'
        values = (0, 10, 10, 30, 10, 40, 50, 70, 50, 80, 90, 99)
        trace.write_text('TraceType,Continuous\nSampleTimingType,interval\nIndex,RawTime,Phase:INT\n'
                         + ''.join(f'{i},{1700000000000000000 + i * 10**7},{step}\n'
                                   for i, step in enumerate(values)))
        out = self.root / 'run'
        args = ['plc_cli.py', 'trace', '--source', str(self.source), '--trace', str(trace), '--out', str(out)]
        def run(extra=()):
            with patch('sys.argv', args + list(extra)), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                main()

        run()
        packets = []
        for path in (out/'过程/batches_desc').glob('*.input.json'):
            batch = json.loads(path.read_bytes())
            answers = {}
            for req in batch['rows']:
                packets.append(req)
                answer = dict(basis=req['basis'], ok=False, reason='该步缺少可归属的工艺说明。')
                if req['id'] == 'STEP:phase=50':
                    fact, = [e for e in req['context']['evidence'] if e['category'] == 'step_condition']
                    self.assertIn('Release', {s['symbol'] for s in fact['subjects']})
                    self.assertEqual(req['end'], '')
                    self.assertFalse({'observed_pair', 'candidate_path', 'neighbor_comment'}
                                     & {e['category'] for e in req['context']['evidence']})
                    answer = dict(basis=req['basis'], ok=True, kind='交接判断', reasoning='起始步读取放行许可。',
                                  actions=[dict(subject='放行许可', action='是否置位', subject_symbol='Release',
                                                condition_use='check', source_ref=fact['id'])])
                answers[req['id']] = answer
            path.with_name(path.name.replace('.input.', '.result.')).write_text(json.dumps({
                'run_id': batch['run_id'], 'batch_id': batch['batch_id'], 'descs': answers}, ensure_ascii=False))
        self.assertEqual(sum(r['id'] == 'STEP:phase=50' for r in packets), 1)
        conflicting, = [r for r in packets if r['id'] == 'STEP:phase=90']
        self.assertIn('conflicting_comments', conflicting['context']['source_issues'])
        self.assertFalse(any(e['category'] in ('start_comment', 'step_condition', 'action_anchor')
                             for e in conflicting['context']['evidence']))
        run(['--resume'])
        with (out/'过程/action_desc_final.csv').open(encoding='utf-8-sig') as stream:
            descriptions = [r for r in csv.DictReader(stream) if r['描述ID'] == 'STEP:phase=50']
        self.assertEqual({r['结束标签'] for r in descriptions}, {'Phase=70', 'Phase=80'})
        book = load_workbook(reported_workbook(out), read_only=True)
        self.addCleanup(book.close)
        rows = list(book['时序拆解'].values)
        raw = {(r['开始标签'], r['结束标签']): r for r in audit_rows(book, '实测跳变') if not r['分支ID']}
        sampled = {(r[8], r[9]): dict(zip(rows[1], r)) for r in rows[2:] if (r[8], r[9]) in raw}
        for end in (30, 40):
            row = sampled['Phase=10', f'Phase={end}']
            self.assertEqual((row['动作描述'], row['描述来源'], raw['Phase=10', f'Phase={end}']['发生次数']), ('直接转至20步', '源码逻辑', 1))
            self.assertIn('10-夹具夹紧', row['证据链'])
        for end in (70, 80):
            row = sampled['Phase=50', f'Phase={end}']
            self.assertEqual((row['动作描述'], row['描述来源']), ('判断放行许可是否置位', 'LLM'))
            self.assertIn('Release', row['证据链'])
        # Different branch titles do not invalidate a common, executable routing fact.
        route = sampled['Phase=90', 'Phase=99']['动作描述']
        for term in ('Left', 'Right', '91', '92'):
            self.assertIn(term, route)
        for term in ('99', '夹紧', '松开'):
            self.assertNotIn(term, route)

    def test_start_step_keeps_only_common_branch_selectors_and_requires_neutral_wording(self):
        from plc_trace.description.trace_description_context import _branch_selectors, validate_context_result
        from plc_trace.description.trace_description_report import action_evidence_text

        def edge(target, guard):
            return dict(scope='Feed', source_line=target, source_id=f'W{target}', guard=guard,
                        guard_complete=True, **{'from': 10, 'to': target})
        writes = [edge(20, 'Phase=10 AND (Ready OR Bypass) AND NOT Route'),
                  edge(30, 'Phase=10 AND (Route AND Left OR Route AND Right)')]
        selector, = _branch_selectors(writes)
        self.assertEqual(selector['condition_symbols'], ['Route'])
        self.assertEqual([(e['to'], e['required_value']) for e in selector['exits']], [(20, False), (30, True)])
        self.assertFalse(list(_branch_selectors([*writes, edge(40, 'Phase=10 AND Bypass')])))
        self.assertFalse(list(_branch_selectors([writes[0], dict(writes[1], guard_complete=False)])))
        packet = dict(schema='trace-description-context-v4', basis='test', required_actions=[], evidence=[
            dict(id='step', category='source_step', local=True, data={'variable': 'phase', 'from': 10}),
            dict(id='choice', category='branch_selector', local=True, data=selector)])
        clause = dict(subject='选路信号', subject_symbol='Route', source_ref='choice', condition_use='check')
        reply = dict(basis='test', ok=True, kind='分支判断', reasoning='各出口分别判断选路位。', actions=[clause])
        candidate, issue = validate_context_result(reply, packet)
        self.assertFalse(issue)
        self.assertEqual(candidate['desc'], '根据选路信号状态选择分支')
        evidence = action_evidence_text({'description_context': packet}, candidate)
        self.assertIn('Route=0 对应出口 20', evidence)
        self.assertIn('W30', evidence)
        for changes in (dict(condition_use='wait'), dict(action='置位'), dict(subject_symbol='Ready')):
            candidate, issue = validate_context_result(dict(reply, actions=[dict(clause, **changes)]), packet)
            self.assertIsNone(candidate)
            self.assertTrue(issue)

    def test_main_sheet_keeps_sampled_path_and_same_endpoint_competition_once(self):
        self.st("""CASE Phase OF
            10: Phase:=20;
            20: IF Take THEN Phase:=100; ELSE Phase:=200; END_IF;
            100: Phase:=110;
            110: Phase:=120;
            120: IF Retry THEN Phase:=130; ELSE Phase:=140; END_IF;
            130: Phase:=140;
            300: Phase:=310;
            END_CASE;""")
        trace = self.root / '20260101080000_00001.csv'
        base = 1700000000000000000
        values = (0, 10, 10, 110, 120, 120, 120, 140)
        trace.write_text('TraceType,Continuous\nSampleTimingType,interval\nStartRawTime,' + str(base)
                         + '\nIndex,RawTime,Phase:INT\n' + ''.join(
                             f'{i},{base + i * 10**7},{step}\n' for i, step in enumerate(values)))
        out = self.root / 'run'
        with patch('sys.argv', ['plc_cli.py', 'trace', '--source', str(self.source), '--trace', str(trace),
                                '--out', str(out)]), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            main()
        book = load_workbook(reported_workbook(out), read_only=True)
        self.addCleanup(book.close)
        data = [r for r in list(book['时序拆解'].values)[2:] if r[8] and r[9]]
        def pair(a, b):
            return [r for r in data if (r[8], r[9]) == (f'Phase={a}', f'Phase={b}')]
        measured = audit_rows(book, '实测跳变')
        self.assertEqual(len(measured), 4)
        self.assertEqual({(r['开始标签'], r['结束标签'], r['中位数时长ms'], r['发生次数'], r['有效计时次数']) for r in measured}, {
            ('Phase=0', 'Phase=10', None, 1, 0), ('Phase=10', 'Phase=110', 20, 1, 1),
            ('Phase=110', 'Phase=120', 10, 1, 1), ('Phase=120', 'Phase=140', 30, 1, 1)})
        self.assertEqual(len(pair(110, 120)), 1)
        self.assertIn('10 → 20 → 100 → 110', pair(10, 110)[0][14])
        self.assertEqual(pair(10, 110)[0][3:7], ('其它', '直接转至20步', '源码逻辑', 20))
        self.assertIsNone(pair(10, 110)[0][13])
        self.assertIn('Trace 观测', pair(10, 110)[0][15])
        for a, b in ((10, 20), (20, 100), (20, 200), (100, 110)):
            self.assertEqual([r[6] for r in pair(a, b)], [None])
        self.assertEqual([r[6] for r in pair(120, 140)], [30])
        self.assertIn('同端点源码候选', pair(120, 140)[0][15])
        candidates = [r for r in audit_rows(book, '源码分支') if r['开始标签'] == 'Phase=120']
        self.assertEqual({(r['结束标签'], r['中位数时长ms']) for r in candidates},
                         {('Phase=130', None), ('Phase=140', None)})
        self.assertFalse(pair(300, 310))
