import csv
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from plc_trace.cli import main
from plc_trace.description.dispatch_annotations import annotated_description, dispatch_annotations
from plc_trace.description.trace_description_report import annotation_evidence_text
from plc_trace.trace.action_branches import BranchIndex, Write
from plc_trace.trace.branch_report import observation_display_rows
from tests.test_plcopen_trace_control import compare, contact, ladder, move, network, operand, program


MENU = '10-选择流程\n20 内仓取料\n30 外仓取料'


def write(target, line, *, raw=MENU, start=10, cursor='Phase', scope='Load', guard='TRUE', **extra):
    return Write(cursor, start, target, dict(scope=scope, comment=raw, source_line=line,
                                             network='7', guard=guard, guard_complete=True, **extra))


class DispatchAnnotationsTests(unittest.TestCase):
    def test_numbered_names_bind_to_concrete_writes_and_keep_original_reference(self):
        take, give = write(30, 21), write(20, 45)
        branches, starts = dispatch_annotations(BranchIndex([take, give]))
        info = {'dispatch_annotation': branches[take.id]}
        self.assertEqual(annotated_description(info), '选择“外仓取料”分支')
        for item in ('30 外仓取料', '写步 30', take.id, 'XML行21'):
            self.assertIn(item, annotation_evidence_text(info))
        self.assertEqual(annotated_description({'dispatch_annotation': starts['phase', 10]}),
                         '选择流程（内仓取料、外仓取料）')

    def test_inline_menu_and_explicit_jump_sentences(self):
        for raw in ('10-工艺选择\n20 内仓取料    30 外仓取料',
                    '10-检测上料仓\n请求一，跳转20步--内仓取料\n请求二，跳转30步--外仓取料',
                    'Step 10: select process\nStep 20: 内仓取料\nStep 30: 外仓取料'):
            with self.subTest(raw=raw):
                a, b = (write(n, n, raw=raw) for n in (20, 30))
                branches, starts = dispatch_annotations(BranchIndex([a, b]))
                self.assertEqual(branches[b.id]['options'][0]['label'], '外仓取料')
                self.assertEqual(len(starts['phase', 10]['options']), 2)

    def test_partial_menu_uses_verified_names_only(self):
        for raw in ('10-记忆判断\n20 内仓取料    45 备用仓取料\n30 外仓取料',
                    '10-判断跳步\n有载具，跳转20步接载具流程\n无载具，跳转30步取料流程\n故障，跳转45步'):
            a, b = (write(n, n, raw=raw) for n in (20, 30))
            branches, starts = dispatch_annotations(BranchIndex([a, b]))
            self.assertEqual({v['mode'] for v in branches.values()}, {'exit'})
            self.assertEqual(starts['phase', 10]['mode'], 'heading')
            self.assertNotIn('备用仓', annotated_description({'dispatch_annotation': starts['phase', 10]}))

    def test_removes_common_enables_and_keeps_parallel_alternatives_together(self):
        a = write(20, 1, raw='10-进料判断', guard='(Phase=10 AND Run AND A) OR (Phase=10 AND Run AND B)')
        b = write(30, 2, raw='10-进料判断', guard='Phase=10 AND Run AND Other')
        branches, _ = dispatch_annotations(BranchIndex([a, b]))
        self.assertEqual(branches[a.id]['predicates'], ['A OR B'])
        self.assertEqual(branches[b.id]['predicates'], ['Other=TRUE'])

    def test_excludes_legends_ambiguous_names_and_number_prefixes(self):
        for raw in ('10-上料\n20-气缸伸出\n30-气缸缩回',
                    '10-流程判断\n物料状态码说明\n20 有料\n30 无料',
                    '10-判断状态码\n20 未完成\n30 完成', MENU + '\n20 另一工艺', '10-分支选择\n200 内仓取料\n300 外仓取料',
                    '10-条件判断\n先跳转20步再跳转30步--内仓取料',
                    '0-流程选择\n20 内仓取料\n30 外仓取料'):
            with self.subTest(raw=raw):
                self.assertEqual(dispatch_annotations(BranchIndex([write(n, n, raw=raw) for n in (20, 30)])),
                                 ({}, {}))

    def test_other_writers_dynamic_targets_or_shared_cursor_notes_do_not_supply_a_start_summary(self):
        a, b = write(20, 1), write(30, 2)
        for other in (write(40, 3), write(30, 4, scope='Unload'), write(20, 5, binding=[
                dict(scope='Caller', instance='Second', source_line=27)])):
            with self.subTest(other=other.id):
                branches, starts = dispatch_annotations(BranchIndex([a, b, other]))
                self.assertEqual({i for i, note in branches.items() if note['mode'] == 'exit'}, {a.id, b.id})
                self.assertFalse(any(note['mode'] == 'start' for note in starts.values()))
        for key in (('phase', 10), ('phase', None)):
            branches, starts = dispatch_annotations(BranchIndex([a, b], {key: [{}]}))
            self.assertTrue(branches)
            self.assertFalse(starts)
        for other in (write(30, 3, cursor='OtherPhase'), write(30, 4, start=11)):
            self.assertEqual(dispatch_annotations(BranchIndex([a, b, other])), ({}, {}))

    def test_conditions_are_necessary_per_write_including_equal_target_writes(self):
        for first, second, expected in [('Ready AND (Permit OR Override)', 'NOT Ready', 'Ready=TRUE'),
                                        ('Recipe = 30', 'Recipe = 3', 'Recipe=30')]:
            with self.subTest(first=first):
                a = write(20, 1, raw='10-模式选择', guard=first)
                b = write(20, 2, raw='10-模式选择', guard=second)
                branches, starts = dispatch_annotations(BranchIndex([a, b]))
                self.assertEqual(annotated_description({'dispatch_annotation': branches[a.id]}),
                                 f'模式选择（{expected}）')
                self.assertFalse(starts)
                self.assertNotEqual(branches[a.id]['predicates'], branches[b.id]['predicates'])

    def test_ambiguous_incomplete_or_irrelevant_conditions_stay_out_of_description(self):
        for raw, first, second, conflict in [('10-开真空', 'Pump', 'NOT Pump', False),
                                            ('10-判断', 'Pump AND NOT Pump', 'Manual', False),
                                            ('10-判断', 'Auto AND Pump', 'Auto AND Pump', False),
                                            ('10-判断', 'Mode', 'Mode = 2', False),
                                            ('10-判断', '@wired_output(Valve) AND Pump', 'NOT Pump', False),
                                            ('10-判断', 'Mode = 1 AND Mode = 3', 'Mode = 2', False)]:
            with self.subTest(first=first, second=second, conflict=conflict):
                writes = [write(20, 1, raw=raw, guard=first), write(30, 2, raw=raw, guard=second,
                                                                    write_conflict=conflict)]
                self.assertEqual(dispatch_annotations(BranchIndex(writes)), ({}, {}))

    def test_overlapping_writes_can_have_individually_known_prerequisites(self):
        a, b = (write(n, n, raw='10-工艺判断', guard=f'Phase=10 AND Run AND {signal}', write_conflict=True)
                for n, signal in ((20, 'LineA'), (30, 'LineB')))
        branches, starts = dispatch_annotations(BranchIndex([a, b]))
        self.assertEqual(branches[a.id]['predicates'], ['LineA=TRUE'])
        self.assertEqual(branches[b.id]['predicates'], ['LineB=TRUE'])
        self.assertFalse(a.complete or b.complete or starts)

    def test_measurement_uses_only_its_own_established_first_write(self):
        pair = {'分支ID': '', '开始标签': 'Phase=10', '结束标签': 'Phase=100'}
        for first, annotated, expected in [('B1', 'B1', 'B1'), ('B1', 'B2', 'STEP:phase=10'),
                                           ('', 'B2', 'STEP:phase=10'), ('B1', '', 'STEP:phase=10')]:
            row, = observation_display_rows([{**pair, '首个源码分支': first, '出口注释分支': annotated}])
            self.assertEqual((row['描述ID'], row['结束标签']), (expected, 'Phase=100'))
        row, = observation_display_rows([pair])
        self.assertEqual(row['描述ID'], 'STEP:phase=10')

    def test_trace_entry_binds_real_ladder_alternatives_but_keeps_unresolved_measurement_at_its_start(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ld = (network(90, MENU) + operand(1, 'Phase') + operand(2, '10') + compare(3, 1, 2)
                  + contact(4, [3], 'Internal') + operand(5, '20') + move(6, 4, 5, 'Phase')
                  + contact(7, [3], 'Internal').replace('<contact ', '<contact negated="true" ')
                  + operand(8, '30') + move(9, 7, 8, 'Phase')
                  + network(91, '20-启动上料') + operand(11, 'Phase') + operand(12, '20')
                  + compare(13, 11, 12) + operand(14, '25') + move(15, 13, 14, 'Phase'))
            source = root / 'source.xml'
            source.write_text('<project>' + program('Load', ladder(ld)) + '</project>', encoding='utf-8')
            trace = root / '20260101080000_00001.csv'
            trace.write_text('TraceType,Continuous\nSampleTimingType,interval\nIndex,RawTime,Phase:INT\n'
                             + ''.join(f'{i},{1700000000000000000 + i * 10**7},{step}\n'
                                       for i, step in enumerate((10, 20, 10, 30, 10, 25, 10, 99))))
            output = root / 'run'
            with patch('sys.argv', ['plc_cli.py', 'trace', '--source', str(source), '--trace', str(trace),
                                    '--out', str(output)]), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                main()
            output = output / '过程'
            evidence = json.loads((output / 'trace_branch_evidence.json').read_bytes())
            def csv_rows(name):
                with (output / name).open(encoding='utf-8-sig', newline='') as f:
                    return list(csv.DictReader(f))
            direct = {r['结束标签']: r for r in csv_rows('trace_action_branches.csv') if r['开始标签'] == 'Phase=10'}
            self.assertEqual(direct['Phase=30']['动作描述'], '选择“外仓取料”分支')
            self.assertEqual(direct['Phase=20']['动作描述'], '选择“内仓取料”分支')
            measured = {r['结束标签']: r for r in observation_display_rows(csv_rows('trace_branch_observations.csv'))
                        if r['开始标签'] == 'Phase=10'}
            self.assertEqual(measured['Phase=25']['描述ID'], direct['Phase=20']['分支ID'])
            unresolved = measured['Phase=99']['描述ID']
            self.assertEqual(unresolved, 'STEP:phase=10')
            self.assertEqual(annotated_description(evidence['start_steps'][unresolved]), '选择流程（内仓取料、外仓取料）')
