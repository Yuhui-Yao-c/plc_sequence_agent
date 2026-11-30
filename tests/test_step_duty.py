import unittest
from dataclasses import asdict

from plc_trace.analysis.step_duty import exit_duty, heading_duty, start_duty


class StepDutyTests(unittest.TestCase):
    start = 'Cell.Work[41]=73'

    def test_wait_is_the_purpose_not_a_position_signal_name_or_a_subsequent_step(self):
        for title in ('73-等待前站许可', '73-Wait for carrier', '工艺延时', '判断等待前站放行', '73 ****等待放行'):
            self.assertEqual(heading_duty(title, self.start).kind, '等待')
        for title in ('73-置位等待接料信号', '气缸前往等待位', '检查是否需要等待', '堵料报警复位',
                      'move to waiting position', '73-判断流程\n74-等待交接'):
            self.assertEqual(heading_duty(title, self.start).kind, '动作')
        for title in ('74-等待前站许可', '无需等待', 'Waiting position', '待料或堵料'):
            self.assertIsNone(heading_duty(title, self.start))

    def test_optional_feedback_keeps_action_and_a_separate_boundary_issue(self):
        e = dict(classification='review', phase_plan={'commands': [{'call': 'GenericDrive'}], 'review': ['完成反馈有并联旁路']},
                 review_reasons=['incomplete_guard'])
        d = exit_duty(e, self.start)
        self.assertEqual((d.kind, d.level), ('动作', '源码逻辑'))
        self.assertIn('GenericDrive', d.basis)
        self.assertIn('旁路', d.review)
        self.assertIn('出口条件不完整', d.review)

    def test_competing_same_endpoint_and_unresolved_start_are_not_majority_votes(self):
        def write(ident, note, kind):
            e = dict(id=ident, classification=kind, to=81, comment=note, review_reasons=['competing_write'])
            return dict(e, duty=asdict(exit_duty(e, self.start)))
        first = write('alpha', '73-等待另一工位许可', 'review')
        last = write('beta', '73-等待另一工位许可', 'transition')
        self.assertEqual((first['duty']['kind'], last['duty']['kind']), ('等待', '动作'))
        d = start_duty([first, last], self.start)
        self.assertEqual((d.kind, d.level), ('等待', '源码注释'))
        self.assertIn('不同职责', d.review)
        other = write('gamma', '73-写入复位值', 'action')
        d = start_duty([first, first, other], self.start)
        self.assertEqual((d.kind, d.level), ('动作', '暂定'))
        self.assertIn('未解析', start_duty([first], self.start, unresolved=True).review)

    def test_optional_actuator_is_not_proof_that_it_ran_on_every_branch(self):
        e = dict(classification='action', command_required_on_exit=False,
                 compatible_effects=[{'kind': 'MC_MoveAbsolute', 'role': 'actuator_command'}])
        d = exit_duty(e, self.start)
        self.assertEqual((d.kind, d.level), ('动作', '暂定'))
        self.assertIn('使能', d.review)
        e['comment'] = '73-移动到接料位'
        self.assertEqual(exit_duty(e, self.start).level, '源码注释')
        e.update(comment='73-等待两侧冷却', evidence=['timer', 'wait_comment', 'actuator_command'])
        self.assertEqual(exit_duty(e, self.start).kind, '等待')
        e.update(classification='mixed', evidence=['wait_comment', 'actuator_command'])
        self.assertEqual(exit_duty(e, self.start, only_exit=True).kind, '等待')
        self.assertEqual(exit_duty(e, self.start).kind, '动作')

    def test_an_unsampled_gate_does_not_establish_a_wait_by_itself(self):
        e = dict(classification='review', review_reasons=['wait_or_entry_check_undetermined'],
                 compatible_effects=[dict(role='signal_write', kind='coil_set')])
        duty = exit_duty(e, self.start)
        self.assertEqual((duty.kind, duty.level), ('动作', '暂定'))
        self.assertIn('写入', duty.basis)
        self.assertIn('入步', duty.review)
