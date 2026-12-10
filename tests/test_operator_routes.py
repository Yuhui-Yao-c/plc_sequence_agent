import csv
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tests import reported_workbook
from openpyxl import load_workbook

from plc_trace.analysis.step_duty import DUTY_SCHEMA
from plc_trace.analysis.wait_steps import WaitIndex
from plc_trace.cli import main
from plc_trace.output.time_breakdown import _row_duty
from plc_trace.trace.branch_report import production_writes
from tests.test_sampled_source_paths import block, element, incoming, operand, outgoing, rung, variable
from tests.test_step_phases import TYPE
from tests.test_wait_steps import project


def contact(name, before, after, attrs=''):
    return element('Contact', f'operand="{name}" {attrs}', incoming(before) + outgoing(after))


def native(body, declarations=()):
    symbols = ''.join(variable(n, t) for n, t in [('Cursor', 'INT'), *declarations])
    return ('<Project xmlns="www.iec.ch/public/TC65SC65BWG7TF10" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
            + '<GlobalVars>' + symbols + '</GlobalVars><Program name="Cell"><BodyContent name="Cycle">'
            + body + '</BodyContent></Program></Project>').replace('><', '>\n<')


def production_xml(button='PanelButton', feedback='Travel.Done', other='', end=91):
    code = (f'CASE Phase OF 73: (* 等待原料 *) IF {button} THEN Phase:={end}; ELSE Travel(Execute:=TRUE, Position:=6); '
            f'IF {feedback} THEN Phase:=91; END_IF; END_IF; {other} 91: Phase:=73; END_CASE;')
    xml = project(code, extra=[('PanelButton','BOOL'),('PhotoSwitch','BOOL')])
    return xml.replace('</globalVars>', TYPE % 'Travel'+'</globalVars>')


