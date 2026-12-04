"""Identify a controller's command and reply ports from declarations or actual I/O wiring."""
import re
from collections import defaultdict

from plc_trace.capture.step_discovery import fixed_path


def words(value):
    return re.sub(r'(?<=[a-z])(?=[A-Z])|[_\s]+', ' ', value).strip()


_OUTPUT = re.compile(r'^%Q[XBWDL]?\d+(?:\.\d+)*$|^ECAT://[^/]+/.*(?:receive\s+PDO|IO Outputs|digital\s+outputs?)', re.I)
_COMMAND = re.compile(r'触发|目标(?:位置|点位)|任务请求|作业请求|动作命令|发令|\b(?:trigger|command|request|target position|start job)\b', re.I)
_RESULT = re.compile(r'到位|就绪|(?:准备|拍照|检测|作业|运行|动作|加工|测量|执行|任务)完成|回执|\b(?:ready|prepared|completion|complete[d]?|done|in position|acknowledge[d]?|ack)\b', re.I)
_PASSIVE = re.compile(r'屏蔽|故障|报警|许可|允许|互锁|使能|急停|\b(?:alarm|fault|permit|interlock|enable|bypass|emergency)\b', re.I)
_SUFFIX = re.compile(r'(?:相机|照相机|camera\s*)?(?:准备完成|就绪|拍照完成|检测完成|执行完成|作业完成|任务完成|测量完成|动作完成|加工完成|运行完成|'
                     r'目标位置字|目标到位字|到位|触发|作业请求|任务请求|动作命令|回执|'
                     r'\b(?:trigger|command|request|ready|prepared|completion|completed?|done|acknowledge[d]?|ack))\s*$', re.I)
_TO = re.compile(r'PLC\s*(?:给|向|发给|发送至|→|->|\bto\b)\s*([A-Za-z][A-Za-z0-9]*|[\u4e00-\u9fff]+)', re.I)
_FROM = re.compile(r'([A-Za-z][A-Za-z0-9]*|[\u4e00-\u9fff]+?)\s*(?:给|向|发给|发送至|→|->|\bto\b)\s*PLC(?![a-z0-9])', re.I)


def stem(label):
    label = _FROM.sub('', _TO.sub('', words(label)))
    return re.sub(r'[\W_]+', '', _SUFFIX.sub('', label)).casefold()


def reply_stage(port):
    """Use the declared role of the exact reply. A general acknowledgement has no stage."""
    label = words(port['label'])
    if re.search(r'准备完成|就绪|\b(?:ready|prepared)\b', label, re.I):
        return 'ready'
    if re.search(r'(?:拍照|检测|执行|作业|任务|测量|动作|加工|运行)完成|\b(?:completion|completed?|done)\b', label, re.I):
        return 'done'
    return ''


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
        sites = index.scan.channel_declarations(name)
        exact = [s for s in sites if s['path'].casefold() == name.casefold() and s.get('text')]
        labels = {s['text'].strip(): s for s in exact if s['kind'] == 'element'}
        if not labels and '[' not in name.rsplit('.', 1)[-1]:
            labels = {s['text'].strip(): s for s in exact}
        if len(labels) > 1:
            return None
        label, declaration = next(iter(labels.items()), (name.rsplit('.', 1)[-1], {}))
        semantic = words(label)
        if _PASSIVE.search(semantic) or not (_COMMAND if direction == 'send' else _RESULT).search(semantic):
            return None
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
        bus = re.match(r'(ECAT://[^/]+)/', physical, re.I)
        # A declared message direction is evidence even when the exchange is
        # via a published network structure without a numbered fieldbus PDO.
        peers = {}
        for s in exact:
            if s['kind'] == 'declaration':
                for match in (_TO if direction == 'send' else _FROM).finditer(words(s['text'])):
                    peer = re.split(r'触发|反馈|信号|数据|回执', match[1])[0].casefold()
                    if peer:
                        peers[peer] = s
        if len(peers) > 1 or not (path or peers):
            return None
        if direction == 'reply' and not path:
            # A PLC reset is acknowledgement housekeeping. A local producer or
            # an overlapping unaccounted write destroys external ownership.
            if (key in releases.other_writes or key in releases.prefixes or
                    any(k in releases.unknown_roots for k in [key, *ancestors(key)]) or
                    any(k in releases.destinations for k in ancestors(key)) or
                    any(row['command'] != 'coil_reset' or row.get('negated') for row, _ in releases.coils.get(key, ()))):
                return None
        peer, direction_site = next(iter(peers.items()), ('', {}))
        return dict(signal=name, label=label, direction=direction, owner=name.rpartition('.')[0].casefold(),
                    peer=peer, bus=bus[1].casefold() if bus else '', mapping=path,
                    declaration_line=declaration.get('line'), direction_line=direction_site.get('line'))


def paired(send, reply):
    if not send or not reply:
        return False
    shared_task = bool(stem(send['label'])) and stem(send['label']) == stem(reply['label'])
    if send['bus'] or reply['bus']:
        if not send['bus'] or send['bus'] != reply['bus']:
            return False
        # Encoded target/position words have different literal values. The
        # physical device and addressed register roles establish the exchange.
        return shared_task or bool(re.search(r'目标(?:位置|点位)|target position', words(send['label']), re.I)
                                   and re.search(r'到位|in position', words(reply['label']), re.I))
    if send['peer'] or reply['peer']:
        return bool(send['peer'] == reply['peer'] and send['owner'] == reply['owner'] and shared_task)
    return bool(send['mapping'] and reply['mapping'] and shared_task)
