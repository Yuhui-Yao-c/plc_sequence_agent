"""Linked LD/ST programs with renamed controllers and no field-specific terms."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from plc_trace.analysis.wait_steps import WaitIndex
from plc_trace.trace.exchange_observations import peer_window
from plc_trace.trace.wait_observations import Timeline
from tests.test_plcopen_trace_control import compare, contact, ladder, move, network, operand, program
from tests.test_wait_steps import project, st


def _store(n, ref, name, method, output=''):
    port = f' formalParameter="{output}"' if output else ''
    return (f'<coil localId="{n}" storage="{method}"><connectionPointIn>'
            f'<connection refLocalId="{ref}"{port}/></connectionPointIn><variable>{name}</variable></coil>')


def _step(n, controller, start, end, conditions=(), before='', reset=False):
    code = (network(n, '模拟错误注释：电机定位') + operand(n+1, controller) + operand(n+2, start)
            + compare(n+3, n+1, n+2) + before + operand(n+4, end))
    for pos, name in enumerate(conditions):
        c = contact(n+6+pos, [n+3], name.lstrip('!'))
        code += c.replace('<contact ', '<contact negated="true" ') if name.startswith('!') else c
    write = move(n+5, n+6 if conditions else n+3, n+4, controller)
    if len(conditions) > 1:
        write = write.replace(f'<connection refLocalId="{n+6}"/>',
                              f'<connection refLocalId="{n+6}"/><connection refLocalId="{n+7}"/>')
    if reset:
        write = write.replace('<outputVariables>', '<outputVariables><variable formalParameter="ENO"/>')
        write += _store(n+8, n+5, 'Permit', 'reset', 'ENO')
    return code + write


def example(repeated=True, consume=True, history='', peer=True, extra=''):
    local = (_step(10, 'Phase', 4, 7, before=_store(19, 13, 'Permit', 'set'))
             + _step(30, 'Phase', 7, 14, ('!Permit', 'Escape'), reset=True)
             + _step(50, 'Phase', 14, 4, ('Present', 'Escape') if repeated else ()))
    remote = (_step(80, 'Peer', 95, 97, ('Permit',) if consume else ())
              + _step(100, 'Peer', 97, 95, reset=peer))
    body = program('Alpha', ladder(local+history)) + program('Beta', ladder(remote))
    return project('').replace(program('Cell', st('')), body+extra).replace('><', '>\n<')


class WireTests(unittest.TestCase):
    def read(self, source):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'test.xml'
            path.write_text(source, encoding='utf-8')
            index = WaitIndex(path)
            return [index.analyze('phase', i).exits[0].report for i in (4, 7)]

    def test_peer_success_and_parallel_selector(self):
        for comment in ('电机定位', '等待', ''):
            send, wait = self.read(example().replace('电机定位', comment))
            self.assertEqual(send['duty']['kind'], '其它')
            self.assertEqual(wait['duty']['kind'], '等待')
            link = wait['reading']['handshake']
            self.assertEqual((link['peer_end'], link['bypass']['condition']), (95, 'Escape'))
            self.assertEqual(link['peer']['writer']['controller'], 'Peer')

    def test_no_shortcut_for_an_unexplained_write_or_exit(self):
        for xml in (example(repeated=False), example(consume=False), example(peer=False),
                    example(history=_step(120, 'Phase', 27, 7)),
                    example(extra=program('Elsewhere', st('IF Spare THEN Permit:=FALSE; END_IF;'))),
                    example().replace('refLocalId="35" formalParameter="ENO"', 'refLocalId="33"'),
                    example().replace('refLocalId="35" formalParameter="ENO"',
                                      'refLocalId="35" formalParameter="ENO"/><connection refLocalId="33"'),
                    example().replace('formalParameter="ENO"/>', 'formalParameter="ENO" negated="true"/>')):
            _, wait = self.read(xml)
            self.assertFalse(wait.get('reading', {}).get('handshake'))


class ObservationTests(unittest.TestCase):
    @staticmethod
    def frame():
        return Timeline(list(range(100,106)), [0,3,5,7,11,14], [False]*6, set(),
                        {'here':[4,7,7,7,7,14], 'there':[95,97,97,97,95,95]})

    def sample(self, frame):
        return peer_window(frame, 'here', 5, 'there', 95)

    def test_local_visit_only(self):
        frame = self.frame()
        event = self.sample(frame)
        self.assertEqual((event['lead_ms'], event['peer_index'], event['observed_from']), (3,104,97))
        self.assertFalse(event['release_source_proven'])
        frame.columns['there'][4] = 97
        self.assertEqual(self.sample(frame)['lead_ms'], 0)
        frame.columns['there'][5] = 97
        self.assertEqual(self.sample(frame)['status'], 'no_peer_change')
        frame.columns['there'] = [97,95,97,95,97,95]
        self.assertEqual(self.sample(frame)['status'], 'multiple_peer_changes')

    def test_incomplete_or_estimated_observations_never_get_a_lag(self):
        for change in (lambda f: f.cuts.add(1), lambda f: f.signal_cuts.update(there={3}),
                       lambda f: f.columns.pop('there'), lambda f: f.times.__setitem__(3, 5),
                       lambda f: f.columns['here'].__setitem__(0, 7),
                       lambda f: f.columns['there'].__setitem__(2, None),
                       lambda f: f.estimated.__setitem__(4, True)):
            frame = self.frame()
            change(frame)
            self.assertNotIn('lead_ms', self.sample(frame))
