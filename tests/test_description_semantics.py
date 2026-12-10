"""Counterexamples for the outlet -> language boundary, independent of vendor tag names."""
from copy import deepcopy
from unittest import TestCase

from plc_trace.description.condition_language import release_phrase, render
from plc_trace.description.description_review import _prepare
from plc_trace.description.step_semantics import evidence_lines, project, review_reason
from plc_trace.description.trace_description_context import validate_context_result
from plc_trace.source.source_expressions import source_condition


def packet(guard, **extra):
    return dict(schema='trace-description-context-v4', basis='test', required_actions=[], evidence=[
        dict(id='branch', category='source_branch', local=True, data={'variable':'Mode', 'from':1}),
        dict(id='guard', category='step_condition', local=True, data=dict(
            guard=guard, guard_complete=True, condition_symbols=['Permit','Skip','Lock']))], **extra)


def check(ctx, *clauses):
    return validate_context_result(dict(ok=True, basis=ctx['basis'], kind='条件判断',
        reasoning='本步的接线条件', actions=list(clauses)), ctx)


def sample():
    source = dict(scope='Work', network='1', source_line=90)
    write = dict(controller='Supply', step=4, source=dict(source, source_line=42),
                 operation='coil_set', level=True, guard='Supply=4 AND Open', guard_complete=True)
    opposite = dict(write, step=9, guard='Supply=9 AND Home', level=False, operation='coil_reset')
    proof = dict(producers=[dict(condition='Permit', origin='peer_write')])
    row = dict(channel='mode', start=1, end=2, source=source, complete=True,
               duty=dict(kind='等待', level='暂定'), duty_evidence=proof,
               conditions=[dict(expression='Permit', role='guard', operands=['Permit'], required=True)],
               writes=[], commands=[])
    return dict(program_analysis=dict(exits={'exit': row}, signal_writers={'permit':[write, opposite]}),
                process_facts={'mode=1':dict(guards={'exit':'Run AND Permit'}, effects=[])})


class PredicateTests(TestCase):
    def test_polarity_and_false_clauses(self):
        test = dict(subject='放行许可', subject_symbol='Permit', source_ref='guard', condition_use='check')
        for guard, good, bad in [('Permit','是否置位','是否复位'), ('NOT Permit','是否复位','是否置位')]:
            context = packet('Mode=1 AND '+guard)
            self.assertIsNotNone(check(context, dict(test, action=good))[0])
            self.assertIsNone(check(context, dict(test, action=bad))[0])
            self.assertIsNone(check(context, dict(test, action='为真时放行'))[0])
            self.assertIsNone(check(context, dict(test, subject='许可已置位'))[0])
            self.assertEqual('未置位' in check(context, test)[0]['desc'], guard.startswith('NOT'))

    def test_optional_contact_not_a_mandatory_release(self):
        clause = dict(subject='门锁', subject_symbol='Lock', source_ref='guard', condition_use='check')
        self.assertIsNone(check(packet('Permit OR Lock'), clause)[0])
        self.assertIsNone(check(packet('Lock AND NOT Lock'), clause)[0])
        self.assertIsNotNone(check(packet('Lock AND (Permit OR Skip)'), clause)[0])

    def test_full_condition_preserves_bypass_and_operators(self):
        frame = dict(condition='(Permit AND NOT Lock) OR Skip', release_ref='RL1', complete=True)
        ctx = packet(frame['condition'], step_semantics=frame, required_release='RL1')
        answer = dict(release_ref='RL1', names={'Permit':'许可', 'Lock':'互锁', 'Skip':'旁路'})
        obj, issue = check(ctx, answer)
        self.assertFalse(issue)
        self.assertIn('（互锁未置位且许可置位）或旁路置位', obj['desc'])
        for change in [dict(release_ref='RL2'), dict(action='复位'), dict(names={'Other':'许可'}),
                       dict(names={'Permit':'许可', 'Lock':'许可'}), dict(names={'Permit':'许可为假'}),
                       dict(names={'Permit':'9号许可'}), dict(group_name='许可'), dict(focus=['Permit'])]:
            self.assertIsNone(check(ctx, dict(answer, **change))[0])
        self.assertIsNone(check(ctx, answer, answer)[0])
        self.assertIsNone(check(ctx, dict(source_ref='guard',subject='许可',action='置位'))[0])
        self.assertIsNone(render(source_condition('Permit OR @wired_output(FB#2.Q)')))

    def test_group_is_same_polarity_and_only_conjunction(self):
        for cond, allowed in [('X AND Y',True),('X AND NOT Y',False),('X OR Y',False),('X=1 AND Y=2',False)]:
            _, issue = release_phrase(dict(condition=cond,complete=True), dict(group_name='侧向许可'))
            self.assertEqual(not issue, allowed)

    def test_summary_cannot_drop_individual_parallel_arms(self):
        frame = dict(condition='Run AND (A OR B)', complete=True)
        text, issue = release_phrase(frame, dict(focus=['A']))
        self.assertFalse(issue)
        self.assertEqual(text, '核对（A置位或B置位）等条件')
        self.assertTrue(release_phrase(dict(frame, producers=[{}]), dict(focus=['A']))[1])

    def test_compact_expression_requires_exact_complements(self):
        valid = '(P=2 AND Q<>2) OR (P<>2 AND Q=2)'
        self.assertIn('恰有一项等于2', render(source_condition(valid)))
        for wrong in [valid.replace('Q<>2','Q<>1'),valid.replace('Q=2','Q<>2'),valid+' OR Skip']:
            self.assertNotIn('恰有一项', render(source_condition(wrong)))
        self.assertEqual(render(source_condition('R[5] OR R[6]')), 'R[5～6]至少一项置位')
        self.assertNotIn('～', render(source_condition('R[5] OR R[7]')))
        self.assertNotIn('～', render(source_condition('R[5] AND X[6]')))

    def test_sparse_addresses_and_hidden_predicates_are_not_ranges(self):
        self.assertNotIn('～',render(source_condition('R[5] OR R[999999999]')))
        self.assertIsNone(render(source_condition('__source_predicate_1 OR __source_predicate_2')))

    def test_writes_do_not_accept_opposite_operation_or_foreign_id(self):
        writes = [dict(write_ref='WR1', target='Ack', operation='coil_reset')]
        ctx = packet('Permit', step_semantics=dict(writes=writes))
        c = dict(write_ref='WR1', name='应答信号')
        self.assertIn('复位应答信号',check(ctx,c)[0]['desc'])
        for change in [dict(action='置位'),dict(write_ref='wrong'),dict(name='应答置位')]:
            self.assertIsNone(check(ctx,dict(c,**change))[0])
        ctx['evidence'].append(dict(id='raw',category='current_command',local=True,
            data=dict(arguments='Ack',command='coil_reset',role='source_write')))
        cl = dict(source_ref='raw',subject_symbol='Ack',subject='应答',action='置位')
        self.assertIsNone(check(ctx,cl)[0])
        self.assertIsNotNone(check(ctx,dict(cl,action='复位'))[0])

    def test_pending_cannot_be_reworded_as_wait(self):
        c = packet('Permit',source_duty=dict(level='待核',kind=None))
        wait = dict(source_ref='guard',subject='许可',subject_symbol='Permit',condition_use='wait')
        self.assertIsNone(check(c,wait)[0])
        self.assertIsNotNone(check(c,dict(wait,condition_use='check'))[0])
        answer = dict(ok=True, basis=c['basis'], kind='工艺等待', reasoning='触点核对',
                      actions=[dict(wait,condition_use='check')])
        self.assertIsNone(validate_context_result(answer,c)[0])


