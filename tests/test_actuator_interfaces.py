"""PLCopen indirect actuator commands, checked without trace or business comments."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from plc_trace.analysis.wait_steps import WaitIndex
from tests.test_plcopen_trace_control import compare, contact, ladder, move, network, operand, port
from tests.test_wait_steps import PRODUCER, project, st


def declaration(name, kind):
    return f'<variable name="{name}"><type><derived name="{kind}"/></type></variable>'


def sample(request='Bus.Location_Auto[2]:=TRUE;', ready='Reply.PosDone[2]', *,
           calls='Unit(Axis_In:=Bus, Axis_Out=>Reply);', kind='OEM_AxisControl', definitions='', peers=''):
    control = f'CASE Phase OF 1: Phase:=8; 8: {request} IF {ready} THEN Phase:=9; END_IF; 9: Permit:=FALSE; Phase:=1; END_CASE;'
    storage = (declaration('Bus','CommandRecord') + declaration('Reply','StatusRecord') +
               declaration('Other','StatusRecord') + declaration('Alternate','CommandRecord'))
    devices = declaration('Unit',kind) + declaration('Twin',kind)
    xml = project(control, peers).replace('</globalVars>', storage + '</globalVars>')
    service = ('<pou name="Devices" pouType="program"><interface><localVars>' + devices
               + '</localVars></interface>' + st(calls) + '</pou>')
    return xml.replace('</project>', service + definitions + '</project>')


def wrapper(body, kind='Parcel'):
    return ('<pou name="' + kind + '" pouType="functionBlock"><interface><inputVars>' +
            declaration('Wants','Bag') + '</inputVars><outputVars>' + declaration('Gives','Flags') +
            '</outputVars></interface>' + body + '</pou>')


def transparent():
    return wrapper(ladder(operand(1,'Wants.Green') +
        '<block localId="2" typeName="MC_MoveAbsolute" instanceName="Travel"><inputVariables>' +
        port('Execute',1) + '</inputVariables><outputVariables><variable formalParameter="Done">'
        '<connectionPointOut><expression>Gives.Blue</expression></connectionPointOut></variable>'
        '</outputVariables></block>'))


class ActuatorInterfaceTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'controls.xml'

    def inspect(self, xml):
        self.path.write_text(xml, encoding='utf-8')
        index = WaitIndex(self.path)
        exit_, = index.analyze(*index.targets(['Phase=8'])[0]).exits
        return exit_.report

    def test_indirect_motion_and_parallel_valves_use_separate_return_banks(self):
        calls = 'Unit(CL_In:=Bus, CL_Out=>Reply); Twin(CL_In:=Alternate, CL_Out=>Other);'
        xml = sample('Bus.Auto_R:=TRUE; Alternate.Auto_V:=TRUE;', 'Reply.XR AND Other.XV',
                     calls=calls, kind='OEM_CylinderControl')
        report = self.inspect(xml)
        reading = report['reading']
        self.assertEqual(report['duty']['kind'], '动作')
        self.assertEqual(report['duty']['level'], '源码逻辑')
        self.assertEqual(set(reading['done']), {'Reply.XR', 'Other.XV'})
        self.assertEqual({d['binding']['instance'] for d in reading['drives']}, {'Devices.Unit', 'Devices.Twin'})
        self.assertEqual(len(report['phase_plan']['commands']), 2)
        rewritten = self.inspect(xml.replace('Bus.Auto_R:=', '(* 等待报警 *) Bus.Auto_R:='))
        self.assertEqual(rewritten['duty']['kind'], report['duty']['kind'])
        self.assertEqual(rewritten['reading']['done'], reading['done'])

    def test_point_specific_commands_and_peer_wait_split_without_trace(self):
        report = self.inspect(sample(ready='Reply.PosDone[2] AND Permit', peers=PRODUCER))
        plan = report['phase_plan']
        self.assertEqual([p['kind'] for p in plan['phases']], ['动作', '等待'])
        self.assertEqual(plan['commands'][0]['feedback'], 'Reply.PosDone[2]')
        for ready in ('Reply.PosDone[3]', 'Other.PosDone[2]', 'Reply.PosDone[2] OR Permit'):
            with self.subTest(ready=ready):
                report = self.inspect(sample(ready=ready))
                self.assertFalse(report['reading'].get('done'))
                self.assertFalse((report.get('phase_plan') or {}).get('phases'))

    def test_already_complete_and_conditional_sibling(self):
        report = self.inspect(sample(request='IF NOT Reply.PosDone[2] THEN Bus.Location_Auto[2]:=TRUE; END_IF;'))
        drive, = report['reading']['drives']
        self.assertTrue(drive['when_incomplete'])
        self.assertIn('未到位时', report['reading']['text'])
        report = self.inspect(sample(request='IF NOT Present THEN Bus.Location_Auto[2]:=TRUE; END_IF;',
                                     ready='Present AND Reply.PosDone[2]'))
        self.assertFalse(any(e.get('drive') for e in report['compatible_effects']))

    def test_parameter_index_identifies_the_request_without_claiming_a_fixed_done(self):
        result = self.inspect(sample('Bus.Location_Auto[Settings.Point]:=TRUE;', 'Reply.PosDone[2]'))
        drive, = result['reading']['drives']
        self.assertEqual(result['duty']['kind'], '动作')
        self.assertIn('Settings.Point', drive['operation'])
        self.assertEqual(drive['feedback'], '')
        self.assertFalse((result.get('phase_plan') or {}).get('phases'))

    def test_combined_clamp_requires_both_directional_output_paths(self):
        wires = {'Clamp_Auto_R':'OpeningMovement','Clamp_Auto_V':'ActionInitiation',
                 'Press_Auto_R':'Output1','Press_Auto_V':'Output0'}
        code = ''.join(f'IF In.{req} AND Permit THEN Out.{dest}:=1; END_IF;' for req,dest in wires.items())
        code += 'Out.Clamp_XR:=In.OpenSignal=1; Out.Clamp_XV:=In.ClampingSignal=1;'
        def model(code):
            return ('<pou name="Package" pouType="functionBlock"><interface><inOutVars>' + declaration('In','Bag') +
                    declaration('Out','Flags') + '</inOutVars></interface>' + st(code) + '</pou>')
        args = dict(request='Bus.Clamp_Auto_V:=TRUE;', ready='Reply.Clamp_XV', kind='Package', calls='Unit(In:=Bus, Out:=Reply);')
        result = self.inspect(sample(**args, definitions=model(code)))
        self.assertEqual(result['reading']['done'], ['Reply.Clamp_XV'])
        for dead in (code.replace('Out.Output1:=1','Out.Output1:=0'), 'IF FALSE THEN '+code+' END_IF;'):
            result = self.inspect(sample(**args, definitions=model(dead)))
            self.assertFalse(any(e.get('drive') for e in result['compatible_effects']))

    def test_bus_word_requires_matching_request_acknowledgement_and_actual_ports(self):
        interface = ('<pou name="Remote" pouType="functionBlock"><interface><inputVars>' +
                     declaration('In','Bag') + declaration('EIP_Input','Bytes') + '</inputVars><outputVars>' +
                     declaration('Out','Flags') + declaration('EIP_Output','Bytes') + '</outputVars></interface>')
        tx = 'FOR k:=0 TO 20 DO IF In.ToPos[k] AND Safe THEN EIP_Output[4]:=INT_TO_BYTE(k+1); END_IF; END_FOR;'
        rx = 'FOR j:=0 TO 20 DO Out.PosDone[j]:=EIP_Input[4]=INT_TO_BYTE(j+1); END_FOR;'
        calls = 'Unit(In:=Bus, Out=>Reply, EIP_Input:=NetworkRx, EIP_Output=>NetworkTx);'
        for program, call, expected in ((tx+rx,calls,True),(tx+rx.replace('j+1','j+2'),calls,False),
                                      ('IF FALSE THEN '+tx+' END_IF;'+rx,calls,False),
                                      (tx+rx,calls.replace(', EIP_Output=>NetworkTx',''),False)):
            report = self.inspect(sample('Bus.ToPos[5]:=TRUE;', 'Reply.PosDone[5]', calls=call, kind='Remote',
                                         definitions=interface+st(program)+'</pou>'))
            self.assertEqual(any(e.get('drive') for e in report['compatible_effects']), expected)
            if expected:
                drive, = report['reading']['drives']
                self.assertEqual((drive['binding']['bus_output'], drive['feedback']), ('NetworkTx','Reply.PosDone[5]'))

    def test_no_command_from_clear_parameters_disabled_or_ambiguous_owners(self):
        for args in (dict(request='Bus.Location_Auto[2]:=FALSE;'), dict(request='Bus.Speed:=TRUE;'),
                     dict(request='Unbound[Peer].Location_Auto[2]:=TRUE;'), dict(kind='OEM_AxisControlMonitor'),
                     dict(calls='(* Unit(Axis_In:=Bus, Axis_Out=>Reply); *)'),
                     dict(calls='Unit(Enable:=FALSE, Axis_In:=Bus, Axis_Out=>Reply);'),
                     dict(calls='IF FALSE THEN Unit(Axis_In:=Bus, Axis_Out=>Reply); END_IF;'),
                     dict(calls='Unit(Axis_In=>Bus, Axis_Out=>Reply);'),
                     dict(calls='RETURN; Unit(Axis_In:=Bus, Axis_Out=>Reply);'),
                     dict(calls='Unit(Axis_In:=Bus, Axis_Out=>Reply); Twin(Axis_In:=Alternate, Axis_Out=>Reply);'),
                     dict(calls='Unit(Axis_In:=Bus, Axis_Out=>Reply); Unit(Axis_In:=Alternate, Axis_Out=>Other);')):
            with self.subTest(args=args):
                report = self.inspect(sample(**args))
                self.assertFalse(any(e.get('drive') for e in report['compatible_effects']))

    def test_local_shadowed_abi_must_actually_use_command_and_write_feedback(self):
        formals = ('<pou name="OEM_AxisControl" pouType="functionBlock"><interface><inOutVars>' +
                   declaration('Axis_In','Bag') + declaration('Axis_Out','Flags') + '</inOutVars></interface>')
        inert = st('(* Axis_In.Location_Auto[2] Axis_Out.PosDone[2]:=TRUE; *) Status:=TRUE;')
        report = self.inspect(sample(definitions=formals + inert + '</pou>'))
        self.assertFalse(any(e.get('drive') for e in report['compatible_effects']))
        read_only = st('IF Axis_In.Location_Auto[2] THEN Busy:=TRUE; END_IF;')
        report = self.inspect(sample(definitions=formals + read_only + '</pou>'))
        self.assertEqual(report['reading']['drives'][0]['feedback'], '')

    def test_transparent_standard_fb_has_no_device_or_port_name_dependency(self):
        args = dict(request='Bus.Green:=TRUE;', ready='Reply.Blue', kind='Parcel',
                    calls='Unit(Wants:=Bus, Gives=>Reply);')
        definition = transparent()
        report = self.inspect(sample(**args, definitions=definition))
        drive, = report['reading']['drives']
        self.assertEqual((drive['binding']['type'], drive['request'], drive['feedback']), ('Parcel','Bus.Green','Reply.Blue'))
        self.assertGreater(drive['binding']['definition_line'], 0)
        negated = definition.replace('formalParameter="Execute"', 'formalParameter="Execute" negated="true"')
        self.assertFalse(any(e.get('drive') for e in self.inspect(sample(**args, definitions=negated))['compatible_effects']))

    def test_same_timer_pin_can_gate_both_request_and_exit_without_measuring_either(self):
        base = network(90, '') + operand(1,'Phase') + operand(2,'8') + compare(3,1,2) + operand(4,'T#150ms')
        def timer(node, instance):
            return (f'<block localId="{node}" typeName="TON" instanceName="{instance}"><inputVariables>'
                    + port('EN',0) + port('IN',3) + port('PT',4) + '</inputVariables>'
                    '<outputVariables><variable formalParameter="Q"/></outputVariables></block>')
        def feedback(node, timer_node, negated):
            return (f'<contact localId="{node}" negated="{negated}"><connectionPointIn>'
                    f'<connection refLocalId="{timer_node}" formalParameter="Q"/></connectionPointIn>'
                    '<variable>Reply.PosDone[2]</variable></contact>')
        for source, expected in ((5, True), (6, False)):
            nodes = (base + timer(5,'Hold') + timer(6,'OtherHold') + feedback(7,source,'true') +
                     '<coil localId="8" storage="set"><connectionPointIn><connection refLocalId="7"/>'
                     '</connectionPointIn><variable>Bus.Location_Auto[2]</variable></coil>'
                     + feedback(9,5,'false') + operand(10,'9') + move(11,9,10,'Phase'))
            xml = sample()
            begin = xml.index('<body>')
            end = xml.index('</body>', begin) + len('</body>')
            report = self.inspect(xml[:begin] + ladder(nodes) + xml[end:])
            self.assertEqual(any(e.get('drive') for e in report['compatible_effects']), expected)
            if expected:
                self.assertEqual(report['duty']['level'], '源码逻辑')
                self.assertIn('定时放行（预置 T#150ms）后，未到位时', report['reading']['text'])

    def test_wired_call_and_inline_execute_respect_their_enable(self):
        external = ('<block localId="4" typeName="OEM_AxisControl" instanceName="Unit"><inputVariables>' +
                    port('EN',3) + port('Axis_In',1) + '</inputVariables><outputVariables>'
                    '<variable formalParameter="Axis_Out"><connectionPointOut><expression>Reply</expression>'
                    '</connectionPointOut></variable></outputVariables></block>')
        embedded = ('<block localId="4" typeName="Execute"><inputVariables>' + port('EN',3) +
                    '</inputVariables><addData><data><STCode>Unit(Axis_In:=Bus, Axis_Out=>Reply);'
                    '</STCode></data></addData></block>')
        for node in (external, embedded):
            with self.subTest(node=node[:45]):
                body = ladder(operand(1,'Bus') + contact(3,[0],'Present') + node)
                xml = sample(calls='Marker:=TRUE;').replace(st('Marker:=TRUE;'),body)
                report = self.inspect(xml)
                drive, = report['reading']['drives']
                self.assertEqual((drive['feedback'], drive['binding']['enable']), ('Reply.PosDone[2]', 'Present'))
