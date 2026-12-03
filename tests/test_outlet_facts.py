import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from lxml import etree

from plc_trace.analysis.boundary_logic import TRUE, compatible
from plc_trace.analysis.branch_semantics import compare_exits
from plc_trace.analysis.outlet_facts import checked_jump, guarded_requests, range_checks
from plc_trace.analysis.phase_releases import ReleaseIndex
from plc_trace.analysis.wait_steps import WaitIndex
from plc_trace.description.trace_description_context import validate_context_result
from plc_trace.source.omron_native import NativeRung, NativeWireError
from plc_trace.source.source_expressions import source_condition
from plc_trace.trace.action_branches import Write
from tests.test_wait_steps import project


def site(n=1, **fields):
    return dict(scope='Line', source_line=n, network='Cell', **fields)


def native(nodes):
    return etree.fromstring(('<Rung>' + ''.join(nodes) + '</Rung>').encode())


def ins(ref):
    return f'<ConnectionPointIn><Connection refConnectionPointOutId="{ref}"/></ConnectionPointIn>'


def out(ref):
    return f'<ConnectionPointOut connectionPointOutId="{ref}"/>'


def block(op, args, output='ENO'):
    ports = ''.join(f'<InputVariable parameterName="{name}">{ins(ref)}</InputVariable>' for name,ref in args.items())
    return (f'<Block typeName="{op}"><InputVariables>{ports}</InputVariables>'
            f'<OutputVariables><OutputVariable parameterName="{output}">{out("z")}</OutputVariable></OutputVariables></Block>')


