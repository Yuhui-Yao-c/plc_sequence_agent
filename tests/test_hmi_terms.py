"""Optional HMI naming at the real CLI, scope, polarity, branch and phase boundaries."""
from contextlib import redirect_stdout, redirect_stderr
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import shutil
import struct
import sys
import tempfile
from unittest import TestCase, skipUnless
from unittest.mock import patch

from tests import reported_workbook
from openpyxl import load_workbook
from plc_trace.cli import main
from plc_trace.description.hmi_delivery import attach_context, describe
from plc_trace.description.hmi_terms import TermResolver, conflicting_annotation, guard_wording, prepare
from plc_trace.runtime.workflow import fingerprint
from plc_trace.source.hmi_index import BINDINGS, INDEX, SCHEMA, selected_input, validate_index
from plc_trace.trace.branch_report import EVIDENCE_FILE
from plc_trace.trace.phase_replay import PLAN_FILE
from tests.test_plcopen_trace_control import operand, compare, contact, move, network, ladder, program


def compiled_panel():
    """A synthetic window, two independent bound addresses, two states and tag index zero."""
    word = lambda n: struct.pack('<H', n)
    dword = lambda n: struct.pack('<I', n)
    symbols = [b'Application.Gates.Release', b'Application.Gates.IoFlags[3]']
    tag = bytes([7]) + bytes(4) + dword(len(symbols))
    for symbol in symbols:
        tag += word(len(symbol)) + symbol + dword(17) + bytes(5)
    control = bytearray(101)
    control[:4] = b'TS' + word(99)
    control[15:26] = struct.pack('<BHII',7,6,0,17)
    second = control.copy()
    second[18:22] = dword(1)
    window = b'WI' + struct.pack('<4H',12,320,240,2) + bytes(10) + control + second
    handle = b'HA' + bytes([4]) + word(2)
    for label in ('手动', '自动'):
        text = label.encode()
        handle += bytes(14) + word(len(text)) + bytes(5) + text + bytes(1)
    return (b'MT8000SeriesWINAME' + word(1) + word(12) + '操作'.encode().ljust(60, b'\0')
            + b'LABE_LIB' + word(0) + b'ENHANCEDTAGS_L32TAG_DATA' + word(1) + b'TG' + dword(len(tag)) + tag
            + b'WINDOW' + dword(len(window)) + word(1) + window + b'HANDLE' + word(1) + handle)


def fixture(folder):
    folder.mkdir(exist_ok=True, parents=True)
    source, trace, panel = folder/'PLC.xml', folder/'capture.csv', folder/'project'
    gvl = '<globalVars name="Gates"><variable name="Release"><type><BOOL/></type></variable></globalVars>'
    gvl = gvl.replace('</globalVars>', '<variable name="IoFlags"><type><array><dimension lower="0" upper="5"/>'
                      '<baseType><BOOL/></baseType></array></type></variable></globalVars>')
    nodes = (network(100,'10：确认放行') + operand(1,'Cell.Phase[4]') + operand(2,'10') + compare(3,1,2)
             + contact(4,[3],'Release') + operand(5,'20') + move(6,4,5,'Cell.Phase[4]'))
    source.write_text('<project>' + gvl + program('Demo', ladder(nodes)) + '</project>', encoding='utf-8')
    trace.write_text('TraceType,Continuous\nSampleTimingType,interval\nStartRawTime,1700000000000000000\n'
                     'Index,RawTime,Cell.Phase[4]:INT\n0,1700000000000000000,10\n1,1700000000012000000,20\n', encoding='utf-8')
    panel.write_bytes(compiled_panel())
    return source, trace, panel