class OperatorRouteTests(unittest.TestCase):
    def step(self, xml, cursor='cursor'):
        with TemporaryDirectory() as folder:
            source = Path(folder) / 'line.xml'
            source.write_text(xml, encoding='utf-8')
            return WaitIndex(source).analyze(cursor, 73).report

    def test_mode_dispatch_needs_a_complementary_operator_start_only(self):
        definitions = [('PanelMode','BOOL'), ('PanelStart','BOOL'), ('InputReady','BOOL')]
        def choice(confirm='PanelStart', polarity='true', edge='', write='', extra=False):
            nodes = (contact('PanelMode',4,5) + contact(confirm,5,6,edge)
                     + contact('PanelMode',4,7,f'negated="{polarity}"') + write)
            if extra:
                nodes += element('Contact', 'operand="InputReady"', incoming(6,7)+outgoing(9))
            return self.step(native(rung(3,73,91,nodes,(9,) if extra else (6,7)),definitions))['exits'][0]
        for edge in ('', 'edge="rising"'):
            result = choice(edge=edge)
            self.assertEqual(result['duty']['kind'], '其它')
            self.assertEqual(result['reading']['rule'], 'mode_dispatch')
            self.assertNotIn('incomplete_guard', result['review_reasons'])
        for result in (choice('InputReady'), choice(polarity='false'), choice(edge='edge="falling"'),
                       choice(extra=True), choice(write=element('Coil','operand="PanelStart"',incoming(4)))):
            self.assertNotEqual(result.get('reading', {}).get('rule'), 'mode_dispatch')

    def test_timer_must_be_this_calls_required_completion(self):
        def timer(pt='DwellSetting', active=4, outlet=(9,), typ='_STIMER'):
            nodes = operand('DelayData',7)+operand(pt,8)+block('Timer',[('In',[active]),('PT',[8])],[('',9)],
                inout='<InOutVariables><InOutVariable parameterName="TimerDat">'+incoming(7)+'</InOutVariable></InOutVariables>')
            if active == 1:
                nodes += block('=', [('EN',[9]),('In1',[2]),('In2',[3])], [('',13)])
                outlet = (13,)
            report = self.step(native(rung(8,91,73)+rung(9,73,91,nodes,outlet),[('DelayData',typ),('DwellSetting','UINT')]))
            return next(iter(report['exits']), {})
        for setting in ('DwellSetting','12'):
            fact = timer(setting)
            self.assertEqual(fact['reading']['rule'], 'timer_completion')
            self.assertEqual(fact['duty']['kind'], '等待')
            self.assertFalse(fact['guard_complete'])
        for args in (dict(pt='0'), dict(active=1), dict(outlet=(9,4)), dict(typ='UINT')):
            self.assertNotEqual(timer(**args).get('reading', {}).get('rule'), 'timer_completion')

    def test_record_transfer_binds_the_write_and_its_later_contact(self):
        def handoff(field='Buffer.Active', latch='set', before_read=True, enabled=4):
            copy = (operand('Supply',5)+block('MOVE',[('EN',[4]),('In',[5])],[('Out',6)])
                    +element('DataSink','identifier="Buffer"',incoming(6)))
            clear = block('Clear',[('EN',[4])],[('ENO',7)], inout='<InOutVariables><InOutVariable parameterName="InOut">'
                          +incoming(5)+'</InOutVariable></InOutVariables>')
            coil = element('Coil',f'operand="{field}" latch="{latch}"',incoming(enabled))
            read = contact('Buffer.Active',4,10)
            nodes = copy+clear+contact('Permission',4,11)+(coil+read if before_read else read+coil)
            return self.step(native(rung(5,73,91,nodes,(10,)),[('Supply','Record'),('Buffer','Record'),
                       ('Spare','Record'),('Permission','BOOL')]))['exits'][0]
        fact = handoff()
        self.assertEqual((fact['reading']['rule'],fact['duty']['kind'],fact['duty']['level']),
                         ('data_handoff','等待','工时口径'))
        self.assertLess(fact['reading']['assignment']['source_line'], min(fact['reading']['read_lines']))
        for result in (handoff('Spare.Active'),handoff(latch='reset'),handoff(before_read=False),handoff(enabled=11)):
            self.assertNotEqual(result.get('reading', {}).get('rule'), 'data_handoff')

    def test_production_accounting_is_independent_of_the_selected_visit(self):
        def machine(*args, **kw):
            return self.step(production_xml(*args, **kw), 'phase')
        step = machine()
        route = step['production_route']
        kinds = {e['id']: e for e in step['exits']}
        step['exit_kinds'] = kinds
        group = route['normal'], route['bypass']
        self.assertEqual([kinds[i]['duty']['kind'] for i in group], ['动作','其它'])
        origin = dict(routes=[dict(hops=[list(group)])])
        outcome = dict(candidates=group, origin=origin)
        self.assertEqual(production_writes(route, outcome, group, 91), group)
        for bad in (dict(unresolved=['x']), dict(origin=dict(origin, entry_writers=['x'])),
                    dict(origin=dict(routes=[dict(hops=[[group[0]], [group[1]]])]))):
            self.assertFalse(production_writes(route, dict(outcome, **bad), group, 91))
        pair = {'开始标签':'Phase=73', '结束标签':'Phase=91', '同端点工序写点':'、'.join(group)}
        src = {'phase=73':step}
        self.assertEqual((_row_duty(pair,src).kind,_row_duty(pair,src).level), ('动作','工时口径'))
        self.assertEqual(_row_duty(dict(pair, 采样归属分支=group[1]),src).kind,'其它')
        self.assertEqual(_row_duty(dict(pair, 结束标签='Phase=92'),src).level,'待核')
        for invalid in (machine('PhotoSwitch'),machine(feedback='Travel.Done AND Permit'),
                        machine(other='PanelButton:=FALSE;'),machine(end=65)):
            self.assertNotIn('production_route',invalid)

    def test_workbook_uses_a_sampled_bypass_only_for_a_fully_supported_interval(self):
        for levels, expected in [([1,1,1,1], '其它'), ([0,0,0,0], '动作'), ([1,1,1,0], '动作')]:
            with self.subTest(levels=levels), TemporaryDirectory() as td:
                folder = Path(td)
                src, data, out = folder/'cell.xml', folder/'20260515090000_00001.csv', folder/'out'
                src.write_text(production_xml(), encoding='utf-8')
                base = 1700000000000000000
                data.write_text(f'TraceType,Continuous\nSampleTimingType,interval\nStartRawTime,{base}\n'
                    + 'Index,RawTime,Phase:INT,PanelButton:BOOL,Travel.Done:BOOL\n'
                    + ''.join(f'{i},{base+10**7*i},{s},{v},1\n'
                              for i,(s,v) in enumerate(zip((91,73,73,91),levels))))
                args = ['plc_cli.py','trace','--source',str(src),'--trace',str(data),'--out',str(out)]
                with patch('sys.argv',args), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    main()
                with (out/'过程/trace_branch_observations.csv').open(encoding='utf-8-sig') as f:
                    record, = [r for r in csv.DictReader(f) if r['开始标签']=='Phase=73']
                self.assertEqual(bool(record['采样归属分支']), levels[2]==levels[3])
                book = load_workbook(reported_workbook(out),read_only=True)
                try:
                    row, = [r for r in book.active.values if r[8:10]==('Phase=73','Phase=91')]
                    self.assertEqual((row[3],row[6]),(expected,20))
                    if expected=='其它':
                        self.assertIn('旁路',row[4])
                finally:
                    book.close()

    def test_common_duty_survives_an_uncertain_first_write(self):
        fact = dict(kind='其它', level='源码逻辑', basis='同类出口')
        step = dict(fact_schema=DUTY_SCHEMA, duty=fact, exit_kinds={'a':dict(duty=fact),'b':dict(duty=fact)})
        pair = {'开始标签':'Cursor=73','同端点候选分支':'a','端点唯一源码写点':'a'}
        self.assertEqual(_row_duty(pair,{'cursor=73':step}).level, '源码逻辑')
        self.assertEqual(_row_duty(dict(pair,其他写入来源='别处写入'),{'cursor=73':step}).level, '暂定')
        step['exit_kinds']['b'] = dict(duty=dict(fact, level='暂定'))
        self.assertEqual(_row_duty(pair,{'cursor=73':step}).level, '暂定')
