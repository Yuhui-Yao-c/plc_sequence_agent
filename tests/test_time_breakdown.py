import csv
import json
import tempfile
import unittest
from pathlib import Path

from openpyxl import load_workbook

from plc_trace.description.action_describe import cmd_a, cmd_validate
from plc_trace.description.trace_description_report import waiting_role
from plc_trace.output.gen_workstation_xlsx import generate as workbook
from plc_trace.output.time_breakdown import _observation_owner, _row_duty, _row_owners
from plc_trace.trace.trace_to_pairs import generate, load_trace_timing


class TimeBreakdownTests(unittest.TestCase):
    def test_owner_is_the_writer_in_its_calling_routine(self):
        program = 'Line::Dock4_取件'
        caller = program + '::PickUpper'
        write = {'program': program, 'scope': caller + '::Unit@40',
                 'instance_path': [{'scope': caller}], 'source_id': 'write'}
        other = {'program': 'IO', 'scope': 'IO::Status'}
        info = {'direct': [write], 'description_refs': ['own'], 'start_commands': [other],
                'start_notes': [{'id': 'own', 'scope': write['scope']}, {'id': 'elsewhere', **other}]}
        self.assertEqual(_row_owners(info, False), ((program, 'PickUpper'), (program, 'PickUpper')))
        info['description_refs'] = ['elsewhere']
        self.assertEqual(_row_owners(info, False), ((program, 'PickUpper'), ('IO', 'Status')))
        info['direct'].append(other)
        self.assertIsNone(_row_owners(info, False)[0])
        info['relation'] = 'ambiguous_scope'
        self.assertEqual(_row_owners(info, False), (None, None))
        section = {'direct': [{'scope': 'Sorter::Dispatch'}]}
        self.assertEqual(_row_owners(section, True)[0], ('Sorter', 'Dispatch'))
        self.assertIsNone(_row_owners(section, False)[0])

    def test_unaligned_sample_uses_the_start_writers_without_assigning_a_branch(self):
        row = {'分支ID': '', '开始标签': 'Rack[1]=10', '结束标签': 'Rack[1]=40',
               '候选写点': 'a、b', '其他写入来源': '全局复位'}
        run = dict(program='Area::Pick', scope='Area::Pick::Run')
        reset = dict(program='Area::Pick', scope='Area::Pick::Init')
        sources = {'STEP:rack[1]=10': {'start_state_writes': [run, run]},
                   'STEP:rack[1]=0': {'start_state_writes': [reset]}}
        owners = {'a': ('Area::Pick', 'Run'), 'b': ('Area::Pick', 'Init')}
        self.assertEqual(_observation_owner(row, sources, owners, False), owners['a'])
        self.assertEqual(row['分支ID'], '')
        self.assertEqual(_observation_owner(dict(row, 开始标签='Rack[1]=0'), sources, owners, False), owners['b'])
        sources['STEP:rack[1]=10']['start_state_writes'].append(reset)
        self.assertIsNone(_observation_owner(row, sources, owners, False))
        self.assertEqual(_observation_owner(dict(row, 分支ID='b'), sources, owners, False), owners['b'])
        self.assertIsNone(_observation_owner(row, {}, owners, False))

    def test_component_blocks_share_channels_and_split_at_a_change_of_routine(self):
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            rows, evidence = [], {}
            program = 'Line::Zone_EM07_2_分拣'
            for channel, start, routine in [('Line.Phase[1]', 0, 'Pick'), ('Line.Phase[1]', 10, 'Drop'),
                                            ('Line.Phase[1]', 20, ''), ('Line.Phase[2]', 0, 'Pick')]:
                a, b = f'{channel}={start}', f'{channel}={start + 10}'
                rows.append({'构成要素': '分拣', '开始标签': a, '结束标签': b, '控制器': channel,
                             '源码关系': 'direct' if routine else 'unresolved', '中位数时长ms': '12',
                             '估算时长次数': '1' if start == 20 else '0'})
                if routine:
                    evidence[a + '|||' + b] = {'direct': [{'program': program, 'scope': program + '::' + routine}]}
            path = run / 'trace_collection_pairs.csv'
            with path.open('w', encoding='utf-8-sig', newline='') as stream:
                writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)
            (run / 'trace_source_evidence.json').write_text(json.dumps({'pairs': evidence}), encoding='utf-8')
            result = workbook(str(path), run=str(run), group_by='构成要素')
            with open(result['out'], 'rb') as stream:
                book = load_workbook(stream)
            self.addCleanup(book.close)
            sheet = book.active
            blocks = [r for r in sheet.iter_rows(min_row=3) if r[8].value]
            self.assertEqual([r[8].value for r in blocks], [p['开始标签'] for p in rows])
            self.assertEqual([r[0].value for r in blocks[:2]], ['Zone_EM07_2_分拣_Pick\nLine.Phase[1]', 'Zone_EM07_2_分拣_Drop'])
            self.assertIn('Line.Phase[1]', blocks[2][0].value)
            self.assertNotIn('Pick', blocks[2][0].value)
            self.assertEqual(blocks[3][0].value, 'Zone_EM07_2_分拣_Pick\nLine.Phase[2]')
            self.assertIn(program + '::Drop', blocks[1][0].comment.text)
            self.assertIn('1 次停留时长为估算值', blocks[2][14].value)
            self.assertIn('源码迁移未对齐', blocks[2][15].value)
            self.assertEqual(blocks[3][0].row - blocks[2][0].row, 3)
            self.assertEqual([r[6].value for r in sheet if r[4].value == '总时长'], [48])

    def test_template_and_row_evidence_from_xml_and_real_trace_format(self):
        comments = ('待料', '堵料', '等待夹具到位', '检查是否堵料', '气缸前往等待位', '堵料报警复位', '备料',
                    '清除待料状态', '待料或堵料', '等待上游供料', '等待下游接料', '')
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            source, record = root / 'source.xml', root / 'actual.trace'
            source.write_text('<project><types><pous><pou name="Cell" pouType="program"><body><ST>' +
                              '\n'.join(f'IF S[{i}]=10 THEN ' + (f'//{c}\n' if c else '') +
                                        f'S[{i}]:=20; END_IF;' for i, c in enumerate(comments)) +
                              '</ST></body></pou></pous></types></project>', encoding='utf-8')
            record.write_text('<Trace><TraceConfiguration><Single Type="bool" Name="MicroSeconds">True</Single>'
                              '</TraceConfiguration><TraceData><TraceRecord>' +
                              ''.join(f'<TraceVariable VarName="S[{i}]"><Values>0,10,20</Values>'
                                      '<Timestamps>0,1000,208974</Timestamps></TraceVariable>' for i in range(len(comments)))
                              + '</TraceRecord></TraceData></Trace>', encoding='utf-16')
            run = root / 'results'
            pairs = generate(record, run, source=source)['outputs']['pairs_csv']
            cmd_a(run)
            cmd_validate(run)
            stats = workbook(pairs, run=str(run), sheet='trace步序采集表')
            self.assertEqual(load_trace_timing(run)[0]['S[0]=10', 'S[0]=20'], 207.974)
            with open(run / 'trace_segments.csv', encoding='utf-8-sig') as stream:
                self.assertEqual(next(r['时长ms'] for r in csv.DictReader(stream) if r['值'] == '10'), '207.974')
            with open(stats['out'], 'rb') as stream:
                book = load_workbook(stream)
            ws = book.active
            self.assertEqual(ws.title, '时序拆解')
            self.assertEqual([c.value for c in ws[2]], [
                '构成要素', '动作时间', '完成时间', '动作', '动作描述', '描述来源', '时长（ms）', '目标时长',
                '开始标签', '结束标签', '动作号', '同步号', '工序号', '等待位标识（1：等待步）', '备注', '证据链'])
            self.assertEqual((ws['A1'].value, ws['I1'].value, ws.freeze_panes), ('动作分解', 'tag', 'A3'))
            for merge in ('I1:J1', 'B1:C1'):
                self.assertIn(merge, ws.merged_cells)
            self.assertTrue(all(ws.column_dimensions[letter].hidden for letter in 'BC'))
            rows = {r[8].value: r for r in ws.iter_rows(min_row=3) if r[8].value and r[8].value.endswith('=10')}
            self.assertEqual(len(rows), len(comments))
            for i, expected in enumerate(comments):
                row = rows[f'S[{i}]=10']
                self.assertEqual(row[3].value, '待核')
                self.assertEqual(row[4].value, expected or None)
                self.assertEqual(row[5].value, '注释' if expected else None)
                self.assertEqual(row[6].value, 207.974)
                self.assertTrue(all(row[col].value is None for col in (1, 2, 7, 10, 11, 12)))
                chain = row[15].value
                for part in ('样本索引 2', '207.974 ms', f'S[{i}]=10 → S[{i}]=20'):
                    self.assertIn(part, chain)
                self.assertIn('XML行' if expected else '动作描述待核', chain)
                # The fixture only shows the cursor and a comment, without an executable wait proof.
                self.assertIsNone(row[13].value)
                kind_cell = row[3]
                self.assertNotIn('暂定', kind_cell.number_format)
                self.assertEqual((kind_cell.fill.patternType, kind_cell.fill.fgColor.rgb), ('solid', 'FFFFF2CC'))
                for cell in row[4:]:
                    self.assertIsNone(cell.fill.patternType)
            book.close()

            # Standalone re-render of an A-only preparation uses this run's original references.
            (run / 'action_desc_final.csv').unlink()
            restored = workbook(pairs, run=str(run), sheet='trace步序采集表')
            with open(restored['out'], 'rb') as stream:
                book = load_workbook(stream)
            cells = next(r for r in book.active.iter_rows(min_row=3) if r[8].value == 'S[0]=10')
            self.assertEqual((cells[4].value, cells[5].value, cells[13].value), ('待料', '注释', None))
            self.assertIn('XML行', cells[15].value)
            book.close()

    def test_legacy_and_observation_duties_use_only_the_selected_scope(self):
        row = {'开始标签': 'Line.Phase=8', '结束标签': 'Line.Phase=70'}
        source = {'line.phase=8': {'classification': 'mixed', 'exit_kinds': {
            'normal': {'classification': 'review', 'reasons': ['competing_write']},
            'bypass': {'classification': 'transition'}}},
            'other.phase=8': {'classification': 'wait'}}
        wait = {'动作描述': '等待夹具', '描述来源': 'A档注释', '等待判定': '等待', '等待依据': '起始步原注 N1'}
        get = lambda pair, desc, info: _row_duty({**row, **pair}, source)
        self.assertEqual(get({'分支ID': 'normal'}, wait, {}).kind, None)
        self.assertIn('竞争写入', get({'分支ID': 'normal'}, wait, {}).review)
        self.assertEqual(get({'分支ID': 'bypass'}, wait, {}).level, '工时口径')
        self.assertIn('直接写入', get({'首个源码分支': 'bypass'}, wait, {}).basis)
        self.assertEqual(get({}, {}, {}).level, '待核')
        self.assertEqual(get({'开始标签': 'Other.Phase=8'}, {}, {}).kind, '等待')
        self.assertEqual(get({}, wait, {'relation': 'ambiguous_scope'}).level, '待核')
        self.assertTrue(get({'分支ID': 'normal'}, {'动作描述': '等待夹具', '描述来源': 'B档'}, {}).flow_default)
        supported = dict(wait, 描述来源='B档(上下文推断)', 等待依据='已校验的本步等待条件 TX1')
        inferred = get({'分支ID': 'normal'}, supported, {})
        self.assertEqual((inferred.kind, inferred.level), (None, '待核'))
        source['line.phase=8']['exit_kinds']['optional'] = {'duty': {
            'kind': '动作', 'basis': '本出口有条件执行夹紧', 'level': '暂定', 'review': '旁路待核'}}
        scoped = get({'分支ID': 'optional'}, wait, {'description': '8-等待夹具', 'description_refs': ['N1']})
        self.assertEqual((scoped.kind, scoped.review), ('动作', '旁路待核'))

    def test_material_notes_and_generated_direction_do_not_classify(self):
        ref = 'TX1'
        fact = {'id': ref, 'local': True, 'category': 'step_condition', 'subjects': [
            {'symbol': 'Cell.A1', 'label': '下游允许接料'}],
            'data': {'guard_complete': True, 'guard': '(S[9]=7) AND Cell.A1'}}
        info = {'relation': 'direct', 'direct': [{}], 'description_context': {'evidence': [fact]}}
        candidate = {'clause_evidence': [('等待接料许可', [ref])]}
        clause = {'source_ref': ref, 'condition_use': 'wait', 'subject_symbol': 'Cell.A1',
                  'material_flow': {'side': 'downstream', 'peer_quote': '下游', 'handoff_quote': '允许接料'}}
        def classify():
            return waiting_role(info, 'S[9]=7', candidate, {'actions': [clause]})
        self.assertEqual(classify(), ('',''))
        fact['subjects'][0]['label'] = '来件单元七：玻璃载具交付就绪'
        clause['material_flow'] = {'side': 'upstream', 'peer_quote': '来件单元七', 'handoff_quote': '玻璃载具交付就绪'}
        self.assertEqual(classify(), ('',''))
        for guard in ('S[9]=7 AND NOT Cell.A1', 'S[8]=7 AND Cell.A1', 'S[9]=7 OR Cell.A1'):
            fact['data']['guard'] = guard
            self.assertEqual(classify()[0], '')
        clause['condition_use'] = 'check'
        self.assertEqual(classify()[0], '')
        info.update(description='待料', description_refs=['TC1'], relation='ambiguous_scope')
        self.assertEqual(classify()[0], '')
