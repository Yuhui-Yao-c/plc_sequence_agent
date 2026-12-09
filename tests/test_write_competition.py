"""Cursor arbitration remains distinct from motion-command overwrites and dwell time."""
from copy import deepcopy
from itertools import permutations
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from plc_trace.analysis.boundary_logic import substitute
from plc_trace.analysis.wait_steps import WaitIndex
from plc_trace.analysis.write_competition import competition, necessary_release
from plc_trace.output.time_breakdown import _row_duty
from plc_trace.source.source_expressions import source_condition
from plc_trace.trace.action_branches import BranchIndex
from plc_trace.trace.branch_visits import BranchVisits
from plc_trace.trace.wait_observations import Observations, Timeline
from tests.compare_program_analysis import signature
from tests.test_dispatch_annotations import write
from tests.test_plcopen_trace_control import compare, contact, ladder, move, network, operand
from tests.test_signal_lifecycle import filtered
from tests.test_wait_steps import project, st


def fork(rows):
    edges = [write(dest, line, guard='Phase=10 AND Run AND '+gate,
                   selector_ports=[('Phase',10,'4','OUT')], node=str(line))
             for line, dest, gate in rows]
    return SimpleNamespace(index=BranchIndex(edges),
                           guards={e.id:substitute(source_condition(e.site['guard']), e.channel, e.start)
                                   for e in edges})


def machine(same_target=False):
    cells = (network(99, '测试')+operand(1,'Phase')+operand(2,8)+compare(3,1,2)
             +contact(4,[3],'Relay[3]')+operand(5,9)+move(6,4,5,'Phase')
             +contact(7,[3],'Spare')+operand(8,9 if same_target else 1)+move(9,7,8,'Phase')
             +network(100,'复位')+operand(11,'Phase')+operand(12,9)+compare(13,11,12)
             +operand(14,8)+move(15,13,14,'Phase'))
    body = st('CASE Phase OF 1: Phase:=8; 8: IF Relay[3] THEN Phase:=9; END_IF; 9: Phase:=1; END_CASE;')
    return filtered().replace(body, ladder(cells))


