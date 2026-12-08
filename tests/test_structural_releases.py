from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from plc_trace.analysis.wait_steps import WaitIndex
from tests.test_external_tasks import declared
from tests.test_sampled_source_paths import block, element, incoming, operand, outgoing, rung, variable
from tests.test_wait_steps import project


class StructuralReleaseTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.source = Path(directory.name) / 'cell.xml'

    def analyze(self, xml, number, selector='phase'):
        self.source.write_text(xml, encoding='utf-8')
        return [e.report for e in WaitIndex(self.source).analyze(selector, number).exits]

    def test_three_exits_must_cover_all_values_without_overlap_or_work(self):
        route = 'IF First THEN Phase:=14; ELSIF Second THEN Phase:=26; ELSE Phase:=39; END_IF;'
        def exits(body):
            return self.analyze(project('CASE Phase OF 72: '+body+' END_CASE;'), 72)
        proven = exits(route)
        self.assertEqual([e['duty']['kind'] for e in proven], ['其它'] * 3)
        self.assertTrue(all(len(e['decision']['alternatives']) == 2 for e in proven))
        for partial in [route.replace(' ELSE Phase:=39;', ''), 'IF Enable THEN '+route+' END_IF;',
                        'Aux:=TRUE; '+route, route+' IF First THEN Phase:=55; END_IF;']:
            with self.subTest(partial=partial):
                self.assertFalse(any(e.get('decision') for e in exits(partial)))

    def test_common_command_requires_every_predecessor_the_reply_and_cleanup(self):
        send, reply = 'PickerTargetPosition', 'PickerInPosition'
        ports = declared(send, 'INT', '跳过此步', '%QW7') + declared(reply, 'INT', '本步夹紧', '%IW11')
        def receipt(code2='37', clear=True):
            src = (f'CASE Phase OF 16: {send}:=37; Phase:=72; 58: {send}:={code2}; Phase:=72; '
                   f'72: IF {reply}=9 THEN '+(f'{send}:=0; ' if clear else '')+'Phase:=80; END_IF; END_CASE;')
            return self.analyze(project(src).replace('</globalVars>', ports+'</globalVars>'), 72)[0]
        task = receipt()
        self.assertEqual(task['duty']['kind'], '第三方动作')
        req = task['reading']['tasks'][0]['request']
        self.assertTrue(req['all_predecessors'])
        self.assertEqual({(w['step'], w['value']) for w in req['candidates']}, {(16,37),(58,37)})
        for invalid in [receipt('13'), receipt(clear=False)]:
            self.assertNotEqual(invalid['duty']['kind'], '第三方动作')

    def test_peer_change_records_predecessors_and_requires_opposite_level(self):
        ports = declared('Grant','BOOL','气缸定位')
        def outlet(condition):
            src = f'CASE Phase OF 31: IF {condition} THEN Phase:=72; END_IF; 72: IF NOT Grant THEN Phase:=90; END_IF; END_CASE;'
            peer = 'CASE Peer OF 17: Grant:=FALSE; Peer:=34; 34: Peer:=17; END_CASE;'
            xml = project(src,peer).replace('</globalVars>', ports+'</globalVars>')
            return self.analyze(xml,72)[0]
        valid = outlet('Grant')
        self.assertEqual((valid['duty']['level'],valid['reading']['rule']), ('源码逻辑','peer_change'))
        self.assertEqual(valid['reading']['changes'][0]['predecessors'][0]['step'],31)
        self.assertNotEqual(outlet('Grant OR Spare').get('reading',{}).get('rule'), 'peer_change')

    def stable_output(self, *, duration='T#24ms', timer_enabled=True, bypass=False, repeated=False, latched=False):
        def rail():
            return element('LeftPowerRail',body=outgoing(1))
        def contact(name, inp, out):
            return element('Contact',f'operand="{name}"',incoming(inp)+outgoing(out))
        def coil(name, wires, extra=''):
            return element('Coil',f'operand="{name}" {extra}',incoming(*wires))
        timer = (rail()+contact('Arm',1,2)+contact('Sensed',2 if timer_enabled else 1,3)+operand(duration,8)
                 +block('TON',[('IN',[3]),('PT',[8])],[('Q',9)],'instanceName="Clock"')+coil('Stable',(9,)))
        body = '<Rung evaluationOrder="1">'+timer+'</Rung><Rung evaluationOrder="2">'+rail()+contact('Arm',1,2)+contact('Stable',2,3)+coil('OK',(3,), 'latch="set"' if latched else '')+'</Rung>'
        fb = ('<FunctionBlock name="SampleGate"><Parameters><InputVars>'+variable('Arm','BOOL')+variable('Sensed','BOOL')+
              '</InputVars><OutputVars>'+variable('OK','BOOL')+'</OutputVars></Parameters><BodyContent>'+body+'</BodyContent></FunctionBlock>')
        call = (rail()+contact('En',1,2)+contact('Switch',1,3)+block('SampleGate',[('Arm',[2]),('Sensed',[3])],
                [('OK',6)],'instanceName="Validator"')+coil('Good',(6,1) if bypass else (6,)))
        normal = rung(3,41,71,coil('En',(4,))+contact('Good',4,8),(8,))
        steps = rung(1,6,41)+normal+rung(4,71,6)+'<Rung evaluationOrder="7">'+call+'</Rung>'
        if repeated:
            steps += '<Rung evaluationOrder="8">'+call.replace('operand="Good"','operand="Auxiliary"')+'</Rung>'
        xml = ('<Project xmlns="www.iec.ch/public/TC65SC65BWG7TF10" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
               +'<GlobalVars>'+variable('Cursor','INT')+'</GlobalVars>'+fb+'<Program name="Work"><BodyContent name="Cycle">'
               +steps+'</BodyContent></Program></Project>')
        return self.analyze(xml.replace('><','>\n<'),41,'cursor')[0]

    def test_stabilization_requires_a_positive_timer_armed_by_this_step(self):
        accepted = self.stable_output()
        self.assertEqual(accepted['reading']['rule'], 'stable_feedback')
        self.assertEqual(accepted['reading']['blocks'][0]['preset'], 'T#24ms')
        for option in [dict(timer_enabled=False), dict(bypass=True), dict(duration='T#0ms'),
                       dict(repeated=True), dict(latched=True)]:
            with self.subTest(option=option):
                self.assertNotEqual(self.stable_output(**option).get('reading',{}).get('rule'), 'stable_feedback')

    def test_zero_time_is_not_a_positive_timed_release(self):
        declarations = '<variable name="Clock"><type><derived name="TON"/></type></variable>'
        def outlet(pt):
            code = ('Clock(IN:=Phase=72,PT:='+pt+'); CASE Phase OF 31: Phase:=72; '
                    '72: IF Clock.Q THEN Phase:=81; END_IF; END_CASE;')
            return self.analyze(project(code).replace('</globalVars>',declarations+'</globalVars>'),72)[0]
        self.assertEqual(outlet('T#35ms')['duty']['level'],'源码逻辑')
        zero = outlet('T#0ms')
        self.assertEqual(zero['duty']['level'],'暂定')
        self.assertIn('没有正延时',zero['duty']['review'])

    @staticmethod
    def native_program(body, declarations):
        xml = ('<Project xmlns="www.iec.ch/public/TC65SC65BWG7TF10" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
               +'<GlobalVars>'+declarations+'</GlobalVars><Program name="Machine"><BodyContent name="Cycle">'
               +body+'</BodyContent></Program></Project>')
        return xml.replace('><','>\n<')

    def test_conditional_handoff_keeps_each_coils_enable_and_write_order(self):
        def contact(name, inp, out):
            return element('Contact', f'operand="{name}"', incoming(inp)+outgoing(out))
        arm1 = contact('VacantA',4,10)+element('Coil','operand="OfferA" latch="set"',incoming(10))
        arm2 = contact('VacantB',4,11)+element('Coil','operand="OfferB" latch="set"',incoming(11))
        step = rung(1,41,52,arm1+arm2+contact('OfferA',4,12)+contact('OfferB',4,13),(12,13))
        peer = (rung(3,18,27,contact('OfferA',4,12)+contact('OfferB',4,13),(12,13))+rung(4,27,18)).replace('identifier="Cursor"','identifier="Receiver"')
        variables = ''.join(variable(v,'INT') for v in ('Cursor','Receiver'))+''.join(
                    variable(v,'BOOL') for v in ('VacantA','VacantB','OfferA','OfferB','Run'))
        xml = self.native_program(step+rung(2,52,41)+peer, variables)
        r = self.analyze(xml,41,'cursor')[0]['reading']
        self.assertEqual((r['rule'], r['kind']),('signal_handoff','等待'))
        self.assertEqual({w['signal'] for w in r['writes']},{'OfferA','OfferB'})
        self.assertTrue(all(w['readers'] and w['precedes'] and not w['enabled_on_exit'] for w in r['writes']))
        ignored = self.analyze(self.native_program(step+rung(2,52,41),variables),41,'cursor')[0]
        self.assertNotEqual(ignored.get('reading',{}).get('rule'), 'signal_handoff')

    def test_competing_timer_writes_to_one_destination_remain_separate(self):
        def clock(name, duration, src, out):
            return (operand(duration,src)+block('TON',[('IN',[4]),('PT',[src])],[('Q',out)],f'instanceName="{name}"'))
        first = (clock('TestClock','T#60ms',7,8)+operand(52,12)
                 +block('MOVE',[('EN',[8]),('In',[12])],[('Out',14)])+element('DataSink','identifier="Cursor"',incoming(14)))
        variables = variable('Cursor','INT') + variable('TestClock','TON') + variable('OtherClock','TON')
        def get(duration):
            both = rung(5,41,52,first+clock('OtherClock',duration,16,17),(17,))
            return self.analyze(self.native_program(rung(2,30,41)+both,variables),41,'cursor')
        result = get('T#80ms')
        self.assertEqual(len(result),2)
        self.assertEqual({e['reading']['delays'][0]['preset'] for e in result},{'T#60ms','T#80ms'})
        self.assertTrue(all(e['reading']['competing_write'] for e in result))
        two = get('T#0ms')
        self.assertEqual(sum(r.get('reading',{}).get('rule')=='timed_release' for r in two),1)

    def publication(self, *, side=True, repeated=True, outlet='direct', add_ack=False, local_button='HMI_Button8',
                    conditional=False, extra_work=False, receiver=True):
        def contact(name, inp, out, negated=False):
            attrs = f'operand="{name}"' + (' negated="true"' if negated else '')
            return element('Contact', attrs, incoming(inp)+outgoing(out))
        def latch(name, port, op='set'):
            return element('Coil', f'operand="{name}" latch="{op}"', incoming(port))
        local = contact('SingleCycle',4,12)+latch('StopHere',12)
        first = rung(1,13,29)
        if repeated:
            first = first.replace('</Rung>',local+'</Rung>')
        publish = contact('Branch',4,9)+latch('Ticket',9 if conditional else 4)
        if extra_work:
            publish += latch('LocalData',4)
        publish += contact('Ticket' if outlet == 'readback' else 'Reply',4,10)
        step = rung(2,29,47,publish,(4,) if outlet == 'direct' else (10,))
        if side:
            step = step.replace('</Rung>',local+'</Rung>')
        receive = rung(3,47,13,contact('Ticket',4,8,True),(8,))
        if add_ack:
            receive = receive.replace('</Rung>',contact(local_button,4,18)+latch('Ticket',18,'reset')+'</Rung>')
        peer = (rung(4,61,73,contact('Ticket',4,10),(10,))+rung(5,73,61,latch('Ticket',4,'reset')))
        peer = peer.replace('identifier="Cursor"', 'identifier="Other"') if receiver else ''
        vars_ = variable('Cursor','INT')+variable('Other','INT')+''.join(variable(n,'BOOL') for n in
            ('Ticket','Reply','SingleCycle','StopHere','HMI_Button8','LocalData','Branch'))
        return self.native_program(first+step+receive+peer, vars_)

    def test_only_dispatch_and_unconditional_peer_publication_count_as_other(self):
        for side in (True, False):
            report, = self.analyze(self.publication(side=side),29,'cursor')
            self.assertEqual((report['duty']['kind'], report['classification'], report['reading']['rule']),
                             ('其它','transition','publish_permission'))
            self.assertEqual(bool(report['reading']['side_flags']), side)
        for changes in (dict(outlet='reply'), dict(outlet='readback'), dict(repeated=False), dict(conditional=True),
                        dict(extra_work=True), dict(receiver=False)):
            with self.subTest(changes=changes):
                report, = self.analyze(self.publication(**changes),29,'cursor')
                self.assertNotEqual(report.get('reading',{}).get('rule'), 'publish_permission')

    def test_receipt_with_a_separate_local_override_retains_the_normal_producer(self):
        report, = self.analyze(self.publication(add_ack=True),47,'cursor')
        self.assertEqual((report['duty']['kind'], report['duty']['level']), ('等待','源码逻辑'))
        ack, = next(iter(report['reading']['acknowledgements'].values()))
        self.assertEqual(ack['controller'], 'Other')
        self.assertEqual(ack['local_overrides'][0]['condition'], 'HMI_Button8')
        for changes in (dict(conditional=True), dict(local_button='Branch'), dict(receiver=False)):
            report, = self.analyze(self.publication(add_ack=True, **changes),47,'cursor')
            self.assertNotEqual(report.get('reading',{}).get('rule'), 'peer_ack')

    def test_structured_text_publication_requires_a_literal_boolean(self):
        ports = declared('Ticket', 'BOOL', '等待气缸') + declared('Choice', 'BOOL', '到位')
        for value, publish in [('TRUE', True), ('BOOL#FALSE', True), ('Choice', False)]:
            low = value == 'BOOL#FALSE'
            peer = ('CASE Peer OF 2: IF ' + ('NOT Ticket' if low else 'Ticket') + ' THEN Peer:=7; END_IF; '
                    + '7: Ticket:=' + ('TRUE' if low else 'FALSE') + '; Peer:=2; END_CASE;')
            sender = f'CASE Phase OF 13: Ticket:={value}; Phase:=40; 40: Phase:=13; END_CASE;'
            xml = project(sender,peer).replace('</globalVars>', ports+'</globalVars>')
            report, = self.analyze(xml,13)
            self.assertEqual(report.get('reading',{}).get('rule') == 'publish_permission', publish)

    def test_shared_state_observers_and_record_transfers_are_not_permission_publications(self):
        ticket = declared('Ticket','BOOL','取料许可')
        sender = 'CASE Phase OF 13: Ticket:=TRUE; Phase:=40; 40: Phase:=13; END_CASE;'
        for opposite in ('Peer:=2;', 'Ticket:=TRUE; Ticket:=FALSE; Peer:=2;'):
            peer = 'CASE Peer OF 2: IF Ticket THEN Peer:=7; END_IF; 7: '+opposite+' END_CASE;'
            report, = self.analyze(project(sender,peer).replace('</globalVars>',ticket+'</globalVars>'),13)
            self.assertNotEqual(report.get('reading',{}).get('rule'), 'publish_permission')
        data = self.publication(side=False)
        data = data.replace('operand="Ticket"', 'operand="RackA.Occupied"')
        data = data.replace(operand(47,28).replace('><','>\n<'),
                            (element('Coil','operand="RackB.Occupied" latch="reset"',incoming(4))+operand(47,28)).replace('><','>\n<'),1)
        peer = (rung(9,80,90,element('Contact','operand="RackB.Occupied" negated="true"',incoming(4)+outgoing(7)),(7,))
                +rung(10,90,80,element('Coil','operand="RackB.Occupied" latch="set"',incoming(4))))
        data = data.replace('</BodyContent>',peer.replace('identifier="Cursor"','identifier="Other"').replace('><','>\n<')+'</BodyContent>')
        report, = self.analyze(data,29,'cursor')
        self.assertEqual(report['reading']['rule'], 'signal_handoff')

    def test_peer_can_consume_and_revoke_the_permission_through_a_scalar_comparison(self):
        def contact(name, inp, out):
            return element('Contact', f'operand="{name}"', incoming(inp)+outgoing(out))
        base = self.publication(side=False, receiver=False)
        base = base.replace('</GlobalVars>', variable('Count','INT') + variable('Limit','INT') + '</GlobalVars>')
        for require_ticket in (True, False):
            condition = contact('Ticket',4,8) + operand('Count',10) + operand('Limit',11)
            condition += block('&gt;=', [('EN',[8 if require_ticket else 4]),('In1',[10]),('In2',[11])], [('',12)])
            condition += element('Coil','operand="Ticket" latch="reset"', incoming(12))
            peer = (rung(4,61,73,condition,(8,))+rung(5,73,61)).replace('identifier="Cursor"','identifier="Other"')
            report, = self.analyze(base.replace('</BodyContent>',peer.replace('><','>\n<')+'</BodyContent>'),29,'cursor')
            if require_ticket:
                receipt, = report['reading']['writes'][0]['consumers']
                self.assertEqual((receipt['controller'], receipt['step']), ('Other',61))
                self.assertIn('Limit', receipt['guard'])
            else:
                self.assertNotEqual(report.get('reading',{}).get('rule'), 'publish_permission')
