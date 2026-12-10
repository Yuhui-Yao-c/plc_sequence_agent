import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from plc_trace.analysis.visit_regions import retry_decision, visit_plans
from plc_trace.capture.step_discovery import discover_source_writes
from plc_trace.description.dispatch_annotations import dispatch_annotations
from plc_trace.trace.action_branches import BranchIndex, Write
from plc_trace.output.process_stages import read_stages, stage_rows
from plc_trace.trace.process_visits import ProcessVisits, build_process_report, read_ledger, reference_targets, source_candidates
from plc_trace.trace.wait_observations import Timeline
from tests.test_plcopen_trace_control import compare, contact, ladder, move, network, operand, program


ST = '''CASE Carrier OF
 76: IF Permit THEN Carrier:=7; END_IF;
 7: Carrier:=15;
 15: IF Ready THEN Carrier:=35; ELSE Carrier:=19; END_IF;
 19: Carrier:=24;
 24: Carrier:=15;
 35: IF LeftPart THEN Carrier:=90; ELSE Carrier:=80; END_IF;
 90: Carrier:=96;
 80: Carrier:=96;
 96: Carrier:=76;
 END_CASE;'''


class ProcessVisitTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def graph(self, body, extra=''):
        src = self.root/'cell.xml'
        src.write_text('<project>'+program('Indexing', body)+extra+'</project>')
        writes, unknown, entries = [], {}, {}
        discover_source_writes(src, 'plcopen', lambda *args: writes.append(Write(*args)),
                               lambda name, n, site: unknown.setdefault((name.casefold(), n), []).append(site),
                               lambda name, n, site: entries.setdefault((name.casefold(), n), []).append(site))
        return BranchIndex(writes, unknown, entries)

    @staticmethod
    def st(code):
        return '<body><ST><![CDATA['+code+']]></ST></body>'

    def group(self, g, *, kind='wait', blocked=(), ids=(), observations=(7,96)):
        e, = g.outgoing['carrier',76]
        cache = dict(step_kinds={'carrier=76':dict(classification=kind, exit_kinds={
                         e.id:dict(classification=kind, reasons=[], signals=['Permit'],
                                   duty=dict(kind='等待', level='源码逻辑', basis='写步需许可'))})},
                     phase_plans=dict.fromkeys(ids), unpaired_writes=list(blocked))
        return visit_plans(g, {('carrier',76,n):{} for n in observations}, cache,
                           {'carrier':'Carrier'}, dispatch_annotations(g)[1])

    def test_local_retry_with_renumbered_structured_text_and_convergent_arms(self):
        graph = self.graph(self.st(ST))
        plan = self.group(graph, observations=(7,))['carrier=76']
        region = plan['decision']
        self.assertEqual(region['internal'], [7,15,19,24])
        self.assertEqual(region['retry'], [15,19,24])
        self.assertEqual(region['step'], 35)
        self.assertEqual({e['end'] for e in region['options']},{80,90})
        paths = source_candidates(graph, plan, 96)
        self.assertEqual({graph.writes[p[0]].end for p in paths['paths'].values()}, {80,90})
        self.assertFalse(paths['search_incomplete'])
        self.assertIsNone(retry_decision(graph, graph.outgoing['carrier',76][0], {}, budget=2))

    def test_ladder_uses_wiring_and_not_the_names_of_steps(self):
        def rung(n, step, target, guard='', invert=False):
            items = [network(n, f'步{step}'), operand(n+1,'Carrier'), operand(n+2,str(step)), compare(n+3,n+1,n+2)]
            if guard:
                gate = contact(n+4, [n+3], guard)
                items.append(gate.replace('<contact ', '<contact negated="true" ') if invert else gate)
            items.extend([operand(n+5,str(target)), move(n+6,n+4 if guard else n+3,n+5,'Carrier')])
            return ''.join(items)
        edges = [(76,7,'Permit'),(7,15),(15,35,'OK'),(15,19,'OK',True),
                 (19,24),(24,15),(35,90,'Part'),(35,80,'Part',True)]
        body = ladder(''.join(rung(i*10,*args) for i,args in enumerate(edges,1)))
        graph = self.graph(body)
        region = self.group(graph)['carrier=76']['decision']
        self.assertEqual(region['retry'], [15,19,24])
        self.assertEqual([w['end'] for w in region['options']], [80,90])

    def test_escape_dynamic_conflict_and_another_scope_block_contraction(self):
        cases = [
            ST.replace('7: Carrier:=15;', '7: IF Bypass THEN Carrier:=35; ELSE Carrier:=15; END_IF;'),
            ST.replace('19: Carrier:=24;', '19: IF Fault THEN Carrier:=404; ELSE Carrier:=24; END_IF;'),
            ST.replace('19: Carrier:=24;', '19: Carrier:=DynamicValue;'),
            ST.replace('24: Carrier:=15;', '24: Carrier:=24;'),
            ST.replace('24: Carrier:=15;', '24: Carrier:=35;'),
        ]
        for case in cases:
            with self.subTest(case=case):
                self.assertIsNone(self.group(self.graph(self.st(case)))['carrier=76']['decision'])
        graph = self.graph(self.st(ST), program('Other', self.st('CASE Carrier OF 19: Carrier:=45; END_CASE;')))
        self.assertIsNone(self.group(graph)['carrier=76']['decision'])
        graph = self.graph(self.st(ST))
        extra = dict(控制器='Carrier', 写点核对='门控待核', 上游起步候选='19', 写入目标值=412)
        self.assertIsNone(self.group(graph,blocked=[extra])['carrier=76']['decision'])
        self.assertFalse(self.group(graph,kind='mixed'))
        self.assertFalse(self.group(graph,ids=[graph.outgoing['carrier',76][0].id]))

    def test_sampled_choice_and_skipped_convergence_have_different_timing(self):
        graph = self.graph(self.st(ST))
        plans = self.group(graph)
        plan = plans['carrier=76']
        plan['reference_targets'] = [90]
        outcomes, rows = {}, []
        for a,b in [(76,7),(35,90)]:
            e, = [e for e in graph.outgoing['carrier',a] if e.end==b]
            outcomes['carrier',a,b] = dict(state='分支已观测',branch=e.id)
        reader = ProcessVisits(graph, plans, outcomes, {}, rows.append)
        vals = [3,76,76,7,15,19,24,15,35,90,76,96,76,76,None,76,7,15]
        def replay(rec, values, cuts=(), flag=True):
            indices = range(len(values))
            frame = Timeline(indices, [i*10 for i in indices], [False]*len(values), set(cuts),
                             {'Carrier':values, 'LeftPart':[flag]*len(values)})
            reader.replay(rec, frame, ['Carrier'])
        replay('r1', vals)
        first, hidden, partial, tail = rows
        self.assertEqual(first['parent_time']['ms'],20)
        decision = first['decision']
        self.assertEqual(decision['start_event'], first['leave']['id'])
        self.assertEqual(decision['time']['ms'],60)
        self.assertEqual((decision['time']['lower_ms'],decision['time']['upper_ms']),(50,70))
        self.assertEqual(decision['reference']['time']['ms'],60)
        self.assertEqual(hidden['decision']['first_outside']['window'],'same_window')
        self.assertEqual(len(hidden['decision']['first_outside']['paths']),2)
        self.assertIn('selector_support',hidden['decision'])
        self.assertIsNone(hidden['decision']['time'])
        self.assertEqual(hidden['decision']['reference']['status'],'not_observed_in_visit')
        self.assertTrue(partial['right_censored'])
        self.assertIsNone(partial['leave'])
        self.assertTrue(tail['left_censored'])
        self.assertIsNone(tail['parent_time'])
        self.assertEqual(tail['decision']['reference']['status'],'censored')
        replay('r2',[4,76,76,7,35,90],{2})
        self.assertTrue(rows[-2]['right_censored'])
        self.assertTrue(rows[-1]['left_censored'])
        self.assertEqual(len({r['id'] for r in rows}),len(rows))
        plan['entry_writes'].append(dict(target=7))
        replay('r3',[3,76,7,35,90])
        self.assertEqual(rows[-1]['leave']['cause'],'writer_unresolved')
        self.assertIsNone(rows[-1]['decision']['time'])

    def test_skipped_manual_targets_and_raw_timing_precision(self):
        graph = self.graph(self.st(ST))
        plans = self.group(graph)
        plans['carrier=76']['reference_targets'] = [80,90]
        ledger_csv = self.root/'events.csv'
        ledger_csv.write_text('变量,from值,to值,采集ID,样本索引,有效停留ms,时间戳ms\n'
                              'Carrier,76,96,clock,3,21,30\nCarrier,76,2.5,clock,6,,50\n', encoding='utf-8-sig')
        ledger = read_ledger(ledger_csv, plans)
        rows = []
        reader = ProcessVisits(graph, plans, {}, {}, rows.append, ledger)
        frame = Timeline([0,1,2,3],[0,9.49,20,30.01],[False]*4,set(),{'Carrier':[5,76,76,96]})
        reader.replay('clock',frame,['Carrier'])
        row, = rows
        self.assertEqual(row['parent_time']['ms'],21)
        self.assertAlmostEqual(row['parent_time']['sample_clock_ms'],20.52)
        self.assertEqual(row['decision']['reference']['status'],'required_on_normal_local_paths')
        self.assertNotIn('time',row['decision']['reference'])
        self.assertIsNone(row['decision']['time'])
        reader.replay('different',frame,['Carrier'])
        self.assertIsNone(rows[-1]['parent_time']['ms'])
        self.assertEqual(reader.totals['carrier=76']['timing_disagreements'],1)

    def test_native_recording_reset_and_asynchronous_selector(self):
        graph = self.graph(self.st(ST))
        rows = []
        replay = ProcessVisits(graph, self.group(graph), {}, {}, rows.append)
        def var(name, values, times):
            return f'<TraceVariable VarName="{name}"><Values>{values}</Values><Timestamps>{times}</Timestamps></TraceVariable>'
        first = var('Carrier','4,76,96,76','0,10,20,30') + var('LeftPart','TRUE,TRUE','9,21')
        last = var('Carrier','76,7,15','0,10,20')
        path = self.root/'sample.trace'
        path.write_text(f'<Data><TraceRecord>{first}</TraceRecord><TraceRecord>{last}</TraceRecord></Data>')
        replay.run(path)
        a,b,c = rows
        self.assertNotIn('selector_support',a['decision'])
        self.assertIsNone(a['decision']['time'])
        self.assertTrue(b['right_censored'])
        self.assertTrue(c['left_censored'])
        self.assertNotEqual(b['recording'],c['recording'])
        self.assertNotEqual(b['id'],c['id'])

    def test_manual_tags_and_clock_follow_the_selected_endpoint(self):
        graph = self.graph(self.st(ST))
        values = [4,76,76,7,15,35,90,96,76,96,76,7,15,35,80,96,76]
        path = self.root/'capture.trace'
        path.write_text('<Data><TraceVariable VarName="Carrier"><Values>'+','.join(map(str,values))+
                        '</Values><Timestamps>'+','.join(str(i*10) for i in range(len(values)))+
                        '</Timestamps></TraceVariable></Data>')
        ledger = self.root/'events.csv'
        ledger.write_text('变量,from值,to值,采集ID,样本索引,有效停留ms,时间戳ms\n'
                          'Carrier,76,7,1,3,20,30\nCarrier,76,96,1,9,10,90\nCarrier,76,7,1,11,10,110\n')
        ids = {e.id:e for e in graph.writes.values()}
        outcomes = {(e.channel,e.start,e.end):dict(branch=tag,state='分支已观测') for tag,e in ids.items()}
        cache = dict(step_kinds={'carrier=76':dict(classification='wait', exit_kinds={
            graph.outgoing['carrier',76][0].id:dict(classification='wait', duty=dict(kind='等待', level='源码逻辑', basis='写步需许可'))})})
        cfg = self.root/'manual.json'
        cfg.write_text('{"Carrier=76":[96,15,-3,15]}')
        for manual in (False, True):
            kwargs = {'manual_ends' if manual else 'reference': cfg}
            build_process_report(self.root,graph,outcomes,cache,{'carrier':'Carrier'}, {},outcomes,
                                 path,None,events_file=ledger.name,**kwargs)
            plan = read_stages(self.root)['carrier=76']
            self.assertEqual(plan['reference_time']['count'],2)
            self.assertEqual(plan['reference_time']['same_window'],1)
            first, second = list(stage_rows(plan))
            self.assertEqual(first['开始标签'],'Carrier=76')
            self.assertEqual(first['结束标签'], 'NOT (Carrier=76)')
            self.assertEqual(second['开始标签'],first['结束标签'])
            self.assertEqual(first['时长（ms）'],10)
            if manual:
                self.assertEqual(second['结束标签'],'Carrier=96 OR Carrier=15 OR Carrier=-3')
                self.assertEqual(second['时长（ms）'],10)
            else:
                self.assertEqual(second['结束标签'],'Carrier=80 OR Carrier=90')
                self.assertEqual(second['时长（ms）'],30)
        cfg.write_text('{"Carrier=76":[96]}')
        build_process_report(self.root,graph,outcomes,cache,{'carrier':'Carrier'}, {},outcomes,
                             path,None,events_file=ledger.name,manual_ends=cfg)
        plan = read_stages(self.root)['carrier=76']
        _, single = stage_rows(plan)
        self.assertEqual(single['结束标签'],'Carrier=96')
        self.assertIsNone(single['时长（ms）'])
        self.assertEqual(plan['reference_time']['same_window'],1)

    def test_visit_wording_requires_the_same_parent_write_and_preserves_choice(self):
        from plc_trace.source.hmi_index import BINDINGS
        from plc_trace.trace.process_visits import PLAN_FILE
        graph = self.graph(self.st(ST))
        plan = self.group(graph)['carrier=76']
        plan.update(channel='Carrier', label='Carrier=76',
                    trace={'left_censored':0,'right_censored':0}, parent_time={'count':1,'median':28},
                    decision_time={'count':0,'median':None})
        plan['parent']['heading'] = '等待Permit'
        ref = plan['parent']['id']
        (self.root / PLAN_FILE).write_text(json.dumps({'plans': {'carrier=76': plan}}))
        baseline, choice = stage_rows(plan)
        wording = dict(original='等待Permit', text='等待放料许可',
                       terms=[dict(symbol='Permit', label='放料许可', source='成员', lines=[31])])
        def read(refs):
            data = {'STEP:carrier=76': dict(description_refs=refs, named_wording=wording)}
            return list(stage_rows(read_stages(self.root, data)['carrier=76']))
        first, second = read([ref])
        self.assertEqual(first['动作描述'], '等待放料许可')
        self.assertIn('Permit → 放料许可', first['证据链'])
        self.assertEqual(first['时长（ms）'], 28)
        self.assertEqual(second, choice)
        for refs in (['other'], [ref, 'other']):
            self.assertEqual(read(refs), [baseline, choice])
        wording['original'] = '等待另一许可'
        self.assertEqual(read([ref]), [baseline, choice])
        wording['original'] = '等待Permit'
        note = dict(annotation_conflict=True, text='面板名称')
        (self.root / BINDINGS).parent.mkdir(parents=True, exist_ok=True)
        (self.root / BINDINGS).write_text(json.dumps({'records': {ref: note}}))
        self.assertNotIn('named_wording', read_stages(self.root, {
            'STEP:carrier=76': dict(description_refs=[ref], named_wording=wording)
        })['carrier=76']['parent'])

    def test_archived_report_keeps_source_clock_with_full_indexed_labels(self):
        graph = self.graph(self.st(ST))
        plan = self.group(graph)['carrier=76']
        plan.update(channel='Unit[3].Phase', label='Unit[3].Phase=-5', step=-5,
                    trace={'left_censored':0,'right_censored':0}, parent_time={'count':1,'median':28},
                    decision_time={'count':0,'median':None}, reference_targets=[101,102])
        # Two source writes can select the same destination.
        plan['decision']['options'].append(plan['decision']['options'][0])
        first, second = stage_rows(plan)
        self.assertEqual(first['开始标签'],'Unit[3].Phase=-5')
        self.assertEqual(second['开始标签'],'NOT (Unit[3].Phase=-5)')
        self.assertEqual(second['结束标签'],'Unit[3].Phase=80 OR Unit[3].Phase=90')
        self.assertIsNone(second['时长（ms）'])

    def test_reference_input_preserves_explicit_set_and_rejects_invalid_types(self):
        f = self.root/'manual.json'
        for data in ({'A': [2]}, {'A=0': [True]}, {'A=0': []}, {'A=0':[5],'a=0':[7]}):
            f.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                reference_targets(f)
        f.write_text('{"Unit.Phase=-10":[77,-2,77]}')
        self.assertEqual(reference_targets(f),{'unit.phase=-10':[-2,77]})
