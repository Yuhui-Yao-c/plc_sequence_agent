"""Identify a controller's command and reply ports from declarations or actual I/O wiring."""
import re
from collections import defaultdict

from plc_trace.capture.step_discovery import fixed_path


def words(value):
    return re.sub(r'(?<=[a-z])(?=[A-Z])|[_\s]+', ' ', value).strip()


_OUTPUT = re.compile(r'^%Q[XBWDL]?\d+(?:\.\d+)*$|^ECAT://[^/]+/.*(?:receive\s+PDO|IO Outputs|digital\s+outputs?)', re.I)
_COMMAND = re.compile(r'(?:trigger|command|request|launch|target position|start job|目标位置|触发|发令)$', re.I)
_RESULT = re.compile(r'(?:ready|prepared|completion|complete[d]?|done|receipt|in position|acknowledge[d]?|ack|就绪|到位|回执|完成)$', re.I)
_DIRECTION = {'send': re.compile(r'^plcto([a-z0-9]+)$'), 'reply': re.compile(r'^([a-z0-9]+)toplc$')}
_PASSIVE = re.compile(r'报警|屏蔽|许可|互锁|\b(?:alarm|fault|permit|interlock|enable|bypass|emergency)\b', re.I)


def bus_id(address):
    bus = re.match(r'(ECAT://[^/]+)/', address, re.I)
    return bus[1].casefold() if bus else ''


def declared_exchange(scan, name, direction):
    """Resolve both opposite, type-compatible message members on the same declared instance."""
    owner, dot, field = name.rpartition('.')
    if not dot:
        return None
    member, *slot = field.casefold().partition('[')
    head, _, suffix = member.partition('_')
    match = _DIRECTION[direction].fullmatch(head)
    if not match:
        return None
    parent = scan.scalar_member(owner + '.' + member)
    if not parent:
        return None
    peer = match[1]
    other = (peer+'toplc' if direction == 'send' else 'plcto'+peer) + ('_'+suffix if suffix else '')
    values, site = scan.member(parent[0], member)
    opposite, _ = scan.member(parent[0], other)
    scalar, _ = scan._peel_type(values, field)
    if values != opposite or scalar not in {'BOOL','BYTE','WORD','DWORD','INT','UINT','DINT','UDINT','LINT','ULINT'}:
        return None
    return dict(peer=peer, owner=owner.casefold(), member=suffix, slot=''.join(slot),
                direction_line=site[0]['line'] if site and site[0] else None)


def reply_stage(port):
    symbol = words(port['signal'].rsplit('.', 1)[-1])
    if re.search(r'ready|prepared|就绪', symbol, re.I):
        return 'ready'
    return 'done' if _RESULT.search(symbol) else ''


def ancestors(name):
    return [name[:m.start()] for m in re.finditer(r'[.\[]', name)]


class DeviceInterfaces:
    def __init__(self, index):
        self.index = index
        self.cache = {}
        self.outputs = defaultdict(list)
        releases = index.releases
        for name, address, line in index.scan.input_addresses.values():
            if not _OUTPUT.search(address):
                continue
            path = [dict(signal=name, address=address, line=line)]
            seen = set()
            while (key := name.casefold()) not in seen:
                seen.add(key)
                self.outputs[key].append(path)
                copies = releases.copies.get(key, ())
                if (len(copies) != 1 or copies[0]['when'] != 'TRUE' or key in releases.changed
                        or any(k in releases.destinations or k in releases.unknown_roots for k in ancestors(key))):
                    break
                path = [copies[0], *path]
                name = copies[0]['source']

    def port(self, name, direction):
        key = name.casefold(), direction
        if key not in self.cache:
            self.cache[key] = self._port(name, direction) if fixed_path(name) else None
        return self.cache[key]

    def _port(self, name, direction):
        index = self.index
        field = name.rsplit('.', 1)[-1]
        symbol = words(field)
        if _PASSIVE.search(symbol):
            return None
        exchange = declared_exchange(index.scan, name, direction)
        key = name.casefold()
        releases = index.releases
        path = []
        if direction == 'send':
            paths = self.outputs.get(key, ())
            if len(paths) == 1:
                path = paths[0]
        else:
            path = releases.provenance(name)
            if path and path[-1]['signal'].casefold() in releases.destinations:
                return None
        physical = path[-1]['address'] if path else ''
        bus = bus_id(physical)
        identifier = _COMMAND if direction == 'send' else _RESULT
        # Encoded PDO registers are often anonymous. A shaped register needs
        # the opposite direction, same slave and a matching program exchange.
        indexed = bool(bus and '.' in name and '[' in field)
        if not (exchange or (path and (indexed or identifier.search(symbol)))):
            return None
        if direction == 'reply' and not path:
            # A PLC reset is acknowledgement housekeeping. A local producer or
            # an overlapping unaccounted write destroys external ownership.
            if (key in releases.other_writes or key in releases.prefixes or
                    any(k in releases.unknown_roots for k in [key, *ancestors(key)]) or
                    any(k in releases.destinations for k in ancestors(key)) or
                    any(row['command'] != 'coil_reset' or row.get('negated') for row, _ in releases.coils.get(key, ()))):
                return None
        # Documentation is attached only after the executable port has qualified.
        sites = [s for s in index.scan.channel_declarations(name) if s['path'].casefold() == key and s.get('text')]
        exact = [s for s in sites if s['kind'] == 'element'] or ([] if '[' in field else sites)
        labels = {s['text']: s for s in exact}
        label, declaration = next(iter(labels.items())) if len(labels) == 1 else (name, {})
        return dict(signal=name, label=label, direction=direction, bus=bus, mapping=path,
                    declaration_line=declaration.get('line'), **(exchange or dict(
                        owner=name.rpartition('.')[0].casefold(), peer='', member='', slot='', direction_line=None)))


def same_exchange(send, reply):
    return bool(send and reply and send['peer'] and (send['owner'], send['peer'], send['member'])
                == (reply['owner'], reply['peer'], reply['member']))


def paired(send, reply):
    if not send or not reply:
        return False
    if send['peer'] or reply['peer']:
        return same_exchange(send, reply) and send['slot'] == reply['slot']
    if not send['mapping'] or not reply['mapping'] or send['bus'] != reply['bus']:
        return False
    a, b = (p['signal'].casefold() for p in (send, reply))
    if send['bus'] and send['owner'] and reply['owner']:
        # Distinct tx/rx banks of one device expose the same indexed member.
        if (a.rpartition('.')[2] == b.rpartition('.')[2]
                and re.sub(r'\[\d+\]$', '', send['owner']) == re.sub(r'\[\d+\]$', '', reply['owner'])):
            return True
    # Physical scalar ports with complementary program identifiers.
    a, b = (words(p['signal']) for p in (send, reply))
    if not (_COMMAND.search(a) and _RESULT.search(b)):
        return False
    return _COMMAND.sub('', a).strip().casefold() == _RESULT.sub('', b).strip().casefold()
