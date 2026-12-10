"""Names must describe only what the proven instruction and this instance can support."""
import tempfile
from pathlib import Path
import unittest

from plc_trace.description.named_wording import name_description, naming_evidence
from plc_trace.description.variable_names import VariableNames
from plc_trace.source.extract_variable_docs import extract
from plc_trace.source.variable_terms import TERMS_FILE
from tests.test_variable_terms import array, member, sysmac


def index(body):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        path = root / 'unit.xml'
        path.write_text(f'<project xmlns="test">{body}</project>', encoding='utf-8')
        extract(path, root / 'docs.json', terms_path=root / TERMS_FILE)
        return VariableNames.load(root)


def record(name, *members):
    return (f'<dataType name="{name}"><baseType><struct>' + ''.join(members)
            + '</struct></baseType></dataType>')


def reading(rule, text, names, **detail):
    info = dict(description=text, outlet_reading=dict(rule=rule, text=text, **detail))
    name_description(info, names, {})
    return info.get('named_wording', {})


class MechanicalDirectionTests(unittest.TestCase):
    def setUp(self):
        self.drive = dict(binding=dict(family='valve', inputs='Device.In', outputs='Device.Out'),
                          request='Device.In.Auto_R', feedback='Device.Out.XR',
                          operation='执行R向指令', proof=[dict(method='versioned_interface')])
        self.ports = (member('Device', 'Air', '升降气缸 下降X11 上升X12 下降Y11 上升Y12')
                      + ''.join(member(port+str(num), 'BOOL', '升降气缸'+word)
                                for port in ('X', 'Y') for num, word in ((11,'下降'), (12,'上升'))))
        self.wires = """Device.In.Sensor_R := X11; // X11升降气缸缩回
Y11 := Device.Out.YR; // Y11升降气缸缩回
Device.In.Sensor_V := X12; // X12升降气缸伸出
Y12 := Device.Out.YV; // Y12升降气缸伸出"""

    def resolve(self, declarations, wires, **kwargs):
        names = index(f'<globalVars>{declarations}</globalVars><STCode>{wires}</STCode>')
        reasons = []
        _, direction = names.drive(dict(self.drive, **kwargs), reasons)
        return direction, ' '.join(reasons)

    def test_complementary_addresses_prove_role_independently_of_stroke(self):
        direction, issue = self.resolve(self.ports, self.wires)
        self.assertEqual(issue, '')
        self.assertEqual(direction['label'], '下降')
        self.assertIn('缩回', direction['source'])
        self.assertTrue(all(x in str(direction['lines']) for x in ['X11','X12','Y11','Y12']))
        opposite, _ = self.resolve(self.ports, self.wires, request='Device.In.Auto_V',
                                   feedback='Device.Out.XV', operation='执行V向指令')
        self.assertEqual(opposite['label'], '上升')

    def test_mechanical_role_requires_both_pairs_and_matching_feedback(self):
        for code in [self.wires.rsplit('\n',1)[0], self.wires.replace('Y12升降气缸伸出', 'Y12升降气缸缩回'),
                     self.wires.replace('Sensor_V := X12', 'Sensor_V := X11')]:
            self.assertIsNone(self.resolve(self.ports, code)[0])
        self.assertIsNone(self.resolve(self.ports, self.wires, feedback='Device.Out.XV')[0])
        self.assertIsNone(self.resolve(self.ports, self.wires, proof=[])[0])

    def test_shared_and_conditionally_written_output_are_not_unique(self):
        for extra in ['Y11 := Unit2.Out.YR;', 'IF Mode THEN Y11 := FALSE; END_IF;', 'Device.In.Sensor_R := Other;']:
            direction, issue = self.resolve(self.ports, self.wires + '\n' + extra)
            self.assertIsNone(direction)
            self.assertIn('保留端口代号', issue)
        self.assertTrue(self.resolve(self.ports, self.wires + '\n//Y11 := Other;\n(*Y11 := Other;*)')[0])

    def test_stroke_contradiction_or_changed_identity_vetoes_direction(self):
        for old,new in [('升降气缸下降','升降气缸伸出'), ('升降气缸下降','搬运气缸下降'),
                        ('下降X11','下降X13')]:
            result, issue = self.resolve(self.ports.replace(old,new), self.wires)
            self.assertIsNone(result)
            self.assertIn('X11', issue)

    def test_exact_address_with_adjacent_equipment_number(self):
        desc = member('Device','Air','2#滑台 伸出X11 缩回X12 伸出Y11 缩回Y12')
        wire = 'Device.In.Sensor_R := X11; // X112#滑台伸出\nY11 := Device.Out.YR; // Y112#滑台伸出'
        self.assertEqual(self.resolve(desc, wire)[0]['label'], '伸出')
        self.assertIsNone(self.resolve(desc, wire.replace('X112#', 'X113#'))[0])


