"""Business responsibility is independent of wording, sample duration and branch counts."""
from dataclasses import asdict
from itertools import permutations
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest

from plc_trace.analysis.duty_evidence import source_responsibility
from plc_trace.analysis.step_duty import Duty, KINDS, DUTY_SCHEMA, start_duty, unassigned
from plc_trace.analysis.wait_steps import WaitIndex
from plc_trace.output.time_breakdown import _row_duty
from plc_trace.source.source_expressions import source_condition
from tests.test_operator_routes import production_xml


class SourceProofTests(unittest.TestCase):
    def setUp(self):
        self.edge = NS(channel='p', start=7, end=8, site={}, id='target', body='local')
        self.index = NS(independent_cursors={'p','remote'}, other_step_work=set(), work_guards={},
                        writers={}, releases=NS(provenance=lambda n: ['%IX1.0'] if n == 'Field' else []),
                        bound=lambda s, _: source_condition(s['guard']),
                        index=NS(incoming={}, entries={}))
        self.report = dict(guard_complete=True, compatible_effects=[])

    def prove(self, condition, common=()):
        return source_responsibility(self.index, self.edge, source_condition(condition),
                                     {source_condition(term).key() for term in common}, self.report)

    def write(self, name, level=True, owner='remote', step=9, complete=True):
        self.index.writers.setdefault(name.lower(), []).append(dict(
            controller=owner, level=level, value=level, step=step, guard='TRUE',
            source={'scope': owner, 'source_line': 10}, guard_complete=complete))

    def test_all_paths_must_use_an_independent_source(self):
        self.write('Return')
        for condition in ('Field AND Option', 'Return OR Field', '(Option AND Field) OR Return'):
            duty, proof = self.prove(condition)
            self.assertEqual((duty.kind, duty.level), ('等待', '暂定'))
            self.assertFalse(duty.confirmed_wait)
            self.assertEqual(proof['outlet'], 'target')
        self.assertIsNone(self.prove('Field OR Option'))
        self.assertIsNone(self.prove('Field', common=('Field',)))
        self.assertIsNone(self.prove('NOT Return'))
        self.write('Field', owner='p', step=7)
        self.assertIsNone(self.prove('Field'))

    def test_required_integer_value_matches_peer_write(self):
        self.write('Status', level=None)
        self.index.writers['status'][0]['value'] = 'INT#42'
        self.assertEqual(self.prove('Status=42')[1]['producers'][0]['origin'], 'peer_write')
        self.assertIsNone(self.prove('Status=41'))
        self.assertIsNone(self.prove('Status<>42'))

    def test_incomplete_peer_needs_opposite_request_at_known_predecessor(self):
        self.write('Request', False, complete=False)
        self.assertIsNone(self.prove('NOT Request'))
        self.index.index.incoming['p', 7] = [NS(start=1, body='local', guard_known=True)]
        self.write('Request', owner='p', step=1)
        duty, proof = self.prove('NOT Request')
        self.assertEqual((duty.kind, duty.level), ('等待', '暂定'))
        self.assertEqual(proof['producers'][0]['origin'], 'paired_peer_candidate')
        self.assertEqual(proof['producers'][0]['requests'][0]['step'], 1)
        self.assertIsNone(self.prove('NOT Request OR Escape'))
        self.index.writers['request'][0]['controller'] = 'logger'
        self.assertIsNone(self.prove('NOT Request'))

    def test_unknown_guards_calls_and_unscoped_work_do_not_supply_a_duty(self):
        self.report['guard_complete'] = False
        self.assertIsNone(self.prove('Field'))
        self.report.update(guard_complete=True, compatible_effects=[{'role': 'source_call'}])
        self.assertIsNone(self.prove('Field'))
        self.report['compatible_effects'].clear()
        for state in [('p', None), ('p', 7)]:
            self.index.other_step_work = {state}
            self.assertIsNone(self.prove('Field'))

    def test_motion_bypass_on_a_renamed_non_hmi_selector(self):
        def analyze(**opts):
            with TemporaryDirectory() as td:
                p = Path(td) / 'cell.xml'
                p.write_text(production_xml('PhotoSwitch', **opts), encoding='utf-8')
                return WaitIndex(p).analyze('phase', 73).report
        for destination in (65, 91):
            step = analyze(end=destination)
            self.assertNotIn('production_route', step)
            skip, execute = step['exits']
            self.assertEqual(skip['duty']['kind'], '其它')
            self.assertEqual(skip['duty_evidence']['normal'], execute['id'])
            self.assertIsNone(step['duty']['kind'])
            self.assertEqual(step['duty']['state'], '分支相关')
            self.assertEqual(set(step['duty']['candidates']), {'动作', '其它'})
        for opts in [dict(other='PanelButton:=FALSE;'), dict(feedback='Travel.Done AND Permit')]:
            self.assertFalse(any('complementary_bypass' in e['evidence'] for e in analyze(**opts)['exits']))

    def test_unknown_and_nonunanimous_starts_never_vote(self):
        action, wait = (dict(duty=asdict(Duty(k, 'written'))) for k in ('动作','等待'))
        undecided = dict(duty=asdict(unassigned('未识别调用', 'unbound_call')))
        for exits in permutations([action, action, wait, undecided]):
            duty = start_duty(exits, 'P=7')
            self.assertEqual((duty.display_kind, duty.state, duty.candidates), ('待核','分支相关',('动作','等待')))
            self.assertNotIn(duty.kind, KINDS)
        self.assertEqual(start_duty([undecided]*2, 'P=7').state, '未判定')
        self.assertEqual(start_duty([action,action], 'P=7').kind, '动作')

    def test_elapsed_time_and_text_cannot_promote_unassigned_or_reuse_old_default(self):
        pair = {'开始标签': 'P=7', '结束标签':'P=8'}
        for ms in (None, 0, 83_471):
            row = dict(pair, 时长=ms, 动作描述='等待到位', HMI='机构执行')
            self.assertEqual(_row_duty(row, {}).display_kind, '待核')
            stale = dict(fact_schema=DUTY_SCHEMA-1, duty=asdict(Duty('等待', '旧默认', '暂定')))
            self.assertEqual(_row_duty(row, {'p=7':stale}).rule, 'stale_evidence')
