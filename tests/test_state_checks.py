"""Verify logic explanations without transferring a parallel preset to a step."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from plc_trace.analysis.wait_steps import WaitIndex
from plc_trace.analysis.state_checks import groups
from plc_trace.source.source_expressions import source_condition
from tests.test_handshake_paths import _store
from tests.test_plcopen_trace_control import contact, ladder, operand, port, program
from tests.test_wait_steps import project, st


FORMULA = '''FOR j:=6 TO 7 DO
  IF (Tray[j].Code=3 AND NOT Tray[j].Seen)
      OR (Tray[j].Code<>3 AND (Tray[j].Seen OR Override)) THEN
    Tray[j].Check:=TRUE;
  ELSE
    Tray[j].Check:=FALSE;
  END_IF;
END_FOR;'''


def cell(formula=FORMULA, enable='NOT Spare'):
    xml = project('', extra=[('Override', 'BOOL')]).replace(
        '</globalVars>', '<variable name="Tray"><type><array><dimension lower="1" upper="9"/>'
        '<baseType><derived name="Slot"/></baseType></array></type></variable></globalVars>')
    return xml.replace(program('Cell', st('')), program('Cell', ladder(_group(enable))) +
                       program('Detect', st(formula)))


class StateChecks(unittest.TestCase):
    def test_members_must_be_concrete_and_distinct(self):
        for term in ('R[2].Ok AND R[i].Ok', 'R[2].Ok AND NOT R[4].Ok',
                     'R[2].Ok AND S[3].Ok', 'R[2].Ok AND R[4].Other'):
            self.assertEqual(list(groups(source_condition('Skip OR (' + term + ')'))), [])
        self.assertEqual(len(list(groups(source_condition('Skip OR (R[2].Ok AND R[4].Ok)')))), 1)

    def test_counterexamples_stay_unexplained(self):
        for xml in (cell(FORMULA.replace('j:=6', 'j:=7')), cell(FORMULA.replace('FALSE', 'TRUE')),
                    cell(FORMULA.replace('.Code<>3', '.Code<>8')), cell(enable='Spare')):
            self.assertFalse(self.read(xml).get('reading', {}).get('checks'))

    def read(self, xml):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'sample.xml'
            path.write_text(xml.replace('><', '>\n<'), encoding='utf-8')
            index = WaitIndex(path)
            return index.analyze('phase', 9).exits[0].report

    def test_same_condition_has_both_complementary_assignments(self):
        # A Boolean computed in ST is a consistency check, not by itself
        # evidence of the absence of waiting or a device task.
        body = cell()
        for slot in (6, 7):
            branch = (contact(1, [0], f'Tray[{slot}].Check').replace('<contact ', '<contact negated="true" ')
                      + contact(2, [1], 'Permit') + operand(3, '5') +
                      '<block localId="4" typeName="Watch" instanceName="Timer"><inputVariables>'
                      + port('In', 2) + port('PT', 3)
                      + '</inputVariables><outputVariables><variable formalParameter="Q"/></outputVariables></block>'
                      + _store(5, 4, f'Fault[{slot}]', 'set', 'Q'))
            body = body.replace('</project>', program('Observer'+str(slot), ladder(branch))+'</project>')
        report = self.read(body)
        self.assertIsNone(report['duty']['kind'])
        self.assertEqual(report['duty']['level'], '待核')
        reading = report['reading']
        self.assertEqual(reading['rule'], 'record_consistency')
        self.assertFalse(reading['exclusive_producer_proven'])
        self.assertEqual([c['monitors'][0]['output'] for c in reading['checks']], ['Observer6.Fault[6]', 'Observer7.Fault[7]'])


def _group(enable):
    from tests.test_plcopen_trace_control import compare, move, network
    a = network(101, '核对') + operand(1, 'Phase') + operand(2, '9') + compare(3, 1, 2)
    select = contact(4, [3], 'Spare')
    a += select.replace('<contact ', '<contact negated="true" ') if enable == 'NOT Spare' else select
    a += _store(5, 4, 'Permit', 'set')
    a += contact(6, [3], 'Tray[6].Check') + contact(7, [6], 'Tray[7].Check') + contact(8, [3], 'Spare')
    a += operand(9, '12') + move(10, 7, 9, 'Phase').replace('refLocalId="7"/>', 'refLocalId="7"/><connection refLocalId="8"/>')
    return a