class SemanticsTests(TestCase):
    def test_producer_scope_and_immutable_input(self):
        data = sample()
        baseline = deepcopy(data)
        frame = project(data,'exit')
        self.assertEqual(frame['guard'],'Run AND Permit')
        self.assertEqual(frame['condition'],'Permit')
        lines = '\n'.join(evidence_lines(frame))
        for text in ['Supply=4 置位 Permit','Supply=9 复位 Permit','AND Home','XML行42']:
            self.assertIn(text,lines)
        self.assertEqual(data,baseline)
        self.assertFalse(evidence_lines(frame,'动作'))
        self.assertTrue(evidence_lines(frame,'等待'))
        self.assertIsNone(project(data,'unknown'))

    def test_alternative_cannot_be_presented_as_one_producer(self):
        data = sample()
        data['process_facts']['mode=1']['guards']['exit']='Permit OR Skip'
        self.assertIn('OR Skip',project(data,'exit')['condition'])
        data['program_analysis']['exits']['exit']['complete']=False
        self.assertNotIn('release_ref',project(data,'exit'))

    def test_weak_comment_review_and_source_fallback(self):
        data = sample()
        frame = project(data, 'exit')
        info = dict(description='1-预留')
        self.assertTrue(review_reason(info, frame))
        class Fake:
            def packet(self, *args, **kwargs):
                return packet('Permit')
        fake = Fake()
        fake.context = fake
        trace = [{'中位数时长ms':123}]
        _prepare(info,frame,fake,frame['duty'],'Mode=1',False,trace)
        context = info['description_context']
        self.assertFalse(info['description'])
        self.assertEqual(context['required_release'],frame['release_ref'])
        self.assertEqual(context['observations'],trace)
        self.assertEqual(info['source_fallback']['reading']['text'],'核对Permit置位')
        self.assertIn('原注「预留」',''.join(evidence_lines(info['step_semantics'])))
        self.assertEqual(frame['duty'],data['program_analysis']['exits']['exit']['duty'])

    def test_switch_pair_requires_same_scope_and_complement(self):
        data = sample()
        row = data['program_analysis']['exits']['exit']
        row['duty_evidence']=None
        proc = data['process_facts']['mode=1']
        proc['guards']['exit']='Ready AND NOT Eye AND NOT Busy'
        on = dict(role='actuator_command',kind='coil_set',target='Drive',source=dict(row['source'],source_line=30),
                  guard='Mode=1 AND (Eye OR NOT Ready)')
        off = dict(on,role='signal_write',kind='coil_reset',source=dict(row['source'],source_line=31),
                   guard='Mode=1 AND NOT Eye AND Ready')
        proc['effects'] = [on,off]
        row['writes']=[dict(operation='coil_reset',source=off['source'],target='Drive',guard=off['guard'])]
        frame=project(data,'exit')
        self.assertIn('latch',frame)
        text, issue=release_phrase(frame,dict(names={'Drive':'点动','Busy':'机构忙','Eye':'感应','Ready':'许可'}))
        self.assertFalse(issue)
        self.assertIn('撤销，核对机构忙未置位',text)
        on['guard_complete']=False
        self.assertNotIn('latch',project(data,'exit'))
        on['guard_complete']=True
        on['guard']='Mode=1 AND Eye'
        self.assertNotIn('latch',project(data,'exit'))
        on.update(guard='Mode=1 AND (Eye OR NOT Ready)',source=dict(on['source'],scope='Other'))
        self.assertNotIn('latch',project(data,'exit'))

    def test_routing_requires_this_step_and_known_operands(self):
        ctx = packet('In[1] OR In[2]', routing=dict(
            route_ref='RT', symbols=['In[1]', 'In[2]'], destinations=[10,20],
            selectors=[(10,'In[1]'), (20,'In[2]')]))
        clause = dict(route_ref='RT', names={'In[1]':'许可1','In[2]':'许可2'})
        self.assertEqual('按条件分流，步10需许可1，步20需许可2', check(ctx, clause)[0]['desc'])
        for change in (dict(route_ref='elsewhere'), dict(names={'Out':'许可'}),
                       dict(action='转步10'), dict(names={'In[1]':'许可2'})):
            self.assertIsNone(check(ctx, dict(clause, **change))[0])
        self.assertIsNone(check(ctx, clause, clause)[0])

    def test_shared_destination_does_not_select_an_individual_path(self):
        class Source:
            def packet(self, *args, **kwargs):
                return packet('Permit OR Skip')
        src = Source()
        src.context = src
        a = {'from':1, 'to':2, 'scope':'PLC', 'guard':'Mode=1 AND Permit',
             'guard_complete':True, 'source_id':'a'}
        b = dict(a, guard='Mode=1 AND Skip', source_id='b')
        duty = dict(level='待核', kind=None)
        for change in (dict(scope='Other'), dict(to=3), dict(guard_complete=False), dict(source_id='a'), {}):
            info = dict(description='预留', start_state_writes=[a,dict(b,**change)])
            _prepare(info,None,src,duty,'Mode=1',True,[])
            if change:
                self.assertNotIn('source_fallback',info)
                continue
            ctx = info['description_context']
            routing = ctx['routing']
            self.assertEqual([2],routing['destinations'])
            self.assertEqual({'Permit','Skip'},set(routing['symbols']))
            obj, issue = check(ctx,dict(route_ref=routing['route_ref'],names={'Permit':'许可','Skip':'旁路'}))
            self.assertFalse(issue)
            self.assertIn('候选条件',obj['desc'])
            self.assertIn('许可',obj['desc'])
            self.assertIn('旁路',obj['desc'])
            self.assertEqual({'a','b'},set(info['source_fallback']['refs']))


    def test_single_write_indexed_by_two_conditions_preserves_both_references(self):
        data = sample()
        sites = data['program_analysis']['signal_writers']['permit']
        sites[1]['source']=dict(sites[1]['source'],node='reset',source_line=82)
        sites[0]['source']['node']='a'
        sites[0]['guard']='Supply=4 AND Slot=1'
        sites.append(dict(sites[0], controller='Slot',step=1,guard='supply=4 AND Slot=1'))
        frame = project(data,'exit')
        self.assertEqual(frame['writers']['Permit']['count'],2)
        lines = '\n'.join(evidence_lines(frame))
        self.assertEqual(lines.count('XML行42'),1)
        self.assertIn('Supply=4、Slot=1',lines)
        sites[-1]['source']=dict(sites[0]['source'],node='b')
        self.assertEqual(project(data,'exit')['writers']['Permit']['count'],3)
        sites[-1]['source']=sites[0]['source']
        sites[0]['guard']="Code='a'"
        sites[-1]['guard']="Code='A'"
        self.assertEqual(project(data,'exit')['writers']['Permit']['count'],3)

    def test_oversize_excel_evidence_keeps_complete_linked_text(self):
        from openpyxl import Workbook
        from plc_trace.output.time_breakdown import _cell, _details
        wb = Workbook()
        sheet = wb.active
        text = '源码写点 BR1\n' + '条件A AND 条件B\n' * 3500 + '终点'
        primary = _cell(sheet,3,16,text)
        _details(wb,primary,'Mode=1','Mode=2','证据链',text)
        self.assertIn('完整证据链见',primary.value)
        self.assertIn('源码写点 BR1',primary.value)
        self.assertLess(len(primary.value),32767)
        self.assertEqual(primary.hyperlink.location,"'文本详情'!E2")
        self.assertEqual('\n'.join(c.value for c in wb['文本详情']['E'][1:]),text)
        wb.close()
