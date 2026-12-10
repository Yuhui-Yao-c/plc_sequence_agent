"""Cross-vendor naming tests. Scope, call binding and evidence always outrank word similarity."""
import json
from pathlib import Path
import tempfile
import unittest

from plc_trace.description.condition_language import validate_names
from plc_trace.description.dispatch_annotations import annotated_description
from plc_trace.description.named_wording import name_description, naming_evidence
from plc_trace.description.trace_description_context import SCHEMA, validate_context_result
from plc_trace.description.variable_names import VariableNames
from plc_trace.source.extract_variable_docs import extract
from plc_trace.source.variable_terms import TERMS_FILE


def array(name, bounds, value, label=''):
    low, high = bounds
    return f"""<variable name="{name}"><type><array>
        <dimension lower="{low}" upper="{high}"/><baseType><BOOL/></baseType></array></type>
        <documentation>{label}</documentation>
        <addData><Attribute Name="ElemComment" Value="{value}"/></addData></variable>"""


def member(name, typ, label=''):
    return f"""<variable name="{name}"><type><derived name="{typ}"/></type>
        <documentation>{label}</documentation></variable>"""


def sysmac(name, labels, title=''):
    elements = ''.join(f'<ElementComment element="{k}"><Text>{v}</Text></ElementComment>' for k,v in labels)
    return f"""<Variable name="{name}"><Type><TypeName>ARRAY[0..40] OF Channel</TypeName></Type>
        <Documentation>{title}</Documentation><AddData>{elements}</AddData></Variable>"""