class CompoundDeviceTests(unittest.TestCase):
    def setUp(self):
        self.xml = (record('Req',member('Clamp_Auto_R','BOOL','电动夹爪松开'),
                           member('Press_Auto_R','BOOL','下压气缸上升'))
                    + record('Reply',member('Clamp_XR','BOOL','夹爪张开到位'),
                             member('OpeningMovement','INT','张开动作'),member('Output1','INT','气缸动作上升'))
                    + record('Actuator',member('In','Req'),member('Out','Reply'))
                    + record('Machine',member('Arm1','Actuator','电动夹爪'),member('Arm2','Actuator','电动夹爪'))
                    + '<globalVars>' + member('Cell','Machine') + member('CmdA','INT','张开动作')
                    + member('CmdB','INT','气缸动作上升') + '</globalVars>'
                    + '<STCode>CmdA := Cell.Arm2.Out.OpeningMovement; //张开动作\n'
                      'CmdB := Cell.Arm2.Out.Output1; //气缸动作上升</STCode>')
        self.drive = dict(binding=dict(family='clamp', inputs='Cell.Arm2.In', outputs='Cell.Arm2.Out',
                                       input_formal='in', output_formal='out', definition_line=30, line=82),
                          request='Cell.Arm2.In.Clamp_Auto_R', feedback='Cell.Arm2.Out.Clamp_XR',
                          operation='发出夹爪R向指令',
                          proof=[dict(method='library_contract', definition_line=30, source_lines=[82])])

    def test_different_commands_on_same_side_have_different_meanings(self):
        names = index(self.xml)
        jaw, release = names.drive(self.drive)
        self.assertEqual(jaw['label'],'电动夹爪（实例2）')
        self.assertEqual(release['label'], '松开')
        press, lift = names.drive(dict(self.drive, request='Cell.Arm2.In.Press_Auto_R',
                                       feedback='', operation='发出压紧机构R向指令'))
        self.assertEqual(press['label'], '下压气缸（实例2）')
        self.assertEqual(lift['label'], '上升')
        self.assertIn('CmdB', lift['source'])

    def test_wrong_instance_missing_proof_or_conflicting_feedback_is_not_accepted(self):
        for old,new in [('Arm2.Out.OpeningMovement','Arm1.Out.OpeningMovement'),
                        ('夹爪张开到位','夹爪夹紧到位'), ('//张开动作','//夹紧动作')]:
            self.assertEqual(index(self.xml.replace(old,new)).drive(self.drive), (None,None))
        names = index(self.xml)
        for change in [dict(proof=[]), dict(feedback='Cell.Arm1.Out.Clamp_XR'),
                       dict(proof=[dict(method='library_contract', definition_line=30, source_lines=[83])])]:
            self.assertEqual(names.drive(dict(self.drive, **change)), (None,None))


