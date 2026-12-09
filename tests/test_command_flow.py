"""Two anonymous LD channels and cross-FB ST copies with independent producers."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from plc_trace.analysis.wait_steps import WaitIndex
from plc_trace.analysis.writer_conditions import writer_conditions
from plc_trace.source.ir.exits import analysis_report
from tests.compare_program_analysis import compare
from tests.test_actuator_interfaces import declaration, sample
from tests.test_interface_inference import PAIR, fixture
from tests.test_plcopen_trace_control import contact, ladder, port, program
from tests.test_wait_steps import declarations, st


def interlocked():
    def coil(node, feeds, path, storage='none'):
        return contact(node, feeds, path).replace('<contact ', f'<coil storage="{storage}" ').replace('</contact>', '</coil>')

    def nc(node, feeds, path):
        return contact(node, feeds, path).replace('<contact ', '<contact negated="true" ')

    def side(n, item, other):
        return (contact(n+1, [0], 'Box.K'+item) + coil(n+2, [n+1], 'C'+item) +
                contact(n+3, [0], 'C'+item) + contact(n+4, [0], 'L'+item) +
                nc(n+5, [n+3, n+4], 'C'+other) + coil(n+6, [n+5], 'L'+item) +
                contact(n+7, [0], 'L'+item) + coil(n+8, [n+7], 'Result.P'+item) +
                coil(n+9, [n+7], 'Box.K'+item, 'reset') +
                contact(n+10, [0], 'Box.F'+item) + coil(n+11, [n+10], 'Result.S'+item) +
                nc(n+12, [n+7], 'Result.S'+item) +
                f'<block typeName="TON" instanceName="T{item}" localId="{n+13}"><inputVariables>' +
                port('IN', n+12) + '</inputVariables><outputVariables>' +
                '<variable formalParameter="Q"/></outputVariables></block>' +
                coil(n+14, [n+13], 'Q'+item).replace(f'refLocalId="{n+13}"', f'refLocalId="{n+13}" formalParameter="Q"'))

    locals_ = declarations([(name, 'BOOL') for name in ('CA','CB','LA','LB')], 'localVars')
    locals_ = locals_.replace('</localVars>', declaration('TA','TON') + declaration('TB','TON') + '</localVars>')
    model = ('<pou name="Q73" pouType="functionBlock"><interface><inOutVars>' +
             declaration('Box','One') + '</inOutVars><outputVars>' + declaration('Result','Two') +
             '</outputVars>' + locals_ + '</interface>' + ladder(side(10,'A','B') + side(30,'B','A')) + '</pou>')
    return sample('Bus.KA:=TRUE;', 'Reply.SA', calls='Unit(Box:=Bus, Result=>Reply);', kind='Q73', definitions=model)


COPIES = '''IF NOT Disable THEN
    D.Unknown:=S.Unknown;
    D.Back:=S.Back;
END_IF;'''


def followed(body=COPIES, calls='Relay(S:=Bus,D:=Fork,Disable:=Escape);'):
    xml = fixture().replace('</globalVars>', declaration('Fork','CommandRecord') +
                            declaration('Status','StatusRecord') + '</globalVars>')
    xml = xml.replace('</localVars>', declaration('Three','Neutral') + declaration('Relay','Link') + '</localVars>')
    xml = xml.replace('Unit(A:=Bus', calls+' Three(A:=Fork,B=>Status); Unit(A:=Bus')
    xml = xml.replace('IF Other.Ready THEN Phase:=1; END_IF;', '''
    IF Other.Ready THEN Phase:=12; END_IF;
    12: Fork.Unknown:=TRUE; IF Status.Home THEN Phase:=13; END_IF;
    13: Fork.Back:=TRUE; IF Status.Ready THEN Phase:=1; END_IF;''')
    model = ('<pou name="Link" pouType="functionBlock"><interface>' +
             declarations([('Disable','BOOL')], 'inputVars') + '<inOutVars>' +
             declaration('S','CommandRecord') + declaration('D','CommandRecord') +
             '</inOutVars></interface>' + st(body) + '</pou>')
    return xml.replace('</project>', model+'</project>')


class FlowTests(unittest.TestCase):
    def index(self, xml):
        with TemporaryDirectory() as tmp, patch('plc_trace.analysis.library_contracts.registry', return_value=[PAIR]):
            file = Path(tmp) / 'program.xml'
            file.write_text(xml, encoding='utf-8')
            return WaitIndex(file)

    def report(self, xml):
        index = self.index(xml)
        exits = {}
        index.delivery_kinds(program_exits=exits)
        return analysis_report(index, exits)

    def test_inactive_set_and_reset_preserve_the_evidence_and_the_command(self):
        off = contact(1, [0], 'TRUE').replace('<contact ', '<contact negated="true" ')
        for storage in ('set', 'reset'):
            with self.subTest(storage=storage):
                coil = contact(2, [1], 'Bus.Unknown').replace(
                    '<contact ', f'<coil storage="{storage}" ').replace('</contact>', '</coil>')
                xml = fixture().replace('</project>', program('Auxiliary', ladder(off + coil)) + '</project>')
                index = self.index(xml)
                proof, = index.actuators.command('Bus.Unknown')['proof']
                excluded, = proof['excluded_accesses']
                self.assertEqual((excluded['reason'], excluded['scope'], excluded['guard']),
                                 ('constant_false_enable', 'Auxiliary', 'FALSE'))
                self.assertFalse(index.command_flow.other.get('bus.unknown'))
                self.assertEqual(index.command_flow.facts['bus.unknown']['excluded_accesses'], [excluded])
                for change in (contact(3, [0], 'Permit') + coil.replace('refLocalId="1"',
                                  'refLocalId="3"/><connection refLocalId="1"'),
                               coil.replace('refLocalId="1"', 'refLocalId="99"'),
                               coil.replace('localId="2"', 'negated="true" localId="2"')):
                    altered = self.index(xml.replace(coil, change))
                    self.assertFalse(altered.actuators.command('Bus.Unknown'))
                    self.assertTrue(altered.command_flow.other['bus.unknown'])

    def test_extra_store_compares_its_own_enable_not_the_step_exit(self):
        for guard, status in (('Phase=9', 'disjoint_conditions'), ('NOT Present', 'possible_overlap'),
                              ('Phase=9 OR Permit', 'possible_overlap'), ('Peer>10', 'unknown')):
            with self.subTest(guard=guard):
                routine = program('Aux', st(f'IF {guard} THEN Bus.Unknown:=FALSE; END_IF;'))
                xml = fixture().replace('</project>', routine + '</project>')
                index = self.index(xml)
                fact = index.command_flow.facts['bus.unknown']
                source, = fact['sequence_writers']
                other, = fact['other_accesses']
                self.assertEqual((source['scope'], other['scope'], other['value']), ('Cell', 'Aux', 'FALSE'))
                comparison, = fact['conditions']['comparisons']
                self.assertEqual(comparison['status'], status)
                if status == 'possible_overlap':
                    self.assertEqual(comparison['witness']['Phase'], 8)
                self.assertFalse(fact['runtime_writer_proven'])
                self.assertFalse(index.actuators.command('Bus.Unknown'))

    def test_unlowered_fragment_only_ignores_proved_reads_and_disjoint_members(self):
        for raw, allowed in (('IF Bus.Unknown AND Permit THEN Spare:=TRUE; END_IF', True),
                             ('Grid[2,Bus.Index]:=TRUE;', True),
                             ('Other[2,Bus.Index]:=TRUE;', False),  # Other is the second witness's output.
                             ('Grid[2,Bus.Index]:=TRUE; Bus.Unknown:=FALSE;', False),
                             ('IF Bus.Unknown THEN Bus:=Alternate; END_IF', False),
                             ('IF Check(Bus.Unknown) THEN Spare:=TRUE; END_IF', False),
                             ('Call(Ptr:=ADR(Bus));', False), ('Grid[2,Bus.Unknown]:=TRUE;', False)):
            with self.subTest(raw=raw):
                extra = program('Aux', st(raw + '\nINVALID;'))
                index = self.index(fixture().replace('</project>', extra + '</project>'))
                self.assertEqual(bool(index.actuators.command('Bus.Unknown')), allowed)
                if allowed and raw.startswith('IF'):
                    self.assertEqual(index.command_flow.excluded['bus.unknown'][0]['reason'], 'predicate_read_only')

    def test_two_step_sites_copy_and_reset_are_separate_and_bounded(self):
        writers = [{'guard': 'Phase=80'}, {'guard': 'Phase=90'}]
        copies = [{'guard': 'NOT Manual'}]
        other = [{'kind': 'reset', 'guard': 'Manual'},
                 {'kind': 'indexed_write', 'guard': 'TRUE'},
                 {'kind': 'set', 'guard': 'FALSE', 'guard_complete': False}]
        info = writer_conditions(writers, copies, other)
        self.assertEqual(info['runtime_order'], 'unverified')
        self.assertEqual(len(info['comparisons']), 9)
        self.assertEqual([c['status'] for c in info['comparisons']],
                         ['possible_overlap'] * 3 + ['unknown'] * 2 + ['possible_overlap'] +
                         ['unknown'] * 2 + ['disjoint_conditions'])
        short = writer_conditions(writers, copies, other, limit=2)
        self.assertEqual(short['unchecked'], 7)
        self.assertEqual(short['comparisons'], info['comparisons'][:2])
        for test in (' AND '.join(f'Flag{i}' for i in range(10)), 'Act[I]', '__source_predicate_0'):
            comparison, = writer_conditions(writers[:1], [{'guard': test}], [])['comparisons']
            self.assertEqual(comparison['status'], 'unknown')

    def test_unknown_ld_type_and_formals_bind_to_opposed_terminals(self):
        for code in (interlocked(), interlocked().replace('KA','Z53').replace('SA','F81')
                     .replace('Q73','U37').replace('Box','Packet').replace('Result','ReplyRecord')):
            row, = [e for e in self.report(code)['exits'].values() if e['start'] == 8]
            self.assertEqual(row['duty']['kind'], '动作')
            cmd, = row['commands']
            proof, = cmd['proof']
            self.assertEqual(proof['method'], 'ld_interlocked_outputs')
            self.assertEqual(proof['terminal_paths'], ['Reply.PA','Reply.PB'])
            self.assertEqual(cmd['feedback'], 'Reply.SA' if 'KA' in code else 'Reply.F81')
            self.assertFalse(row['timed_inputs'])

    def test_rename_reorders_keys_but_cannot_change_a_witness_value(self):
        before = self.report(interlocked())
        row, = [e for e in before['exits'].values() if e['start'] == 8]
        row['activation_cases'] = dict(status='local_only', witnesses=[
            dict(active=[0], values={'Box.Z':1, 'Box.B':0})])
        after = deepcopy(before)
        changed, = [e for e in after['exits'].values() if e['start'] == 8]
        values = changed['activation_cases']['witnesses'][0]['values']
        values['Box.A'] = values.pop('Box.Z')
        self.assertTrue(compare(before, after, ['Z=A'])['equivalent'])
        values['Box.A'] = 0
        self.assertEqual(compare(before, after, ['Z=A'])['counts'], {'cases':1})

    def test_missing_or_ambiguous_link_never_supplies_a_device(self):
        for a,b in [('negated="true" localId="15"', 'negated="false" localId="15"'),
                    ('<variable>LA</variable>', '<variable>Elsewhere</variable>'),
                    ('storage="reset" localId="19"', 'storage="set" localId="19"'),
                    ('Result.SB','Result.SA'), ('Result.PB','Result.PA'),
                    ('typeName="TON"', 'typeName="Counter"'), ('formalParameter="Q"', 'formalParameter="ET"'),
                    ('Box.FA','LA'), ('Box.FB','Result.SB'),
                    ('Result=>Reply','Result:=Reply'), ('Result=>Reply','Result=>Bus'),
                    ('Result=>Reply','Result=>Bus.Part'),
                    ('Box:=Bus','Box:=Bus[i]'), ('<variable>Box.KA</variable>', '<variable>Spare</variable>')]:
            with self.subTest(b=b):
                self.assertIn(a, interlocked())
                self.assertFalse(self.index(interlocked().replace(a,b)).actuators.command('Bus.KA'))

    def test_copy_is_a_role_witness_never_a_second_action_or_completion(self):
        report = self.report(followed(calls='IF Present THEN Relay(S:=Bus,D:=Fork,Disable:=Escape); END_IF;'))
        row, = [e for e in report['exits'].values() if e['start'] == 12]
        command, = row['commands']
        proof, = command['proof']
        self.assertEqual(proof['copy_chain'], ['Devices.Unit','Devices.Three'])
        self.assertEqual(proof['bidirectional_instances'], 2)
        self.assertFalse(proof['runtime_writer_proven'])
        self.assertFalse(command['feedback'])
        self.assertFalse(row['completion_contracts'])
        flow, = row['command_flow']
        self.assertEqual(flow['status'], 'direct_and_copy')
        copy, = flow['incoming']
        self.assertEqual(set(copy['selectors']), {'Escape','Present'})
        self.assertIn('NOT (Escape)', copy['guard'])
        self.assertEqual(copy['source'], 'bus.unknown')
        self.assertIn('shared_command_input', row['evidence'])
        self.assertEqual(report['quality']['command_transfers'], 2)
        source, = [e for e in report['exits'].values() if e['start'] == 8]
        self.assertEqual(len(source['commands']), 1)
        self.assertEqual(source['command_flow'][0]['outgoing'], [copy])
        changed = deepcopy(report)
        next(e for e in changed['exits'].values() if e['start'] == 12)['command_flow'][0]['incoming'][0]['guard'] = 'TRUE'
        self.assertNotEqual(compare(report, changed), compare(report, report))

    def test_direct_copies_need_one_guard_and_two_distinct_clean_witnesses(self):
        both = 'Fork.Unknown:=Bus.Unknown; Fork.Back:=Bus.Back;'
        clean = self.index(followed(calls=both))
        self.assertEqual(len(clean.actuators.inferred_members), 3)
        self.assertEqual(clean.command_flow.facts['fork.back']['incoming'][0]['method'], 'st_assignment')
        for calls in (both.split(';')[0]+';', both.replace('Bus.Back','Alternate.Back'),
                      both.replace('Fork.Back:=Bus.Back;', 'IF Present THEN Fork.Back:=Bus.Back; END_IF;'),
                      both + ' Fork.Unknown:=FALSE;', both + ' Bus.Unknown:=Fork.Unknown; Bus.Back:=Fork.Back;',
                      both + ' Bit:=ADR(Fork);', both + ' Fork.Unknown:=Alternate.Unknown;'):
            with self.subTest(calls=calls):
                self.assertFalse(self.index(followed(calls=calls)).actuators.command('Fork.Unknown'))
        self.assertFalse(self.index(followed(calls=both).replace('Other.Ready','Spare')).actuators.inferred_members)

    def test_reject_escapes_aliases_local_gates_and_modified_sources(self):
        for body in (COPIES.replace('Disable', 'Internal'), 'Disable:=FALSE; '+COPIES,
                     COPIES.replace('D.Back:=S.Back;', ''),
                     COPIES.replace('S.Back','S.Unknown'), COPIES+' S.Unknown:=TRUE;',
                     COPIES+' D.Unknown:=FALSE;', COPIES+' Observe(D);', COPIES+' P:=ADR(D);'):
            with self.subTest(body=body):
                self.assertFalse(self.index(followed(body)).actuators.command('Fork.Unknown'))
        for change in ('Relay(S:=Fork,D:=Fork,Disable:=Escape);', 'Relay(S:=Bus,D=>Fork,Disable:=Escape);',
                       'Relay(S:=Bus,D:=Fork,Disable:=TRUE);', 'Relay(Bus,Fork,Escape);'):
            self.assertFalse(self.index(followed(calls=change)).actuators.command('Fork.Unknown'))

    def test_repeated_calls_retain_their_own_guards_and_reverse_read_order(self):
        calls = '''Relay(S:=Fork,D:=Tip,Disable:=Present);
                   Relay(S:=Bus,D:=Fork,Disable:=Escape);'''
        xml = followed(calls=calls).replace('</globalVars>', declaration('Tip','CommandRecord') +
                declaration('Result','StatusRecord') + '</globalVars>')
        xml = xml.replace('</localVars>', declaration('Four','Neutral')+'</localVars>')
        xml = xml.replace('Unit(A:=Bus', 'Four(A:=Tip,B=>Result); Unit(A:=Bus')
        xml = xml.replace('IF Status.Ready THEN Phase:=1; END_IF;', '''
             IF Status.Ready THEN Phase:=14; END_IF;
             14: Tip.Unknown:=TRUE; IF Result.Home THEN Phase:=1; END_IF;''')
        index = self.index(xml)
        flow = index.command_flow.facts['fork.unknown']
        self.assertEqual(flow['incoming'][0]['selectors'], ['Escape'])
        self.assertEqual(flow['outgoing'][0]['selectors'], ['Present'])
        order, = flow['transfer_order']
        self.assertEqual(order['lexical_order'], 'read_before_write')
        self.assertIsNone(order['min_task_boundaries'])
        drive = index.actuators.command('Tip.Unknown')
        self.assertEqual(drive['proof'][0]['copy_chain'], ['Devices.Unit','Devices.Three','Devices.Four'])
        self.assertFalse(index.analyze('phase',14).exits[0].report['command_facts']['commands'][0]['feedback'])

    def test_uninvoked_template_is_not_a_transfer(self):
        code = 'Fork.Unknown:=Bus.Unknown; Fork.Back:=Bus.Back;'
        template = '<pou name="Idle" pouType="functionBlock">' + st(code) + '</pou>'
        xml = followed(calls='').replace('</project>', template + '</project>')
        index = self.index(xml)
        self.assertFalse(index.actuators.command('Fork.Unknown'))
        self.assertFalse(index.command_flow.incoming.get('fork.unknown'))

    def test_constant_mode_is_folded_before_rebinding(self):
        xml = followed(calls='Relay(S:=Bus,D:=Fork,Disable:=FALSE);')
        report = self.report(xml)
        cmd = next(e for e in report['exits'].values() if e['start'] == 12)
        self.assertEqual(cmd['command_flow'][0]['incoming'][0]['guard'], 'TRUE')
        self.assertEqual(cmd['commands'][0]['proof'][0]['method'], 'inferred_member')
