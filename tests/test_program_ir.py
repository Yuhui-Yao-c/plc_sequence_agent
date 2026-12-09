"""Executable, anonymous PLC inputs. No project, device or step allowlist."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from plc_trace.analysis.wait_steps import WaitIndex
from plc_trace.capture.write_index import write_index
from plc_trace.source.ir.exits import local_cases
from plc_trace.source.ir.structured import Lowering
from plc_trace.source.source_expressions import source_condition
from tests.compare_program_analysis import compare as compare_reports
from tests.test_actuator_interfaces import declaration, sample, wrapper
from tests.test_plcopen_trace_control import compare, ladder, network, operand, program, write_block
from tests.test_wait_steps import project, st


def array(name, kind, low=1, high=2):
    return (f'<variable name="{name}"><type><array><dimension lower="{low}" upper="{high}"/>'
            f'<baseType><derived name="{kind}"/></baseType></array></type></variable>')


def machine(code, fields, kind='Geometry', extra=''):
    return (f'<pou name="{kind}" pouType="functionBlock"><interface>'
            '<inOutVars>' + ''.join(declaration(n,'Record') for n in fields) + '</inOutVars>'
            '<localVars>' + extra + '</localVars></interface>' + st(code) + '</pou>')


def cell(model, calls, request, condition, declarations='', extra='', inline=False):
    seq = f'CASE Phase OF 1: Phase:=8; 8: {request} IF {condition} THEN Phase:=9; END_IF; 9: Phase:=1; END_CASE;'
    logic = st(calls) if not inline else ladder(
        '<block localId="9" typeName="EXECUTE"><addData><data>'
        f'<STCode><![CDATA[{calls}]]></STCode></data></addData></block>')
    service = ('<pou name="Consumer" pouType="program"><interface><localVars>'
               + array('Rack','Geometry') + '</localVars></interface>' + logic + '</pou>')
    tasks = ('<resource><task name="Slow" interval="PT0.004S"><pouInstance name="Cell"/></task>'
             '<task name="Fast" interval="PT0.002S"><pouInstance name="Consumer"/></task></resource>')
    return project(seq).replace('</globalVars>', declarations+'</globalVars>').replace(
        '</project>', service+model+tasks+extra+'</project>')


def motion():
    return machine('''
        FOR j:=0 TO 3 DO
            IF ReturnBits.At[j] THEN Mail.Run[j]:=FALSE; END_IF;
            IF Mail.Run[j] THEN Goal:=Table.P[j]; END_IF;
            ReturnBits.At[j]:=ABS(PresentPosition-Table.P[j])<0.2;
        END_FOR;
        Travel(Axis:=Motor, Execute:=Enabled, Position:=Goal);
    ''', ('Mail','ReturnBits','Table'), extra=declaration('Travel','MC_MoveAbsolute'))


CALLS = '''FOR j:=1 TO 2 BY 1 DO
   IF j>2 THEN EXIT; END_IF;
   IF Good[j] THEN Rack[j](Mail:=Send[j+7], ReturnBits:=Reply[j+7], Table:=Data[j]); END_IF;
END_FOR;'''


def servo(body=None, calls=CALLS, response='Reply[8].At[2]', request='Send[8].Run[2]', **options):
    return cell(body or motion(), calls, request+':=TRUE;', response,
                array('Send','Command',8,9)+array('Reply','Answer',8,9)+array('Data','Position'), **options)


DUAL = '''
IF Pack.Seek THEN
 Pack.L:=TRUE; Pack.R:=FALSE; Pack.Last:=4;
END_IF;
IF Pack.Back THEN
 Pack.R:=TRUE; Pack.L:=FALSE; Pack.Last:=6;
END_IF;
Pack.LeftOK:=(Pack.Left OR Delay.Q) AND NOT Pack.Right AND Pack.Last=4;
Pack.RightOK:=Pack.Right AND NOT Pack.Left AND 6=Pack.Last;'''


def double(code=DUAL, request='Seek', feedback='LeftOK'):
    return cell(machine(code,('Pack',)), 'FOR n:=1 TO 2 DO Rack[n](Pack:=Bag[n]); END_FOR;',
                f'Bag[2].{request}:=TRUE;', f'Bag[2].{feedback}', array('Bag','Record'))


def mapped(direction='input', output=True, slot=1, test=1):
    model = machine(f'''
        FOR n:=0 TO 2 DO
            IF Finish.OK[n] AND Latch[n] THEN Ticket.Run[n]:=FALSE; END_IF;
            Finish.OK[n]:=ABS(Pos[n]-Current)<1 AND ((n={test} AND Link.Green) OR n>1);
        END_FOR;
        Link.Red:=Ticket.Run[1];''', ('Finish','Ticket','Link'))
    def mapping(field, io):
        return (f'<Parameter><Attributes channel="{io}"/><Mapping><Element>App.Device[2].{field}'
                '</Element></Mapping></Parameter>')
    return cell(model, 'Rack[1](Finish:=Ack[2], Ticket:=Req[2], Link:=Device[2]);',
                f'Req[2].Run[{slot}]:=TRUE;', f'Ack[2].OK[{slot}]',
                array('Req','R')+array('Ack','A')+array('Device','D'),
                mapping('Green',direction) + (mapping('Red','output') if output else ''))


class ProgramIRTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = self.root/'anonymous.xml'

    def inspect(self, xml):
        self.source.write_text(xml,encoding='utf8')
        index = WaitIndex(self.source)
        step, = index.targets(['Phase=8'])
        result, = index.analyze(*step).exits
        return result.report

    def drive(self, xml):
        row = self.inspect(xml)
        self.assertEqual(row['duty']['kind'], '动作')
        result, = [e['drive'] for e in row['compatible_effects'] if e.get('drive')]
        return result

    def no_drive(self, xml):
        row = self.inspect(xml)
        self.assertFalse(any(e.get('drive') for e in row['compatible_effects']))
        self.assertFalse(row.get('phase_plan',{}).get('phases'))

    def test_scope_binding_with_offset_and_unreachable_exit(self):
        for inline in (False,True):
            d = self.drive(servo(inline=inline))
            self.assertEqual(d['feedback'],'Reply[8].At[2]')
            self.assertEqual(d['binding']['instance'],'Consumer.Rack[1]')
            self.assertEqual(d['binding']['enable'],'Good[1]')
            proof, = d['proof']
            self.assertEqual(proof['method'],'indexed_motion')
            self.assertEqual(proof['task'][0]['period_ms'],2)
            self.assertEqual(proof['indices'],(('j',1),))

    def test_anonymous_renaming_and_alternative_loop_bounds(self):
        named = servo()
        for before,after in [('Geometry','G72'),('Mail','Blue'),('ReturnBits','Oak'),('Run','Alpha'),
                             ('At[','Final['),('Travel','Unit'),('Send','Pine'),('Reply','Olive')]:
            named = named.replace(before,after)
        self.assertEqual(self.drive(named)['feedback'],'Olive[8].Final[2]')
        unrolled = 'IF Good[1] THEN Rack[1](Mail:=Send[8],ReturnBits:=Reply[8],Table:=Data[1]); END_IF;'
        self.assertEqual(self.drive(servo(calls=unrolled))['feedback'],self.drive(servo())['feedback'])
        offset = servo().replace('j+7','j+12').replace('lower="8" upper="9"','lower="13" upper="14"')
        offset = offset.replace('Send[8]','Send[13]').replace('Reply[8]','Reply[13]')
        self.assertEqual(self.drive(offset)['feedback'],'Reply[13].At[2]')

    def test_early_exit_disabled_malformed_and_duplicate_instances(self):
        for code in [CALLS.replace('j>2','j=1'), 'RETURN; '+CALLS, 'IF FALSE THEN '+CALLS+' END_IF;',
                     CALLS.replace('j>2','Abort'), CALLS.replace('TO 2','TO Limit'),
                     CALLS.replace('BY 1','BY 0'), CALLS.replace('Rack[j]', 'Rack[j+3]'),
                     CALLS.replace('Mail:=','Mail=>'), CALLS.replace('j+7','8'),
                     CALLS+' Rack[1](Mail:=Send[9], ReturnBits:=Reply[9], Table:=Data[2]);']:
            with self.subTest(code=code):
                self.no_drive(servo(calls=code))
        first = CALLS.replace('j>2','j=2')
        self.drive(servo(calls=first))
        self.no_drive(servo(calls=first, request='Send[9].Run[2]',response='Reply[9].At[2]'))

    def test_broken_motion_path_and_invalid_point_are_not_proofs(self):
        for a,b in [('MC_MoveAbsolute','AlarmLogger'),('Execute:=Enabled','Execute:=FALSE'),
                    ('Goal:=Table.P[j]','Goal:=Other.P[j]'),('IF Mail.Run[j]','IF NOT Mail.Run[j]'),
                    ('ReturnBits.At[j] THEN','ReturnBits.At[j+1] THEN'), ('Position:=Goal','Position:=Other')]:
            with self.subTest(a=a):
                self.no_drive(servo(body=motion().replace(a,b)))
        self.no_drive(servo(request='Send[8].Run[4]'))
        dynamic = self.drive(servo(request='Send[8].Run[Setting.Number]'))
        self.assertEqual(dynamic['feedback'],'')
        self.assertFalse(self.inspect(servo(response='Reply[9].At[2]')).get('phase_plan',{}).get('phases'))

    def test_standard_st_pins_require_correct_polarity(self):
        code = 'Y(Execute:=Wants.Green, Done=>Gives.Blue);'
        source = wrapper(st(code)).replace('</interface>','<localVars>'+declaration('Y','MC_MoveAbsolute')+'</localVars></interface>')
        xml = sample('Bus.Green:=TRUE;', 'Reply.Blue', kind='Parcel', calls='Unit(Wants:=Bus,Gives=>Reply);', definitions=source)
        self.assertEqual(self.drive(xml)['proof'][0]['method'],'motion_pins')
        self.no_drive(xml.replace('Execute:=Wants','Execute:=NOT Wants'))
        self.no_drive(xml.replace('Done=>','Done:='))

    def test_opposite_outputs_share_one_reference_and_two_sensors(self):
        for req, fb in [('Seek','LeftOK'), ('Back','RightOK')]:
            drive = self.drive(double(request=req,feedback=fb))
            self.assertEqual(drive['feedback'],'Bag[2].'+fb)
            self.assertEqual(drive['proof'][0]['method'],'opposed_outputs')
        for code in [DUAL.replace('Pack.L:=FALSE','Pack.L:=TRUE'),
                     DUAL.replace('6=Pack.Last','4=Pack.Last'),DUAL.replace('NOT Pack.Right','NOT Pack.Unknown')]:
            self.no_drive(double(code))

    def test_physical_map_must_be_complete_and_match_this_slot(self):
        drive = self.drive(mapped())
        self.assertEqual(drive['proof'][0]['terminal_paths'],['Device[2].Red','Device[2].Green'])
        for xml in [mapped(output=False),mapped(direction='output'),mapped(slot=2),mapped(test=2)]:
            self.no_drive(xml)

    def test_out_of_range_actual_and_overwritten_goal(self):
        self.no_drive(servo().replace('lower="8" upper="9"', 'lower="9" upper="9"'))
        self.no_drive(servo(body=motion().replace('Travel(Axis', 'Goal:=0; Travel(Axis')))
        self.no_drive(servo(body=motion().replace('Execute:=Enabled', 'Execute:=NOT Enabled')))
        self.no_drive(servo(body=motion().replace('Travel(Axis',
            'Travel.Execute:=TRUE; Travel.Execute:=FALSE; Travel(Axis').replace(' Execute:=Enabled,', '')))

    def test_bus_contract_can_rename_both_members_and_reject_wrong_codes(self):
        block = ('<pou name="Parcel" pouType="functionBlock"><interface><inputVars>' +
                 declaration('EIP_Input','Bytes') + '</inputVars><outputVars>' +
                 declaration('ReplyPort','Flags') + declaration('EIP_Output','Bytes') +
                 '</outputVars><inOutVars>' + declaration('SendPort','Requests') + '</inOutVars></interface>')
        send = 'FOR i:=0 TO 9 DO IF SendPort.Fire[i] THEN EIP_Output[6]:=INT_TO_BYTE(i+1); END_IF; END_FOR;'
        receive = 'FOR j:=0 TO 9 DO ReplyPort.Finished[j]:=EIP_Input[6]=INT_TO_BYTE(j+1); END_FOR;'
        reset = 'FOR k:=0 TO 9 DO IF ReplyPort.Finished[k] THEN SendPort.Fire[k]:=FALSE; END_IF; END_FOR;'
        xml = sample('Bus.Fire[5]:=TRUE;', 'Reply.Finished[5]', kind='Parcel',
                     calls='Unit(SendPort:=Bus, ReplyPort=>Reply, EIP_Input:=RX, EIP_Output=>TX);',
                     definitions=block+st(send+receive+reset)+'</pou>')
        drive = self.drive(xml)
        self.assertEqual(drive['feedback'], 'Reply.Finished[5]')
        self.assertEqual(drive['proof'][0]['terminal_paths'], ['Devices.TX[6]', 'Devices.RX[6]'])
        self.assertEqual(self.drive(xml.replace('Fire[5]', 'Fire[Parameter.Index]'))['feedback'],'')
        for bad in (xml.replace('j+1', 'j+2'), xml.replace('Input[6]', 'Input[7]'),
                    xml.replace(reset, ''), xml.replace('Fire[5]', 'Fire[10]'),
                    xml.replace('EIP_Output=>TX', 'EIP_Output=>RX')):
            self.no_drive(bad)

    def test_missing_library_candidates_require_independent_concordant_instances(self):
        calls = 'Unit(CL_In:=Bus, CL_Out=>Reply); Twin(CL_In:=Alternate, CL_Out=>Other);'
        xml = sample('Bus.Send:=TRUE; Alternate.Send:=TRUE;', 'Reply.XR AND Other.XR',
                     calls=calls, kind='OEM_CylinderControl').replace('9: Permit:=FALSE;', '9: Bus.Auto_V:=TRUE;')
        report = self.inspect(xml)
        self.assertEqual((report['duty']['kind'],report['duty']['level']), ('动作','暂定'))
        self.assertEqual(len(report['port_candidates']), 2)
        self.no_drive(xml)
        for bad in (xml.replace('Other.XR','Other.XV'),xml.replace('Alternate.Send:=TRUE;', ''),
                    xml.replace('Bus.Auto_V:=TRUE;', ''),xml.replace('CL_Out=>Other','CL_Out=>Reply')):
            self.assertNotIn('port_candidates',self.inspect(bad))

    def test_missing_io_mapping_is_diagnosed_without_promoting_an_unverified_action(self):
        self.source.write_text(mapped(output=False), encoding='utf8')
        report = write_index(self.source,self.root)['program_analysis']
        self.assertIn('unresolved_device_coverage', report['diagnostics'])
        self.assertTrue(any(i['reason']=='missing_io_direction_pair'
                            for i in report['controller_evidence']['issues']))
        self.assertEqual(report['quality']['command_exits'],0)
        self.assertEqual(report['quality']['bound_instances'],0)
        self.assertTrue(report['quality']['provisional_flow_exits'])

    def test_joint_command_coverage_preserves_independent_enables_in_wording(self):
        code = """CASE Phase OF
            1: Phase:=8;
            8: IF Present THEN Alpha(Axis:=Bag,Execute:=TRUE); END_IF;
               IF Spare THEN Beta(Axis:=Box,Execute:=TRUE); END_IF;
               IF Present OR Spare THEN Phase:=9; END_IF;
            9: Phase:=1; END_CASE;"""
        drives = declaration('Alpha','MC_MoveAbsolute') + declaration('Beta','MC_MoveAbsolute')
        xml = project(code).replace('</globalVars>',drives+'</globalVars>')
        row = self.inspect(xml)
        self.assertTrue(row['command_required_on_exit'])
        self.assertEqual(row['duty']['level'], '源码逻辑')
        self.assertEqual(row['reading']['rule'], 'conditional_command')
        self.assertEqual(len(row['reading']['commands']), 2)
        always_one = self.inspect(xml.replace('IF Present THEN Alpha', 'IF TRUE THEN Alpha'))
        self.assertNotEqual((always_one.get('reading') or {}).get('rule'), 'conditional_command')
        with_bypass = self.inspect(xml.replace('OR Spare THEN', 'OR Spare OR Escape THEN'))
        self.assertEqual(with_bypass['duty']['level'], '暂定')
        self.assertTrue(with_bypass['command_facts']['activation_cases']['possible_without_command'])

    def test_comparison_detects_missing_actuator_even_when_kind_is_unchanged(self):
        self.source.write_text(servo(), encoding='utf8')
        before = write_index(self.source, self.root)['program_analysis']
        after = deepcopy(before)
        key, = [k for k,r in after['exits'].items() if r['start']==8]
        row = after['exits'][key]
        row['commands'].clear()
        result = compare_reports(before, after)
        self.assertEqual(result['changed'][key], ['commands'])
        self.assertFalse(result['equivalent'])
        with self.assertRaises(ValueError):
            compare_reports(before, after, ['A=Same','B=Same'])

    def test_explicit_renames_only_realign_a_unique_write_site(self):
        self.source.write_text(servo(), encoding='utf8')
        before = write_index(self.source, self.root)['program_analysis']
        after = deepcopy(before)
        key, = [k for k,r in after['exits'].items() if r['start']==8]
        row = after['exits'].pop(key)
        row['commands'][0]['target'] = row['commands'][0]['target'].replace('.Run[','.Start[')
        after['exits']['new-id'] = row
        self.assertFalse(compare_reports(before, after)['equivalent'])
        self.assertTrue(compare_reports(before, after, ['Run=Start'])['equivalent'])
        after['exits']['second-id'] = deepcopy(row)
        self.assertFalse(compare_reports(before, after, ['Run=Start'])['equivalent'])

    def test_cache_roundtrip_retains_task_order_and_observed_ids(self):
        self.source.write_text(servo(), encoding='utf8')
        data = write_index(self.source,self.root)
        doc = json.loads((self.root/'program_analysis.json').read_bytes())
        item, = [e for e in doc['exits'].values() if e['start']==8]
        self.assertEqual(item['tasks'][0]['period_ms'],4)
        self.assertEqual(item['commands'][0]['proof'][0]['task'][0]['task'],'Fast')
        order, = item['commands'][0]['dispatch_order']
        self.assertEqual(order['relation'], 'independent_tasks')
        self.assertIsNone(order['min_task_boundaries'])
        self.assertIsNone(order['return_min_task_boundaries'])
        self.assertFalse(order['fresh_feedback_proven'])
        self.assertEqual(set(doc['exits']),set(data['phase_coverage']))
        (self.root/'program_analysis.json').unlink()
        write_index(self.source,self.root,self.root/'source_branch_index.json')
        self.assertEqual(doc,json.loads((self.root/'program_analysis.json').read_bytes()))

    def test_arithmetic_step_is_one_operation_in_st_and_ld(self):
        stcode = 'CASE Phase OF 1:Phase:=8; 8:Phase:=Phase+1; 9:Phase:=1; END_CASE;'
        self.assertEqual(self.inspect(project(stcode))['duty']['kind'],'其它')
        nodes = (network(50,'')+operand(1,'Phase')+operand(2,'8')+compare(3,1,2)+operand(4,'1')+
                 write_block(5,3,[1,4],'Phase','ADD'))
        def as_ld(extra):
            return project('').replace(program('Cell',st('')),program('Cell',ladder(nodes+extra)))
        self.assertEqual(self.inspect(as_ld(''))['reading']['rule'],'cursor_advance')
        side = ('<coil localId="7" storage="set"><connectionPointIn><connection refLocalId="5" '
                'formalParameter="ENO"/></connectionPointIn><variable>Spare</variable></coil>')
        self.assertNotEqual(self.inspect(as_ld(side)).get('reading',{}).get('rule'),'cursor_advance')
        self.assertNotEqual(self.inspect(project(stcode.replace('Phase+1;', 'Phase+1; Spare:=TRUE;')))
                            .get('reading',{}).get('rule'),'cursor_advance')


class ControlFlowTests(unittest.TestCase):
    def test_nested_exit_continue_negative_step_and_case(self):
        code = '''FOR u:=3 TO 1 BY -1 DO
                    IF u=2 THEN CONTINUE; END_IF;
                    FOR v:=1 TO 3 DO
                        IF v>=2 THEN EXIT; END_IF;
                        Unit[u](A:=X[u+v]);
                    END_FOR;
                  END_FOR;
                  CASE Mode OF 0: Start(); 1: Stop(); ELSE ClearAll(); END_CASE;'''
        ops = Lowering().read(code,13)
        self.assertEqual([x.target for x in ops],['Unit[3]','Unit[1]','Start','Stop','ClearAll'])
        self.assertEqual(ops[0].ports()['a'][1],'X[4]')
        self.assertEqual(ops[2].guard.text(),'Mode=0')
        self.assertGreater(ops[-1].line,13)

    def test_unknown_or_oversized_loops_fail_closed(self):
        for code in ['FOR j:=0 TO 65535 DO Unit[j](); END_FOR;', 'FOR j:=0 TO N DO Unit[j](); END_FOR;',
                     'WHILE Ready DO Unit(); END_WHILE;', 'FOR j:=0 TO 1 DO Unit[j]();']:
            lower = Lowering()
            self.assertFalse(lower.read(code,1))
            self.assertTrue(lower.issues)

    def test_induction_counter_cannot_capture_formal_or_qualified_member(self):
        loop = 'FOR j:=1 TO 2 DO Item[j](j:=A[j], Result=>B.j); END_FOR;'
        first, second = Lowering().read(loop,1)
        self.assertEqual(first.ports(), {'j':(':=','A[1]'), 'result':('=>','B.j')})
        self.assertEqual(second.target, 'Item[2]')
        changed = Lowering()
        self.assertFalse(changed.read(loop.replace('DO Item', 'DO j:=1; Item'),1))
        self.assertEqual(changed.issues[0][1], 'induction_modified')

    def test_witness_is_independent_of_operand_order(self):
        flag = [source_condition('Select')]
        left = local_cases(source_condition('Ready OR Permit'), flag)
        right = local_cases(source_condition('Permit OR Ready'), flag)
        self.assertEqual(left, right)
        self.assertEqual(left['witnesses'][0]['values'], {'Select':0, 'Permit':0, 'Ready':1})

    def test_local_counterexample_and_bounded_fallback(self):
        terms = [source_condition('A<>0'),source_condition('B<>0')]
        info = local_cases(source_condition('(B=0 AND X) OR ((A=0 OR X) AND Y)'),terms)
        self.assertEqual(info['status'],'local_only')
        self.assertTrue(info['possible_without_command'])
        self.assertEqual([e['active'] for e in info['witnesses']],[[],[0],[0,1],[1]])
        self.assertFalse(local_cases(source_condition('A<>0 OR B<>0'),terms)['possible_without_command'])
        self.assertEqual(local_cases(source_condition('C>4'),terms)['status'],'unsupported_predicate')
        self.assertEqual(local_cases(source_condition('TRUE'),terms,1)['status'],'case_budget')