class CompetitionTests(unittest.TestCase):
    def index(self, xml):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/'plant.xml'
            path.write_text(xml, encoding='utf-8')
            return WaitIndex(path)

    def test_full_graph_has_stable_ids_and_no_invented_ld_order(self):
        logical = [(30,20,'A'), (50,30,'B'), (40,30,'C')]
        first = None
        for rows in permutations(logical):
            idx = fork(rows)
            facts = {key:competition(idx, e) for key,e in idx.index.writes.items()}
            if first is not None:
                self.assertEqual(facts, first)
            first = facts
            for key, relation in facts.items():
                rivals = relation['rivals']
                self.assertEqual({r['id'] for r in rivals}, facts.keys()-{key})
                self.assertTrue(all(r['relation']=='order_unresolved' for r in rivals))
                self.assertEqual(len(relation['cases']), 4)
                self.assertEqual(relation['inspect'], ['A','B','C'])
                self.assertEqual(relation['isolated_destination'], idx.index.writes[key].end == 20)
                self.assertIn(idx.index.writes[key].site['write_conflict'], idx.index.competitors[key])

    def test_exclusive_and_nontransitive_pairs(self):
        idx = fork([(11,20,'A'), (12,30,'B'), (13,40,'NOT A')])
        edges = list(idx.index.writes.values())
        self.assertEqual([len(idx.index.competitors[e.id]) for e in edges], [1,2,1])
        m = competition(idx, edges[1])
        self.assertFalse(m['alone_possible'] or m['isolated_destination'])
        self.assertEqual([len(c['coenabled']) for c in m['cases']], [1,1])
        pair = fork([(11,20,'A'), (13,40,'NOT A')])
        self.assertFalse(pair.index.competitors)
        self.assertTrue(all(e.complete for e in pair.index.writes.values()))

    def test_unsupported_incomplete_and_budget_exhaustion_prove_no_winner(self):
        for test, state in [('Speed>2','unsupported_predicate'),
                            (' AND '.join(f'G{i}' for i in range(10)), 'case_budget'),('B','incomplete_guard')]:
            idx = fork([(11,20,'A'), (12,30,test)])
            a,b = idx.index.writes.values()
            if test == 'B':
                b.site['guard_complete'] = False
            r = competition(idx,a)
            self.assertEqual(r['status'],state)
            self.assertFalse(r['isolated_destination'])
            self.assertNotIn('cases',r)

    def test_st_relative_order_does_not_prove_live_value(self):
        idx = self.index(project('CASE Phase OF 1: Phase:=8; 8: IF Permit THEN Phase:=9; END_IF; '
                                 'IF Spare THEN Phase:=1; END_IF; 9: Phase:=1; END_CASE;'))
        relations = [e.report['write_competition'] for e in idx.analyze('phase',8).exits]
        self.assertEqual({r['rivals'][0]['relation'] for r in relations}, {'lexically_later','lexically_earlier'})
        self.assertTrue(all(not r['isolated_destination'] and r['runtime_order']=='unverified' for r in relations))

    def test_target_obligation_is_distinct_from_winning_write(self):
        idx = self.index(machine())
        facts = {}
        kinds = idx.delivery_kinds(program_exits=facts)
        key, = [k for k,r in facts.items() if r['start']==8 and r['end']==9]
        branch = facts[key]
        self.assertEqual(branch['write_competition']['inspect'], ['Relay[3]', 'Spare'])
        self.assertIn('competing_write',branch['review'])
        self.assertEqual(branch['inspect_signals']['Spare'], 'competing_step_write')
        row = {'开始标签':'Phase=8','结束标签':'Phase=9','端点唯一源码写点':key,'同端点候选分支':key}
        duty = _row_duty(row,kinds)
        self.assertEqual((duty.kind, duty.level), ('等待','源码逻辑'))
        self.assertIn('执行顺序待核',duty.review)
        for change in [dict(结束标签='Phase=1'),dict(待核写入='unknown'),dict(其他写入来源='auxiliary')]:
            self.assertEqual(_row_duty({**row,**change},kinds).level,'暂定')
        same = self.index(machine(True)).delivery_kinds()['phase=8']['exit_kinds']
        self.assertFalse(any('required_for_target' in e for e in same.values()))

    def test_optional_handshake_or_prior_check_is_not_required_for_a_target(self):
        contact = dict(condition='Other.Ready', handshake_peers=['Other.State'],
                       peer_step_controller=None, at_known_entry=False, required=True)
        row = dict(classification='wait', duty=dict(level='源码逻辑', kind='等待'),
                   review_reasons=['competing_write'], compatible_effects=[],
                   evidence=['peer_handshake'], conditions=[contact])
        self.assertEqual(necessary_release(row), ['Other.Ready'])
        for change in (dict(required=False), dict(at_known_entry=True), dict(handshake_peers=[])):
            self.assertFalse(necessary_release(dict(row, conditions=[dict(contact, **change)])))
        self.assertFalse(necessary_release(dict(row,compatible_effects=[dict(role='actuator_command')])))

    def test_comparison_tracks_predicate_names_in_witness_keys(self):
        facts = {}
        self.index(machine()).delivery_kinds(program_exits=facts)
        row = next(v for v in facts.values() if v['start']==8 and v['end']==9)
        renamed = json.loads(json.dumps(row).replace('Spare','FlagName'))
        old = signature(row, {}, realign=True)
        self.assertEqual(old, signature(renamed, {'flagname':'spare'}, realign=True))
        other = deepcopy(renamed)
        other['write_competition']['cases'][0]['values']['FlagName'] = 1
        self.assertNotEqual(old, signature(other, {'flagname':'spare'}, realign=True))

    def test_synchronous_replay_never_chooses_a_winner(self):
        idx = self.index(machine())
        step = idx.analyze('phase',8)
        facts = {}
        idx.delivery_kinds(program_exits=facts)
        key = 'phase',8,9
        frame = Timeline([0,1,2,3], [0,1,2,3], [False]*4, set(),
                         {'Phase':[1,8,8,9], 'Relay[3]':[0,0,1,1], 'Spare':[0,0,0,0]})
        emitted = []
        checks = Observations([step], emitted.append)
        checks.replay(1,frame,['Phase'])
        visits = BranchVisits({key:dict(state='写入或门控待核')},{},{},program_exits=facts)
        visits.replay(1,frame,['Phase'])
        event = visits.event(key,{'计时状态':'完整','采集ID':'1','样本索引':3})
        result = json.loads(event['竞争写入采样'])
        self.assertEqual(result,emitted[0]['competition_samples'])
        self.assertEqual(result[0]['status'], 'candidate_alone')
        self.assertFalse(event['首写点'] or result[0]['winner_proven'])
        self.assertFalse(visits.event(key,{'计时状态':'不完整','样本索引':3})['竞争写入采样'])
        replay = visits.competitions
        def status():
            return replay.observe(frame,'Phase',3)[0]['status']
        frame.columns['Spare'][2:] = [1,1]
        self.assertEqual(status(),'coenabled')
        frame.columns['Spare'][3] = 0
        self.assertEqual(status(),'changing_window')
        frame.columns['Spare'][2] = None
        self.assertEqual(status(),'missing_or_estimated_sample')
        frame.signal_cuts['Spare'] = {3}
        self.assertEqual(status(),'discontinuous')
        del frame.columns['Spare']
        self.assertEqual(status(),'missing_channels')
