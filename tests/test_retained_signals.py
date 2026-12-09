"""Anonymous PLCopen programs with changed addresses, histories and opaque library calls."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from plc_trace.analysis.wait_steps import WaitIndex
from plc_trace.source.ir.exits import analysis_report
from tests.compare_program_analysis import compare
from tests.test_actuator_interfaces import sample, wrapper
from tests.test_plcopen_trace_control import contact, ladder, operand, port, program
from tests.test_wait_steps import project, st


SEND = '''CASE Phase OF
1: Permit:=TRUE; Phase:=2;
2: Phase:=8;
8: IF NOT Permit THEN Phase:=9; END_IF;
9: Phase:=1;
END_CASE;'''
PEER = '''CASE Peer OF
30: IF Permit THEN Peer:=40; END_IF;
40: Permit:=FALSE; Peer:=30;
END_CASE;'''


def transport(reset=None, series=False):
    def bank(name, base=''):
        address = f' address="{base}"' if base else ''
        return (f'<variable name="{name}"{address}><type><array><dimension lower="0" upper="12"/>'
                '<baseType><BOOL/></baseType></array></type></variable>')
    fields = bank('Box')+bank('Returns')+bank('Left','%MW12')+bank('Right','%MW40')
    copier = program('Transfer', st('FOR n:=0 TO 11 DO Left[n]:=Box[n]; Returns[n]:=Right[n]; END_FOR;'))
    if reset is None:
        arms = contact(1,[0],'Returns[7]')+contact(2,[0],'Returns[9]')+contact(3,[0],'Escape')
        arms += (operand(4,'T#20ms')+'<block localId="5" typeName="TON" instanceName="V">'
                 '<inputVariables>'+port('IN',3)+port('PT',4)+'</inputVariables>'
                 '<outputVariables><variable formalParameter="Q"/></outputVariables></block>')
        links = '<connection refLocalId="1"/><connection refLocalId="2"/><connection refLocalId="5" formalParameter="Q"/>'
        if series:
            arms += '<contact localId="6"><connectionPointIn>'+links+'</connectionPointIn><variable>Box[1]</variable></contact>'
            links = '<connection refLocalId="6"/>'
        reset = ladder(arms+'<coil localId="7" storage="reset"><connectionPointIn>'+links+
                       '</connectionPointIn><variable>Box[1]</variable></coil>')
    machine = SEND.replace('Permit', 'Box[1]').replace('Box[1]:=TRUE; Phase:=2;',
        'IF NOT Returns[7] OR Spare THEN IF NOT Spare THEN Box[1]:=TRUE; END_IF; Phase:=2; END_IF;')
    return project(machine).replace('</globalVars>', fields+'</globalVars>').replace(
        '</project>', copier+program('Service',reset)+'</project>')


class SourceTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/'input.xml'

    def index(self, xml):
        self.path.write_text(xml, encoding='utf-8')
        return WaitIndex(self.path)

    def inspect(self, xml):
        return self.index(xml).analyze('phase', 8).exits[0].report

    def flow(self, xml):
        flow, = self.inspect(xml)['retained_signals']
        return flow

    def test_reaching_definition_across_multiple_case_visits_and_inverse_polarity(self):
        for xml in (project(SEND, PEER), project(
                SEND.replace('NOT Permit','Permit').replace('TRUE','FALSE'),
                PEER.replace('IF Permit','IF NOT Permit').replace('FALSE','TRUE'))):
            flow = self.flow(xml)
            self.assertEqual(flow['status'], 'peer_release')
            self.assertEqual(len(flow['incoming']), 2)
            self.assertEqual(flow['requests'][0]['writer']['step'], 1)
            self.assertTrue(flow['peers'][0]['mandatory'])
            self.assertEqual(flow['gaps'], [])

    def test_history_is_universal_and_finite(self):
        join = SEND.replace('9: Phase:=1;', '9: IF Escape THEN Phase:=4; ELSE Phase:=1; END_IF; 4: Permit:=TRUE; Phase:=8;')
        flow = self.flow(project(join, PEER))
        self.assertEqual(flow['status'], 'peer_release')
        self.assertEqual({s['writer']['step'] for s in flow['requests']}, {1,4})
        for gap, code in (
                ('cycle_before_definition', join.replace('4: Permit:=TRUE;', '4:')),
                ('conditional_request', SEND.replace('Permit:=TRUE;', 'IF Present THEN Permit:=TRUE; END_IF;')),
                ('unproved_request_order', SEND.replace('Permit:=TRUE; Phase:=2;', 'Phase:=2; Permit:=TRUE;')),
                ('intervening_write', SEND.replace('2: Phase', '2: IF Escape THEN Permit:=FALSE; END_IF; Phase'))):
            with self.subTest(gap=gap):
                report = self.inspect(project(code, PEER))
                self.assertFalse(any(f['status']=='peer_release' for f in report.get('retained_signals', ())))
                if gap != 'intervening_write':
                    self.assertIn(gap, report['retained_signals'][0]['gaps'])

    def test_non_step_reset_and_unrelated_access(self):
        for suffix in ('IF Escape THEN Permit:=FALSE; END_IF;', 'Clear(Permit);', 'Ptr:=ADR(Permit);'):
            flow = self.flow(project(SEND, PEER+suffix))
            self.assertEqual(flow['status'],'candidate')
            self.assertIn('additional_access', flow['gaps'])
        self.assertEqual(self.flow(project(SEND, PEER+' (* Clear(Permit); *) Spare:=FALSE;'))['status'], 'peer_release')

    def test_parallel_unconditional_release_blocks_legacy_peer_proof(self):
        report = self.inspect(project(SEND, PEER+' Permit:=FALSE;'))
        self.assertNotIn('peer_handshake', report['evidence'])
        self.assertEqual(report['duty']['level'],'暂定')
        self.assertIn('continuous_release',report['retained_signals'][0]['gaps'])
        stale = SEND.replace('2: Phase:=8;', '2: IF NOT Permit THEN Phase:=8; END_IF;')
        row = self.inspect(project(stale, PEER))
        self.assertIn('level_already_checked',row['retained_signals'][0]['gaps'])
        self.assertNotEqual(row.get('reading',{}).get('rule'),'retained_release')

    def test_order_of_transfer_and_service_programs_is_irrelevant(self):
        xml = transport(st('IF Returns[7] THEN Box[1]:=FALSE; END_IF;'))
        a, mid, b = xml.index('<pou name="Transfer"'),xml.index('<pou name="Service"'),xml.index('</project>')
        for code in (xml, xml[:a]+xml[mid:b]+xml[a:mid]+xml[b:]):
            route, = self.flow(code)['exchanges']
            self.assertEqual((route['reply'],route['outbound'][0]['local']), ('Returns[7]', 'Box[1]'))

    def test_sibling_slot_and_branch_budget(self):
        xml = transport(st('IF Returns[7] THEN Box[1]:=FALSE; END_IF; Box[2]:=FALSE;'))
        self.assertFalse(any(w['target']=='Box[2]' for w in self.flow(xml)['other_accesses']))
        long_route = ''.join(f'{n}: Phase:={n+1}; ' for n in range(11,115))
        text = SEND.replace('2: Phase:=8;', '2: Phase:=11; '+long_route+'115: Phase:=8;')
        row = self.inspect(project(text, PEER))
        self.assertFalse(any(f['status']=='peer_release' for f in row.get('retained_signals',())))

    def test_compare_detects_swapped_reply_even_with_unchanged_duty(self):
        index = self.index(transport())
        out = {}
        index.delivery_kinds(program_exits=out)
        before = analysis_report(index, out)
        after = deepcopy(before)
        row = next(r for r in after['exits'].values() if r['retained_signals'])
        row['retained_signals'][0]['exchanges'][0]['reply'] = 'Returns[2]'
        self.assertEqual(compare(before,after)['counts'],dict(retained=1))

    def test_optional_remote_read_and_missing_observation(self):
        opt = self.flow(project(SEND,PEER.replace('IF Permit','IF Permit OR Escape')))
        self.assertFalse(opt['peers'][0]['mandatory'])
        self.assertIn('optional_read', opt['peers'][0]['gaps'])
        skip = self.inspect(project(SEND.replace('NOT Permit','NOT Permit OR Spare'),PEER))
        self.assertNotIn('retained_signals',skip)

    def test_multireply_bypass_timer_and_reverse_lookup(self):
        for series in (False,True):
            index = self.index(transport(series=series))
            exits = {}
            index.delivery_kinds(program_exits=exits)
            report = analysis_report(index, exits)
            item, = [r for r in exits.values() if r['channel']=='phase' and r['start']==8]
            flow, = item['retained_signals']
            self.assertEqual(item['duty']['level'],'暂定')
            self.assertNotEqual(item['duty']['kind'],'第三方动作')
            self.assertEqual(report['quality']['mapped_exchange_candidates'], 2)
            first, second = flow['exchanges']
            self.assertEqual([first['reply'], second['reply']], ['Returns[7]','Returns[9]'])
            self.assertTrue(first['inactive_required_on_request'])
            self.assertFalse(second['inactive_required_on_request'])
            self.assertFalse(first['fresh_reply_proven'])
            self.assertEqual(first['outbound'][0]['mapped'], 'Left[1]')
            self.assertEqual(first['inbound'][0]['mapped'], 'Right[7]')
            self.assertEqual(first['series'], 'Box[1]' if series else '')
            self.assertEqual(first['alternatives'][1]['inputs'],dict(IN='Escape', PT='T#20ms'))
            request = flow['requests'][0]
            self.assertEqual(request['bypasses'][0]['selector'],'Spare')
            self.assertEqual(exits[request['exit']]['release_checks'][0]['observation'], flow['observation'])

    def test_structured_reset_indirection_and_dynamic_write(self):
        data = transport(st('IF Returns[7] THEN Box[1]:=FALSE; END_IF; Box[Page]:=FALSE;'))
        flow = self.flow(data)
        self.assertIn('indexed_write',flow['gaps'])
        self.assertEqual([r['reply'] for r in flow['exchanges']],['Returns[7]'])
        for change in (data.replace('address="%MW12"', ''), data.replace('Left[n]:=Box[n]', 'Box[n]:=Left[n]'),
                       data.replace('Returns[7] THEN Box[1]','Returns[7] THEN Box[2]')):
            report = self.inspect(change)
            self.assertFalse(any(f['exchanges'] for f in report.get('retained_signals',())))
            self.assertNotEqual(report['duty']['kind'],'第三方动作')

    def test_overwrite_is_not_a_second_motion_or_an_observed_completion(self):
        req = 'Bus.Location_Auto[2]:=TRUE;'
        off = req.replace('TRUE','FALSE')
        first = self.inspect(sample(req+off))
        self.assertEqual(first['competing_stores'][0]['relation'],'later_write')
        self.assertEqual(first['duty']['level'],'暂定')
        self.assertFalse(first.get('phase_plan',{}).get('phases'))
        self.assertIn('command_overwritten',first['review_reasons'])
        conditional = self.inspect(sample(req+' IF Spare THEN '+off+' END_IF;'))
        self.assertEqual(conditional['competing_stores'][0]['relation'],'conditional_later_write')
        for code in (off+req, req+off+req):
            self.assertNotIn('command_overwritten',self.inspect(sample(code))['review_reasons'])


SPEC = dict(id='rev7', vendor='Workshop', library='MotionLab', version='4.0.1', namespace='V',
            type='Neutral', inputs=['A'], outputs=['B'], command_port='A', status_port='B',
            family='direct', basis='fixture',
            commands=[dict(member='Go',feedback='Home',operation='执行指令')])


def opaque():
    xml = sample('Bus.Go:=TRUE;', 'Reply.Home', calls='Unit(A:=Bus,B=>Reply);',kind='Neutral')
    return xml.replace('</project>', '<Libraries><Library Namespace="V" Name="MotionLab, 4.0.1 (Workshop)"/></Libraries></project>')


class LibraryTests(unittest.TestCase):
    def run_case(self, xml, spec=SPEC):
        with TemporaryDirectory() as tmp, patch('plc_trace.analysis.library_contracts.registry', return_value=[spec]):
            path = Path(tmp)/'p.xml'
            path.write_text(xml,encoding='utf-8')
            index = WaitIndex(path)
            row = index.analyze('phase',8).exits[0].report
            return row.get('command_facts',{}).get('commands',[]), index.actuators.libraries.audit

    def test_signature_is_independent_of_tag_names(self):
        command, audit = self.run_case(opaque())
        self.assertEqual(command[0]['feedback'],'Reply.Home')
        self.assertEqual(command[0]['proof'][0]['method'],'versioned_interface')
        self.assertFalse(command[0]['proof'][0]['implementation_visible'])
        self.assertEqual(audit[0]['status'],'matched_interface_only')

    def test_wrong_version_inverted_port_duplicate_namespace_and_local_shadow(self):
        xml = opaque()
        for other in (xml.replace('4.0.1','4.0.2'),xml.replace('4.0.1','*'),
                      xml.replace('B=>Reply','B:=Reply'), xml.replace('V"','W"'),
                      xml.replace('</Libraries>','<Library Namespace="V" Name="other"/></Libraries>'),
                      xml.replace('A:=Bus','A:=Bus,C:=Other'),xml.replace('Bus.Go','Bus.Other'),
                      xml.replace('</project>', wrapper(st('Gives.Home:=FALSE;'),'Neutral')+'</project>')):
            with self.subTest(case=other[-160:]):
                self.assertFalse(self.run_case(other)[0])

    def test_simulation_or_unresolved_mode_is_not_a_real_machine_contract(self):
        spec = dict(SPEC,inputs=['A','Mode'], requires={'Mode':['FALSE','0']})
        for mode in ('FALSE','0','TRUE','Switch'):
            xml = opaque().replace('A:=Bus',f'Mode:={mode},A:=Bus')
            commands,audit = self.run_case(xml,spec)
            self.assertEqual(bool(commands),mode in ('FALSE','0'))
            if not commands:
                self.assertEqual(audit[0]['status'],'library_mode_unverified')

    def test_contract_mismatch_cannot_fall_back_to_a_similar_name(self):
        spec = deepcopy(SPEC)
        spec['type'] = 'OEM_AxisControl'
        xml = opaque().replace('Neutral',spec['type']).replace('4.0.1','9.0.0')
        xml = xml.replace('A:=Bus,B=>Reply','Axis_In:=Bus,Axis_Out=>Reply').replace('Bus.Go','Bus.Location_Auto[2]')
        commands, audit = self.run_case(xml,spec)
        self.assertFalse(commands)
        self.assertEqual(audit[0]['status'],'unresolved_library_identity')