class OutletFactTests(unittest.TestCase):
    def test_literal_jump_is_scoped_to_the_source_write(self):
        edge = Write('Cell', 63, 820, site())
        self.assertEqual(checked_jump('步63-跳转步4',edge)['text'],'跳转步820')
        self.assertIsNone(checked_jump('步64-跳转步4',edge))
        self.assertIsNone(checked_jump('步63-跳转步820',edge))
        self.assertIsNone(checked_jump('步63-准备步4的夹具',edge))

    def test_ranges_bind_each_bypass_to_its_own_limits(self):
        gate = '(Low < Force AND High >= Force) OR (Low=0 AND High=0)'
        check, = range_checks(source_condition(gate))
        self.assertEqual((check['subject'],check['lower'],check['upper']),('Force',('Low',False),('High',True)))
        for invalid in [gate.replace('High=0','Other=0'),gate.replace('Low=0 AND','Low=0 OR'),
                        gate.replace('High >= Force','High >= Other')]:
            self.assertFalse(range_checks(source_condition(invalid)))

    def test_request_feedback_instances_polarity_and_parallel_bypass(self):
        edge = Write('Line', 27, 901, site())
        def requests(operand, condition, outlet):
            s = site(3, guard_complete=True)
            return guarded_requests(edge,source_condition(outlet),[(s,source_condition(condition),
                dict(kind='coil_set',target=operand,source=s))])
        feedback = 'Gimbal[6].State.Latched[4]'
        self.assertTrue(requests('Gimbal[6].Order.Do[4]','Ready AND NOT '+feedback,feedback))
        for wrong in ['Gimbal[5].Order.Do[4]','Gimbal[6].Order.Do[3]','Gimbal[6].State.Do[4]']:
            self.assertFalse(requests(wrong,'NOT '+feedback,feedback))
        self.assertFalse(requests('Gimbal[6].Order.Do[4]',feedback,feedback))
        self.assertFalse(requests('Gimbal[6].Order.Do[4]','NOT '+feedback,feedback+' OR Skip'))

    def test_negative_ack_has_predecessor_owner_and_peer_reader(self):
        local = 'CASE Phase OF 1: Permit:=TRUE; Phase:=8; 8: IF NOT Permit THEN Phase:=9; END_IF; END_CASE;'
        peer = 'CASE Peer OF 40: IF Permit THEN Peer:=50; END_IF; 50: Permit:=FALSE; Peer:=40; END_CASE;'
        def read(source, remote):
            with TemporaryDirectory() as folder:
                path = Path(folder)/'cell.xml'
                path.write_text(project(source,remote), encoding='utf-8')
                return WaitIndex(path).analyze('phase',8).exits[0].report
        fact = read(local,peer)['reading']
        self.assertEqual((fact['rule'],fact['kind']),('peer_ack','等待'))
        for source,remote in [(local.replace('Permit:=TRUE;',''),peer),
                              (local,peer.replace('IF Permit','IF Spare')),
                              (local.replace('1:','2: Permit:=FALSE; Phase:=9; 1:'),peer)]:
            self.assertNotEqual(read(source,remote).get('reading',{}).get('rule'),'peer_ack')

    def test_conditional_copy_through_declared_union_keeps_input_and_mode(self):
        r = ReleaseIndex()
        r.scan = SimpleNamespace(scalar_member=lambda n: ('image',n.rsplit('.',1)[1],False),
                                 overlapping_types={'image'},members={('image','bits'):{'ARRAY[0..15] OF BOOL'},('image','word'):{'WORD'}})
        r.copies['ready'] = [dict(signal='Ready',source='Buffer.Bits[12]',when='NOT (Bypass)')]
        r.copies['buffer.word'] = [dict(signal='Buffer.Word',source='InputWord',when='Refresh')]
        r.changed=set(); r.prefixes={'buffer'}; r.destinations=set(r.copies)
        r.member_writes={'buffer.':{'buffer.word'}}; r.inputs={'inputword':dict(signal='InputWord',address='%IW24')}
        self.assertFalse(r.provenance('Ready',source_condition('NOT Bypass')))
        trail = r.provenance('Ready',source_condition('NOT Bypass'),retained=True)
        self.assertEqual((trail[-1]['address'],trail[1]['bit']),('%IW24',12))
        r.member_writes['buffer.'].add('buffer.bits[4]')
        self.assertFalse(r.provenance('Ready',retained=True))
        r.member_writes['buffer.'].remove('buffer.bits[4]');r.scan.overlapping_types.clear()
        self.assertFalse(r.provenance('Ready',retained=True))

    def test_enable_output_is_a_dependency_and_unknown_function_is_opaque(self):
        nodes = [f'<DataSource identifier="Ready">{out("a")}</DataSource>',
                 f'<DataSource identifier="Product.Label">{out("b")}</DataSource>']
        wire = NativeRung(native(nodes+[block('LEN',dict(EN='a',In='b'))]),symbolic=True)
        guard = wire.resolve('z')
        self.assertIn('Ready',guard.text())
        self.assertNotEqual(guard,source_condition('Ready'))
        self.assertEqual(next(iter(wire.source_conditions.definitions.values()))['kind'],'data_eno')
        for op, pin, contracts in [('Opaque','ENO',{}),('LEN','Out',{}),('LEN','ENO',{'LEN':{}})]:
            wire = NativeRung(native(nodes+[block(op,dict(EN='a',In='b'),pin)]),True,contracts)
            with self.assertRaises(NativeWireError):
                wire.resolve('z')

    def test_reread_of_a_changed_signal_is_distinct_from_the_earlier_contact(self):
        common = ['<LeftPowerRail>'+out('power')+'</LeftPowerRail>',
                  '<Contact operand="Bad">'+ins('power')+out('a')+'</Contact>']
        late = '<Contact operand="Bad" negated="true">'+ins('a')+out('z')+'</Contact>'
        same = NativeRung(native(common+[late]),True).resolve('z')
        self.assertFalse(compatible(same,'Phase',0,check_remaining=True))
        reset = '<Coil operand="Bad" latch="reset">'+ins('a')+out('r')+'</Coil>'
        wire = NativeRung(native(common+[reset,late]),True)
        self.assertTrue(compatible(wire.resolve('z'),'Phase',0,check_remaining=True))
        fact, = wire.source_conditions.definitions.values()
        self.assertEqual(fact['kind'],'contact_at_read')
        self.assertEqual(len(fact['definition']['writes']),1)

    def test_reviewed_prose_cannot_reverse_a_current_source_duty(self):
        context = dict(schema='trace-description-context-v4',basis='packet',evidence=[],required_actions=[])
        result = dict(ok=True,basis='packet',kind='判断',reasoning='源条件',actions=[dict(condition_use='wait')])
        for kind in ('动作', '其它'):
            with self.subTest(kind=kind):
                accepted, issue = validate_context_result(result,dict(context,source_duty=dict(kind=kind)))
                self.assertIsNone(accepted)
                self.assertIn('普通门控',issue)
        context['source_duty'] = dict(kind='其它')
        for kind in ('工艺等待', '机械动作'):
            with self.subTest(kind=kind):
                accepted, issue = validate_context_result(dict(result,kind=kind,actions=[dict(condition_use='check')]),context)
                self.assertIsNone(accepted)
                self.assertIn('纯判断',issue)

    def test_equal_timer_presets_keep_the_two_inputs_distinct(self):
        st = ('HoldA(IN:=Phase=63 AND NOT Present, PT:=T#5s);'
              'HoldB(IN:=Phase=63 AND NOT Spare, PT:=T#5s);'
              'CASE Phase OF 63: IF HoldA.Q THEN Phase:=80; ELSIF HoldB.Q THEN Phase:=80;'
              ' ELSE Phase:=81; END_IF; END_CASE;')
        declarations = ''.join(f'<variable name="{n}"><type><derived name="TON"/></type></variable>'
                               for n in ('HoldA','HoldB'))
        with TemporaryDirectory() as folder:
            path = Path(folder)/'cell.xml'
            path.write_text(project(st).replace('</globalVars>', declarations+'</globalVars>'), encoding='utf-8')
            index = WaitIndex(path)
            state = ('phase',63)
            profiles = compare_exits(index,state,index.analyze(*state))
        releases = [p['timer_qualifier'] for p in profiles.values() if p['to']==80]
        self.assertEqual(len(set(releases)),2)
        self.assertTrue(all(any(tag in text for text in releases) for tag in ('Present','Spare')))