class NamingTests(unittest.TestCase):
    def index(self, xml):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            source = out/'input.xml'
            source.write_text('<project xmlns="test">' + xml + '</project>', encoding='utf-8')
            extract(str(source), out/'old.json', terms_path=out/TERMS_FILE)
            self.ledger = json.loads((out/TERMS_FILE).read_bytes())
            self.old = json.loads((out/'old.json').read_bytes())
            return VariableNames.load(out)

    def test_element_runs_nested_fields_and_nonzero_lower_bound(self):
        names = self.index('<globalVars>' + array('IO',(8,11),'(移栽轴$288$29[Flag([2()])]),2(),(夹具)') + '</globalVars>')
        self.assertEqual(names.resolve('io[8]')[1]['label'], '移栽轴')
        self.assertEqual(names.resolve('IO[11]')[1]['label'], '夹具')
        for key in ('IO[7]','IO[9]','IO[12]','IO[ptr]','IO[8].Other','IO[8,1]'):
            self.assertIsNone(names.resolve(key)[1])

    def test_invalid_element_list_never_shifts_names(self):
        for raw in ('(电机)', '2(电机),', '1000000000(电机)', '0(),(电机)', '(),(电机'):
            with self.subTest(raw=raw):
                names = self.index('<globalVars>' + array('M',(1,2),raw) + '</globalVars>')
                self.assertIsNone(names.resolve('M[1]')[1])
                self.assertEqual(self.ledger['issues'][0]['source'], 'ElemComment')

    def test_sparse_group_and_disagreement(self):
        group = (r'&lt;GrpComment_zh-cn&gt;状态&lt;Sub/&gt;{k:["[[3,6]]"],t:"0",'
                 r's:[1,"回读"\r\n ,1,"相机许可"]}&lt;/GrpComment_zh-cn&gt;')
        names = self.index('<globalVars>' + array('bits',(3,6),'(),(接通),2()',group) + '</globalVars>')
        self.assertIsNone(names.resolve('bits[4]')[1])
        self.assertIn('冲突', names.conflicts[('bits[4]', '')])
        self.assertEqual(names.resolve('bits[6]')[1]['label'], '相机许可')
        self.assertEqual(names.resolve('bits[5]')[1]['source'], '数组总注释')
        names = self.index('<globalVars>' + array('bits',(3,5),'3()',group) + '</globalVars>')
        self.assertEqual(names.resolve('bits[4]')[1]['source'], '数组总注释')
        self.assertEqual(self.ledger['issues'][0]['source'], 'GrpComment')

    def test_local_shadow_struct_and_duplicate_global(self):
        a = member('Z1','Servo','进料升降')
        b = member('Z1','Servo','出料升降')
        names = self.index(f'<dataType name="Left"><baseType><struct>{a}</struct></baseType></dataType>'
                           f'<dataType name="Right"><baseType><struct>{b}</struct></baseType></dataType>'
                           '<globalVars>'+member('Run','Left')+a+'</globalVars>'
                           '<globalVars>'+a+'</globalVars>'
                           '<pou name="Unload"><interface><localVars>'+member('Run','Right')+'</localVars></interface></pou>')
        self.assertEqual(names.resolve('Run.Z1','Cell::Load')[1]['label'], '进料升降')
        self.assertEqual(names.resolve('Run.Z1','Cell::Unload')[1]['label'], '出料升降')
        self.assertIsNone(names.resolve('Run.Z1')[1])
        self.assertIsNone(names.resolve('Z1')[1])
        self.assertIsNone(names.resolve('Run.Z1.X')[1])

    def test_sysmac_element_more_specific_than_shared_type(self):
        names = self.index('<DataTypeDecl name="Channel"><UserDefinedTypeSpec><Member name="Ready">'
                           '<Documentation>就绪位</Documentation><Type><TypeName>BOOL</TypeName></Type>'
                           '</Member></UserDefinedTypeSpec></DataTypeDecl><GlobalVars>'
                           + sysmac('Task', [('[6].Ready','上料许可')]) + '</GlobalVars>')
        self.assertEqual(names.resolve('Task[6].Ready')[1]['label'], '上料许可')
        self.assertEqual(names.resolve('Task[7].Ready')[1]['label'], '就绪位')
        self.assertNotIn('Ready', self.old['all'])

    def test_untrusted_identifiers_only_supply_hints(self):
        names = self.index('<globalVars>' + member('ArmAxis2','AxisFB')+member('ArmAxis8','AxisFB','焊接升降轴')
                           +member('ArmAxis4','OtherFB','另一类型')+member('RobotReady','BOOL')+'</globalVars>')
        self.assertEqual(names.hint('XXXXAxis')['related'], ['轴'])
        hint = names.hint('ArmAxis2')
        self.assertEqual([k['member'] for k in hint['similar']], ['ArmAxis8'])
        self.assertNotIn('焊接', str(hint))
        self.assertIsNone(names.resolve('ArmAxis2')[1])
        self.assertIn('标量', names.hint('RobotReady')['role'])
        self.assertIsNone(names.hint('ArmAxis[dynamic]'))

    def test_binding_not_instance_index(self):
        names = self.index('<globalVars>'+array('Cmd',(5,6),'(移载Z轴),(输送X轴)')
                           +array('Reply',(5,6),'(移载Z轴),(压合X轴)')+'</globalVars>')
        drive = dict(binding=dict(instance='PLC.Motion[1]', inputs='Cmd[5]', outputs='Reply[5]'),
                     request='Cmd[5].Move[0]', feedback='Reply[5].At[0]')
        term, _ = names.drive(drive)
        self.assertEqual(term['label'],'移载Z轴')
        self.assertIn('Cmd[5]',term['source'])
        self.assertEqual(term['symbol'],'PLC.Motion[1]')
        drive['binding']['outputs'] = 'Reply[6]'
        drive['feedback'] = 'Reply[6].At[0]'
        self.assertEqual(names.drive(drive), (None,None))

    def test_terminal_mapping_uses_title_and_requires_shared_instance(self):
        names = self.index('<globalVars>' + array('Tools',(1,2),'(错误轴名),(另一轴名)','夹持模块')+'</globalVars>')
        drive = dict(binding=dict(instance='Motion[5]',inputs='Req[20]',outputs='Rep[20]'),
                     request='Req[20].Start',feedback='Rep[20].Done',
                     proof=[dict(method='mapped_pair',terminal_paths=['Tools[1].Open','Tools[1].Feedback'])])
        self.assertEqual(names.drive(drive)[0]['label'],'夹持模块（通道1）')
        drive['proof'][0]['terminal_paths'][1] = 'Tools[2].Feedback'
        self.assertIsNone(names.drive(drive)[0])

    def test_direction_requires_consistent_io_on_same_arm(self):
        body = member('Tool','Valve','夹具 伸出X123 缩回X124 伸出Y222 缩回Y223')
        code = 'Tool.In.Sensor_V := X124; //X124夹具缩回\nY223 := Tool.Out.YV; //Y223夹具缩回'
        drive = dict(binding=dict(instance='ValveCtrl',inputs='Tool.In',outputs='Tool.Out',family='valve'),
                     request='Tool.In.Auto_V',feedback='Tool.Out.XV',operation='执行V向指令',proof=[{'method':'contract'}])
        for source, expected in ((code,True),(code.replace('Y223夹具缩回','Y223夹具伸出'),False),
                                 (code.replace(':= X124',' := X123'),False),(code+'\n'+code,False),
                                 ('(*\n'+code+'\n*)',False),(code.replace('Out.YV','Out.YR'),False)):
            with self.subTest(code=source):
                names = self.index(f'<globalVars>{body}</globalVars><STCode>{source}</STCode>')
                name, direction = names.drive(drive)
                self.assertEqual(name['label'],'夹具')
                self.assertEqual(direction and direction['label'], '缩回' if expected else None)

    def test_branch_polarity_and_unparsed_terms(self):
        names = self.index('<GlobalVars>'+sysmac('Bus',[('[8].Ok','工位A允许取料'),('[9].Ok','工位B允许取料')])+'</GlobalVars>')
        for pred, expected in [('NOT (Bus[8].Ok) OR NOT (Bus[9].Ok)','至少一侧未给出'),
                               ('Bus[8].Ok AND Bus[9].Ok','两侧均给出'),
                               ('Bus[8].Ok AND NOT (Bus[9].Ok)','且')]:
            info = dict(dispatch_annotation=dict(mode='condition',heading='分流',predicates=[pred]))
            original = annotated_description(info)
            name_description(info, names, None)
            self.assertIn(expected, annotated_description(info))
            self.assertEqual(info['named_wording']['original'],original)
            self.assertIn('Bus[9].Ok',naming_evidence(info['named_wording']))
        info = {'description':'原注 Bus[8].Ok = FALSE'}
        name_description(info,names,None)
        self.assertNotIn('named_wording',info)

    def test_edge_not_level(self):
        names = self.index('<GlobalVars>'+sysmac('Sel',[],'分步模式')+sysmac('Start',[],'启动按钮')+'</GlobalVars>')
        for condition, expected in [('Start[5]','接通'),('@condition(rising(Start[5]))','上升沿'),('falling(Start[5])','原句')]:
            info = dict(description='原句',outlet_reading=dict(rule='mode_dispatch',selector='Sel[5]',trigger='Start[5]',
                                                         direct='NOT (Sel[5])',condition=condition))
            name_description(info,names,None)
            self.assertIn(expected,annotated_description(info))

    def test_verified_label_only_for_same_tag_and_evidence_version(self):
        mapping = dict(symbol='Req[5]',text='电机12到位',source='ElemComment',lines=[99])
        term = dict(category='exact_mapping',local=False,id='t',data=mapping)
        ctx = dict(schema=SCHEMA,basis='current',required_actions=[],evidence=[
            dict(id='obs',local=True,category='source_step',data={'from':8}),term],
            step_semantics=dict(release_ref='r',complete=True,condition='NOT (Req[5])'))
        action = dict(release_ref='r',names={'Req[5]':'电机12到位'})
        result = dict(ok=True,basis='current',actions=[action],kind='条件判断',reasoning='核对信号')
        ok,issue = validate_context_result(result,ctx)
        self.assertFalse(issue)
        self.assertIn('t', ok['refs'])
        self.assertIn('未置位', ok['desc'])
        self.assertTrue(validate_names({'Req[5]':'电机12到位'}, {'Req[5]'}))
        action['names']['Req[5]'] = '电机13到位'
        self.assertIsNone(validate_context_result(result,ctx)[0])
        action['names']['Req[5]'] = '电机12到位'
        ctx['name_hints'] = [term['data']]
        ctx['evidence'].pop()
        self.assertIsNone(validate_context_result(result,ctx)[0])
        result['basis'] = 'old'
        self.assertIsNone(validate_context_result(result,ctx)[0])