class HmiTermsTests(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.plc, self.trace, self.raw = fixture(self.root/'input')
        self.use = dict(role='direct',window=12,control=0,offset=79,title='操作',
                        states=[dict(value=0,text='手动',offset=112),dict(value=1,text='自动',offset=147)])
        self.index = dict(schema=SCHEMA, adapter='test/1',project_sha256='0'*64,plc_sha256=fingerprint(self.plc),connections=[
            dict(id='7',tags=[dict(symbol='Application.Gates.Release',offset=9,uses=[self.use])])])

    def resolve(self, idx=None, native=False):
        return TermResolver(idx or self.index,self.plc,fingerprint(self.plc),not native)

    def cli(self, out, *opts):
        argv=['plc_cli.py','trace','--source',str(self.plc),'--trace',str(self.trace),'--out',str(out),*map(str,opts)]
        with patch.object(sys,'argv',argv), redirect_stdout(StringIO()),redirect_stderr(StringIO()):
            main()

    def test_polarity_conditions_and_absent_state(self):
        r=self.resolve()
        wording,refs=guard_wording('Step=10 AND (NOT Release OR Signal)', 'Demo',r,'Step')
        self.assertIn('“手动”或Signal置位',wording)
        self.assertEqual({ref['state']['value'] for ref in refs},{0})
        self.assertFalse(guard_wording('Release OR @wired_output(unknown#7)','Demo',r)[1])
        self.use['states']=self.use['states'][:1]
        self.assertFalse(guard_wording('Release','Demo',self.resolve())[1])
        self.assertTrue(guard_wording('NOT Release','Demo',self.resolve())[1])

    def test_conflicting_heading_does_not_override_the_required_state(self):
        info=dict(description='10：确认手动模式',site=dict(program='Demo',guard='Release AND Step=10'))
        conflict=conflicting_annotation(info,self.resolve())
        self.assertEqual((conflict['value'],conflict['screen']),(1,'自动'))
        self.assertEqual(describe('确认手动模式',dict(annotation_conflict=conflict,text='放行条件含“自动”')),'放行条件含“自动”')
        info['site']['guard']='Release OR Step=10'
        self.assertIsNone(conflicting_annotation(info,self.resolve()))

    def test_edge_and_unsupported_display_fields(self):
        for s in self.use['states']:
            s['text']='放行按钮'
        text,proof=guard_wording('@condition(Release @wired_output(falling#5))','Demo',self.resolve())
        self.assertIn('放行按钮”信号由1变为0',text)
        self.assertEqual(proof[0]['control'],0)
        for role in ('auxiliary','shared','lamp','event','condition','combo','pointList'):
            self.use['role']=role
            self.assertFalse(guard_wording('Release','Demo',self.resolve())[1],role)

    def test_ambiguous_or_foreign_paths_and_scope(self):
        idx=deepcopy(self.index)
        idx['connections'].append({**deepcopy(idx['connections'][0]),'id':'8'})
        self.assertIsNone(self.resolve(idx).lookup('Release','Demo'))
        self.use['states'].append(dict(value=0,text='暂停',offset=222))
        self.assertIsNone(self.resolve().lookup('Release','Demo'))
        self.use['states'].pop()
        r=self.resolve()
        for s in ('Other.Release','Release[0]','Release[i]','Gates2.Release'):
            self.assertIsNone(r.lookup(s,'Demo'))
        self.assertIsNotNone(r.lookup('Gates.Release','Demo'))
        self.plc.write_text(self.plc.read_text().replace('<body>', '<interface><localVars><variable name="Release"><type><BOOL/></type></variable></localVars></interface><body>'))
        self.index['plc_sha256'] = fingerprint(self.plc)
        self.assertIsNone(self.resolve().lookup('Release','Demo'))
        self.assertIsNotNone(self.resolve().lookup('Gates.Release','Demo'))

    def test_translate_existing_branch_qualifier_once(self):
        old='Mode=0或Mode=2'
        note=dict(text='放行条件含双夹爪或夹爪二',outlet_display={'source':old,'text':'双夹爪或夹爪二'})
        self.assertEqual(describe('选择放料分支（附加放行条件为'+old+'）',note),'选择放料分支（附加放行条件为双夹爪或夹爪二）')

    def test_project_identity_needs_more_than_one_common_switch(self):
        self.index.pop('plc_sha256')
        self.assertIsNone(self.resolve().lookup('Release','Demo'))
        self.index['connections'][0]['tags'].append(dict(symbol='Application.Gates.IoFlags[3]',offset=171,uses=[self.use]))
        self.assertIsNotNone(self.resolve().lookup('Release','Demo'))
        self.index['connections'][0]['tags'][-1]['symbol']='Application.Gates.IoFlags[99]'
        self.assertIsNone(self.resolve().lookup('Release','Demo'))

    def test_explicit_mapping_checks_native_project_and_program(self):
        tag=self.index['connections'][0]['tags'][0]
        tag.update(plc_symbol='Task.Flag[2]',scope='Robot',plc_type='BOOL')
        self.index.pop('plc_sha256')
        self.assertIsNone(self.resolve(native=True).lookup('Task.Flag[2]','Robot'))
        self.index['plc_sha256']=fingerprint(self.plc)
        r=self.resolve(native=True)
        self.assertIsNotNone(r.lookup('Task.Flag[2]','Robot'))
        self.assertIsNone(r.lookup('Task.Flag[3]','Robot'))
        self.assertIsNone(r.lookup('Task.Flag[2]','Arm'))
        self.index['plc_sha256']='1'*64
        self.assertIsNone(self.resolve(native=True).lookup('Task.Flag[2]','Robot'))

    def test_bindings_are_specific_to_siblings_and_phases(self):
        run=self.root/'run'
        run.mkdir()
        index=self.root/'index.json'
        index.write_text(json.dumps(self.index))
        site=dict(program='Demo',scope='Demo',source_line=33,guard='Step=10 AND Release')
        data={'A':{'site':site},'B':{'site':{**site,'guard':'Step=10 AND AnotherSignal'}}}
        (run/EVIDENCE_FILE).write_text(json.dumps({'branches':data}))
        plan=dict(source=site,done='LocalDone',after='Release',phases=[
            dict(id='A/action',role='action',kind='动作'),dict(id='A/after',role='after',kind='等待')])
        (run/PLAN_FILE).write_text(json.dumps({'branches':{'A':plan}}))
        prepare(('index',index),self.plc,run,fingerprint(self.plc),True)
        records=json.loads((run/BINDINGS).read_text())['records']
        self.assertEqual(set(records),{'A','A/after'})
        branches={'A':dict(description_context={'basis':'original'}),'B':dict(description_context={'basis':'other'})}
        attach_context(run,branches)
        self.assertIn('hmi_terms',branches['A']['description_context'])
        self.assertEqual(branches['B']['description_context'],{'basis':'other'})
        self.assertNotEqual(branches['A']['basis'],'original')

    @skipUnless(shutil.which('node'),'raw MT8000 input uses Node.js')
    def test_real_entry_raw_and_reused_index_are_equivalent(self):
        raw_run=self.root/'raw'
        with patch.object(sys,'argv',['plc_cli.py',str(self.plc),str(self.trace),str(self.raw),'-t','-output',str(raw_run)]), redirect_stdout(StringIO()),redirect_stderr(StringIO()):
            main()
        raw_run,=raw_run.iterdir()
        self.assertEqual(json.loads((raw_run/'过程'/'workflow_status.json').read_text())['hmi']['branches'],1)
        info=json.loads((raw_run/'过程'/BINDINGS).read_text())['records']
        note,=info.values()
        self.assertIn('自动',note['text'])
        state=note['evidence'][0]['state']
        self.assertTrue(self.raw.read_bytes()[state['offset']:].startswith('自动'.encode()))
        imported=self.root/'imported'
        with patch('plc_trace.source.hmi_index.shutil.which',return_value=None):
            self.cli(imported,'--hmi-index',raw_run/'过程'/INDEX)
            self.cli(imported,'--hmi-index',raw_run/'过程'/INDEX,'--resume')
        self.assertTrue(json.loads((imported/'过程'/'workflow_status.json').read_text())['preparation_reused'])
        self.assertEqual((raw_run/'过程'/BINDINGS).read_bytes(),(imported/'过程'/BINDINGS).read_bytes())
        baseline=self.root/'base'
        with patch('plc_trace.source.hmi_index.subprocess.run',side_effect=AssertionError('decoder invoked')):
            self.cli(baseline)
        self.assertFalse((baseline/'过程'/INDEX).exists())
        for name in ('trace_step_kinds.json','trace_step_phases.json','trace_branch_events.csv','trace_segments.csv'):
            self.assertEqual((baseline/'过程'/name).read_bytes(),(raw_run/'过程'/name).read_bytes())
        for run,has_hmi in ((raw_run,True),(imported,True),(baseline,False)):
            book=load_workbook(reported_workbook(run),read_only=True)
            text=' '.join(str(cell) for row in book['时序拆解'].values for cell in row if cell is not None)
            book.close()
            self.assertEqual('+HMI' in text,has_hmi)
        broken=json.loads((raw_run/'过程'/INDEX).read_text());broken['project_sha256']='2'*64
        index=self.root/'changed.json';index.write_text(json.dumps(broken))
        with self.assertRaisesRegex(SystemExit,'无法续跑'):
            self.cli(imported,'--hmi-index',index,'--resume')

    def test_b_result_keeps_local_evidence_and_uses_verified_screen_wording(self):
        self.plc.write_text(self.plc.read_text().replace('10：确认放行',''))
        self.index['plc_sha256']=fingerprint(self.plc)
        index=self.root/'terms.json'
        index.write_text(json.dumps(self.index))
        out=self.root/'with_b'
        self.cli(out,'--hmi-index',index)
        file,=(out/'过程'/'batches_desc').glob('*.input.json')
        batch=json.loads(file.read_text())
        row=next(r for r in batch['rows'] if r['id'].startswith('BR'))
        ctx=row['context']
        fact=next(e for e in ctx['evidence'] if e['category']=='step_condition' and e['local'])
        clause=dict(source_ref=fact['id'],evidence_refs=[fact['id']],subject_symbol='Release',
                    subject='放行信号',action='是否置位',condition_use='check')
        result=dict(ok=True,kind='判断',reasoning='本写点以正触点核对放行信号。',basis=row['basis'],actions=[clause])
        from plc_trace.description.trace_description_context import validate_context_result
        self.assertIsNotNone(validate_context_result(result,ctx)[0])
        self.assertIsNone(validate_context_result({**result,'actions':[{**clause,'source_ref':'hmi_terms'}]},ctx)[0])
        file.with_name(file.name.replace('input.json','result.json')).write_text(json.dumps(
            dict(run_id=batch['run_id'],batch_id=batch['batch_id'],descs={row['id']:result})))
        self.cli(out,'--hmi-index',index,'--resume')
        import csv
        with (out/'过程'/'action_desc_final.csv').open(encoding='utf-8-sig',newline='') as stream:
            record=next(r for r in csv.DictReader(stream) if r['分支ID']==row['id'])
        self.assertIn('自动',record['动作描述'])
        self.assertEqual(record['描述来源'],'B档(上下文推断)+HMI')

    def test_invalid_index_and_ambiguous_compiled_directory(self):
        del self.index['connections'][0]['tags'][0]['uses'][0]['offset']
        with self.assertRaisesRegex(ValueError, 'control'):
            validate_index(self.index)
        (self.root/'A.exob').touch()
        (self.root/'B.exob').touch()
        with self.assertRaisesRegex(ValueError,'唯一'):
            selected_input(self.root,None)