class SignalIdentityTests(unittest.TestCase):
    def setUp(self):
        self.table = (record('Channel',member('Ready','BOOL','有料记忆'),member('Stage','INT','加工状态：1：上料 2：热熔'))
                      + '<GlobalVars>' + sysmac('Buffer',[('[1]', '错误的固定槽名')],'载具数据')
                      + array('Select',(0,1),'(上料位ID),(热熔位ID)','载具编号').replace('<BOOL/>','<INT/>')
                      + '</GlobalVars>')

    def test_indirect_field_and_whole_record_remain_dynamic(self):
        names = index(self.table)
        key = 'Buffer[Select[1]]'
        self.assertIsNone(names.resolve(key+'.Ready')[1])
        self.assertEqual(names.operand(key)['label'], '热熔位ID对应的载具数据')
        item = names.operand(key+'.Ready')
        self.assertEqual(item['label'],'热熔位ID对应的有料记忆')
        self.assertIn('未确定运行时下标', item['source'])
        self.assertEqual(names.operand(key+'.Stage')['label'],'热熔位ID对应的加工状态')
        desc = '选择支路（'+key+'.Stage<>1）'
        info = dict(dispatch_annotation=dict(mode='branch',text=desc),
                    branch_semantic=dict(display=key+'.Stage<>1',symbols={key+'.Stage':{}}))
        name_description(info, names, None)
        self.assertIn('加工状态”<>1',info['named_wording']['text'])

    def test_unsafe_indices_conflicting_fields_and_unlabelled_properties_are_not_guessed(self):
        names = index(self.table)
        for tag in ['Buffer[Select[2]].Ready', 'Buffer[Select].Ready', 'Buffer[Select[0]+1].Ready',
                    'Buffer[Select[0]].Absent', 'Buffer[Select[0]].Ready.Other']:
            self.assertIsNone(names.operand(tag))
        self.assertIsNone(index(self.table.replace('<INT/>','<BOOL/>')).operand('Buffer[Select[0]].Ready'))
        specific = self.table.replace('element="[1]"','element="[1].Ready"')
        self.assertIsNone(index(specific).operand('Buffer[Select[1]].Ready'))

    def test_scope_of_writer_is_used_for_both_polarities(self):
        names = index('<GlobalVars>'+sysmac('Links',[('[3].Ok','送料完成'),('[4].Ok','送料完成')])+'</GlobalVars>')
        def writer(num, level):
            return dict(controller=f'Seq[{num}]', guard_complete=True, level=level, source=dict(source_line=800+num))
        first, second = 'Links[3].Ok', 'Links[4].Ok'
        writers = {first: dict(count=2, sites=[writer(70,False),writer(17,True)]),
                   second: dict(count=1, sites=[writer(28,True)])}
        def result(pred):
            info = dict(dispatch_annotation=dict(mode='condition',heading='判断',predicates=[pred]))
            name_description(info,names,dict(writers=writers))
            return info.get('named_wording',{})
        phrase = result(f'NOT ({first}) OR NOT ({second})')
        self.assertIn('未置位或',phrase['text'])
        self.assertIn('步序通道17',phrase['text'])
        self.assertIn('步序通道28',phrase['text'])
        self.assertNotIn('通道70',phrase['text'])
        self.assertIn('817',naming_evidence(phrase))
        self.assertIn('置位且',result(first+' AND '+second)['text'])
        writers[first]['count'] = 3
        writers[second]['sites'].append(writer(33, True))
        writers[second]['count'] = 2
        self.assertFalse(result(first+' AND '+second))

    def test_request_and_response_labels_refer_to_the_correct_writer(self):
        names = index('<globalVars/>')
        high = dict(controller='State[42]',level=True,source=dict(source_line=99))
        low = dict(controller='State[17]',level=False,source=dict(source_line=44))
        for actor,verb in [(high,'置位'),(low,'复位')]:
            event = dict(peer=actor['controller'],level=actor['level'],request=high,response=low)
            name = actor['controller']
            item = reading('same_step_exchange','等待'+name+verb+'请求',names,exchanges=[event])
            self.assertEqual(item['text'],'等待步序通道'+name[6:-1]+verb+'请求')
            self.assertEqual(item['terms'][0]['lines'],[actor['source']['source_line']])
            event['level'] = not actor['level']
            self.assertFalse(reading('same_step_exchange','等待'+name+verb+'请求',names,exchanges=[event]))

    def test_field_alias_is_not_substituted_inside_larger_operands(self):
        names = index(self.table)
        key='Buffer[Select[1]].Ready'
        for outer in [key+'X', 'Other.'+key, 'Group[1 + '+key+' * 2]']:
            info = dict(dispatch_annotation=dict(mode='branch',text=outer),
                        branch_semantic=dict(display=outer,symbols={key:{}}))
            name_description(info,names,None)
            self.assertNotIn('named_wording',info)
