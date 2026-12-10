import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from plc_trace.analysis.wait_steps import WaitIndex
from tests.test_plcopen_trace_control import compare, ladder, move, network, operand, program
from tests.test_sampled_source_paths import block, element, incoming, operand as source, outgoing, rung, variable
from tests import test_structural_releases
from tests.test_wait_steps import project


class CursorAdvanceTests(unittest.TestCase):
    def inspect(self, xml, selector):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'cell.xml'
            path.write_text(xml, encoding='utf-8')
            index = WaitIndex(path)
            key, = index.targets([selector])
            return index.analyze(*key).report

    def assert_advance(self, report, target):
        self.assertEqual((report['classification'], report['duty']['kind'], report['duty']['level']),
                         ('transition', '其它', '源码逻辑'))
        exit_, = report['exits']
        self.assertEqual((exit_['reading']['rule'], exit_['reading']['write']), ('cursor_advance', target))
        self.assertFalse(exit_['duty']['review'])
        return exit_['reading']

    def assert_not_advance(self, report):
        self.assertNotIn('cursor_advance', [e.get('reading', {}).get('rule') for e in report['exits']])

    def test_case_with_or_without_a_common_outer_enable(self):
        body = 'CASE Phase OF 13: (* 13-等待相机拍照完成 *) Phase:=INT#47; 47: Phase:=13; END_CASE;'
        for code, shared in [(body, False), ('IF Spare THEN '+body+' END_IF;', True)]:
            reading = self.assert_advance(self.inspect(project(code), 'Phase=13'), 47)
            self.assertEqual(bool(reading.get('shared_selector_write')), shared)
            self.assertEqual(reading['operating_enable'], 'Spare' if shared else 'TRUE')

    def test_case_checks_secondary_work_and_all_exits(self):
        for operation in ('Spare:=Present;', 'Ping();', 'IF Permit THEN Phase:=67; END_IF;',
                          'IF Permit THEN Phase:=Peer; END_IF;', 'IF Permit THEN Phase:=13; END_IF;'):
            with self.subTest(operation=operation):
                code = 'CASE Phase OF 13: '+operation+' Phase:=47; 47: Phase:=13; END_CASE;'
                self.assert_not_advance(self.inspect(project(code), 'Phase=13'))

    def test_guarded_work_in_a_separate_program_counts(self):
        cursor = 'CASE Phase OF 13: Phase:=47; 47: Phase:=13; END_CASE;'
        for work in ('Spare:=Present;', 'Ping();', 'Peer:=42;', 'FOR I:=0 TO 2 DO Ping(); END_FOR;'):
            with self.subTest(work=work):
                self.assert_not_advance(self.inspect(project(cursor, f'IF Phase=13 THEN {work} END_IF;'), 'Phase=13'))
        self.assert_advance(self.inspect(project(cursor, 'IF Phase=47 THEN Spare:=TRUE; END_IF;'), 'Phase=13'), 47)
        for reader in ('Spare:=Phase=13;', 'Drive(Execute:=13=Phase);'):
            self.assert_not_advance(self.inspect(project(cursor, reader), 'Phase=13'))
        self.assert_advance(self.inspect(project(cursor, 'Spare:=TRUE; (* Drive(Execute:=Phase=13) *)'), 'Phase=13'), 47)

    def test_same_contact_after_the_selector_is_still_a_release(self):
        body = ('CASE Phase OF 13: IF Permit THEN Phase:=47; END_IF; '
                '47: IF Permit THEN Phase:=13; END_IF; END_CASE;')
        self.assert_not_advance(self.inspect(project(body), 'Phase=13'))

    @staticmethod
    def sysmac(start, end, middle=''):
        prefix = element('Contact', 'operand="AutoCycle"', incoming(1) + outgoing(40))
        select = '<InputVariable parameterName="EN">'
        return rung(start, start, end, middle).replace(select+incoming(1), select+incoming(40)).replace(
            source('Cursor', 2), prefix+source('Cursor', 2))

    def test_sysmac_side_branch_and_other_network_copy(self):
        first, next_ = self.sysmac(13, 47), self.sysmac(47, 13)
        symbols = variable('Cursor', 'INT') + variable('AutoCycle', 'BOOL')
        def read(body):
            return self.inspect(test_structural_releases.StructuralReleaseTests.native_program(body, symbols), 'Cursor=13')
        self.assert_advance(read(first+next_), 47)
        self.assert_not_advance(read(self.sysmac(13, 47, element('Coil', 'operand="Out"', incoming(4)))+next_))
        copy = (source('SourceRecord', 16) + block('MOVE', [('EN', [4]), ('In', [16])], [('Out', 17)])
                + element('DataSink', 'identifier="DestinationRecord"', incoming(17)))
        separate = self.sysmac(13, 47).split(source(47, 28))[0] + copy + '</Rung>'
        self.assert_not_advance(read(first+next_+separate))

    def test_plcopen_ladder_tracks_step_selected_coil_in_another_network(self):
        select = operand(1, 'Phase')+operand(2, 'INT#13')+compare(3, 1, 2)
        body = network(40, '13-等待') + select + operand(4, '47') + move(5, 3, 4, 'Phase')
        def read(more):
            xml = project('').replace(program('Cell', '<body><ST><![CDATA[]]></ST></body>'),
                                      program('Cell', ladder(body+more)))
            return self.inspect(xml, 'Phase=13')
        self.assert_advance(read(''), 47)
        sibling = (network(41, '输出') + operand(11, 'Phase') + operand(12, '13') + compare(13, 11, 12)
                   + '<coil localId="14"><connectionPointIn><connection refLocalId="13"/></connectionPointIn>'
                   + '<variable>Spare</variable></coil>')
        self.assert_not_advance(read(sibling))

    def test_partial_logger_limits_only_literal_predicate_copies(self):
        select = operand(1, 'Phase') + operand(2, 'INT#13') + compare(3, 1, 2)
        advance = network(40, '13') + select + operand(4, '47') + move(5, 3, 4, 'Phase')
        def read(code):
            xml = project('', code + ' FOR i:=0 TO 5 DO a[i]:=i; END_FOR;')
            return self.inspect(xml.replace('<body><ST><![CDATA[]]></ST></body>', ladder(advance)), 'Phase=13')
        self.assert_advance(read('Spare:=Phase=UINT#47; Present:=NOT (Phase=47);'), 47)
        for code in ('Spare:=Phase=13;', 'Spare:=NOT (Phase=13);', 'Spare:=Phase=Peer;',
                     'IF Phase=13 THEN Ping(); END_IF;', 'Spare:=Phase=47 AND Present;'):
            with self.subTest(code=code):
                self.assert_not_advance(read(code))

    def test_grid_contact_position_and_parallel_coil(self):
        def arg(key, value):
            return {'__type':'PRM', 'Arg':key, 'Var':value}
        def net(start, end, before=True, coil=False):
            cmp = {'__type':'F', 'Name':'EQ', 'In':[arg('IN1','Seq'),arg('IN2',str(start))]}
            run = {'__type':'LD', 'Var':'Enabled'}
            write = {'__type':'F', 'Name':'MOVE', 'In':[arg('IN',str(end))], 'Out':[arg('OUT','Seq')]}
            cells = [run,cmp,write] if before else [cmp,run,write]
            if coil:
                cells.append({'__type':'ST', 'Var':'Output'})
            return {'CLs':[dict(c, X=i, Y=0) for i,c in enumerate(cells)]}
        for before, coil in [(True,False),(False,False),(True,True)]:
            payload = json.dumps([net(13,47,before,coil), net(47,13)])
            result = self.inspect('<smc2><entry type="json" name="Unit"><![CDATA['+payload+']]></entry></smc2>', 'Seq=13')
            if before and not coil:
                self.assert_advance(result,47)
            else:
                self.assert_not_advance(result)
