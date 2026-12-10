import unittest
from dataclasses import asdict

from plc_trace.analysis.step_duty import exit_duty, start_duty


class StepDutyTests(unittest.TestCase):
    start = 'Cell.Work[41]=73'

    def test_partly_bound_peer_release_cannot_make_all_outlets_definite_motion(self):
        action = dict(kind='动作', level='源码逻辑', basis='本步发令')
        known = dict(duty=action, phase_plan={'phases': [{'kind': '动作'}]})
        partial = dict(duty=action, signals=['Permit'], port_candidates=[{'same_site': True}])
        self.assertEqual(start_duty([known, partial], self.start).level, '暂定')
        self.assertEqual(start_duty([known, dict(partial, signals=[])], self.start).level, '源码逻辑')
        self.assertEqual(start_duty([known, dict(partial, port_candidates=[])], self.start).kind, '动作')
        self.assertEqual(start_duty([partial], self.start).kind, '动作')

    def test_headings_cannot_supply_missing_evidence(self):
        raw = {'classification':'review'}
        for title in ('', '等待前站许可', '工艺延时', '机械手走取料上方位', '机器人到放料上方位', '气缸收回'):
            self.assertEqual(exit_duty(dict(raw, comment=title), self.start), exit_duty(raw, self.start))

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
            if kind == 'action':
                e['compatible_effects'] = [dict(role='actuator_command', kind='MC_MoveAbsolute')]
            return dict(e, duty=asdict(exit_duty(e, self.start)))
        first = write('alpha', '73-等待另一工位许可', 'review')
        last = write('beta', '73-等待另一工位许可', 'action')
        self.assertEqual((first['duty']['kind'], last['duty']['kind']), (None, '动作'))
        d = start_duty([first, last], self.start)
        self.assertEqual((d.kind, d.level, d.candidates), (None, '待核', ('动作',)))
        self.assertIn('不同职责', d.review)
        other = write('gamma', '73-夹具松开', 'action')
        d = start_duty([first, first, other], self.start)
        self.assertEqual((d.kind, d.level, d.candidates), (None, '待核', ('动作',)))
        self.assertIn('未解析', start_duty([first], self.start, unresolved=True).review)

    def test_optional_actuator_is_not_proof_that_it_ran_on_every_branch(self):
        e = dict(classification='action', command_required_on_exit=False,
                 compatible_effects=[{'kind': 'MC_MoveAbsolute', 'role': 'actuator_command'}])
        d = exit_duty(e, self.start)
        self.assertEqual((d.kind, d.level), ('动作', '暂定'))
        self.assertIn('使能', d.review)
        for title in ('73-移动到接料位', '73-等待两侧冷却'):
            self.assertEqual(exit_duty(dict(e, comment=title), self.start), d)
        mixed = exit_duty(dict(e, classification='mixed', evidence=['timer','actuator_command']),self.start)
        self.assertEqual((mixed.kind,mixed.level), ('动作','暂定'))
        self.assertIn('阶段边界',mixed.review)

    def test_unbound_signal_write_has_no_business_kind(self):
        e = dict(classification='review', review_reasons=['wait_or_entry_check_undetermined'],
                 compatible_effects=[dict(role='signal_write', kind='coil_set')])
        duty = exit_duty(e, self.start)
        self.assertEqual((duty.kind, duty.level, duty.display_kind), (None, '待核', '待核'))
        self.assertIn('写入', duty.basis)
        self.assertIn('入步', duty.review)

    def test_pure_record_transfer_and_a_peer_release_use_different_evidence(self):
        transfer = dict(rule='data_handoff', kind='动作', basis='复制并清除源记录，写步共用使能')
        receipt = dict(rule='same_step_exchange', kind='等待', basis='写步要求对端复位请求')
        for fact, control in [(transfer, 'transition'), (receipt, 'wait')]:
            e = dict(reading=fact, classification=control)
            d = exit_duty(e, self.start)
            self.assertEqual((d.kind, d.level), ('等待', '工时口径' if control == 'transition' else '源码逻辑'))
            self.assertIn(fact['basis'], d.basis)
            self.assertEqual(e['classification'], control)

    def test_device_call_takes_precedence_over_flow_headings(self):
        command = dict(kind='MC_MoveAbsolute', role='actuator_command')
        for note in ('73-记忆转移', '73-判断是否放料'):
            e = dict(classification='action', compatible_effects=[command], comment=note)
            self.assertEqual(exit_duty(e, self.start).kind, '动作')
            self.assertEqual(exit_duty(dict(e, compatible_effects=[], classification='transition'), self.start).kind, '等待')

    def test_software_request_feedback_does_not_identify_a_physical_device(self):
        receipt = dict(rule='request_feedback', kind='动作', basis='本步请求及同实例应答')
        e = dict(reading=receipt, classification='action', comment='73-请求同步文件')
        self.assertEqual((exit_duty(e,self.start).kind, exit_duty(e,self.start).level),(None,'待核'))
        e['comment'] = '73-轴组走安全位'
        self.assertEqual(exit_duty(e,self.start).kind,None)
