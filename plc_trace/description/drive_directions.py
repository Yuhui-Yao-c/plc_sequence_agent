"""Resolve the meaning of a proven command. Never infer a motion from R or V."""
import re

from plc_trace.analysis.actuator_models import COMPOUND_OUTPUTS

_DIRECTION = r'伸出|缩回|回退|夹紧|松开|张开|上升|下降|下压'
PORTS = re.compile(r'(' + _DIRECTION + r')\s*([XY]\d+)', re.I)
_SUFFIX = re.compile(r'(' + _DIRECTION + r')(?:动作|到位)?$')
_OPPOSITE = {'伸出':'缩回', '缩回':'伸出', '夹紧':'张开', '张开':'夹紧', '上升':'下降', '下降':'上升'}
_STROKE = {'伸出', '缩回'}


def _normal(word):
    return {'回退':'缩回', '松开':'张开'}.get(word, word)


def _location(link):
    return f"{link['line']}·ST第{link['st_line']}行 {link['address']}"


def _direction(tag, label, source, lines):
    return dict(symbol=tag, label=label, source=source, lines=list(dict.fromkeys(lines)))


def _terminal(names, link):
    key = link['address'].casefold()
    sites = names.global_sites.get(key, ())
    if (len(sites) == 1 and key not in names.local_names
            and key not in names.multiple_writes and not sites[0].get('array')):
        return sites[0]


def _wiring(names, device, site, bind, arm):
    """Verify the physical addresses first. Keep stroke and mechanism vocabularies separate."""
    pins = (bind['inputs'] + '.Sensor_' + arm, bind['outputs'] + '.Y' + arm)
    declared = PORTS.findall(site['text'])
    labels, ports, verbs, lines = [], [], [], []
    for pin, prefix in zip(pins, 'XY'):
        key = pin.casefold()
        links = names.wiring.get(key, ())
        if len(links) != 1 or key in names.multiple_writes:
            return None, f'{pin} 缺少唯一直接接线'
        link, = links
        addr = link['address']
        if addr.casefold() in names.multiple_writes:
            return None, f'{addr} 有多处写入，无法确认独立方向'
        location = _location(link)
        if addr[0] != prefix or bind['inputs'].split('.')[0].casefold() in names.local_names:
            return None, f'{pin} 的地址或作用域不明确'
        matches = [_normal(d) for d,a in declared if a.upper() == addr]
        # Strip the exact address, never consume a leading device number (Y0904101#...).
        note = link['text']
        if note[:len(addr)].upper() == addr:
            note = note[len(addr):].strip()
        stated = _SUFFIX.search(note)
        if not stated or note[:stated.start()].strip() != device:
            return None, f'{location} 的机构名或方向与声明无法核对'
        stroke = _normal(stated[1])
        terminal = _terminal(names, link)
        if terminal:
            title = terminal['text'].strip()
            actual = _SUFFIX.search(title)
            if not actual or title[:actual.start()].strip() != device:
                return None, f'{location} 的 I/O 声明与机构不一致（XML行{terminal["line"]}）'
            role = _normal(actual[1])
            if role != stroke and (role in _STROKE or stroke not in _STROKE):
                return None, f'{location} 接线说明为{stroke}，I/O 声明为{role}（XML行{terminal["line"]}）'
            lines.append(terminal['line'])
        elif names.global_sites.get(addr.casefold()):
            return None, f'{addr} 的声明不唯一或类型不符'
        else:
            role = stroke
        if matches != [role]:
            return None, f'{location} 与机构声明的地址或方向不符（XML行{site["line"]}）'
        labels.append(role)
        verbs.append(stroke)
        ports.append(addr)
        lines.append(location)
    if len(set(labels)) != 1 or len(set(verbs)) != 1:
        return None, '输入与输出的方向不一致'
    return (labels[0], verbs[0], set(ports), lines), ''


def valve(names, site, device, drive):
    """Require matching command, receipt, input and output of one instance."""
    request, feedback, bind = drive['request'], drive['feedback'], drive['binding']
    arm = request[-1:].upper()
    if (arm not in ('R', 'V') or not drive.get('proof')
            or request.casefold() != (bind['inputs'] + '.Auto_' + arm).casefold()
            or feedback.casefold() != (bind['outputs'] + '.X' + arm).casefold()
            or drive['operation'] != f'执行{arm}向指令'):
        return None, '本步指令与到位反馈没有配对'
    mapping, issue = _wiring(names, device, site, bind, arm)
    if not mapping:
        return None, issue
    role, stroke, pins, lines = mapping
    source = '声明与输入输出接线一致'
    if role != stroke:
        # A closing jaw can correspond to either cylinder stroke. Require the
        # *other* arm's complementary labels on different pins of this device.
        other, issue = _wiring(names, device, site, bind, 'V' if arm == 'R' else 'R')
        if (not other or other[:2] != (_OPPOSITE.get(role), _OPPOSITE.get(stroke))
                or other[2] & pins):
            return None, issue or '两侧接线未能证实机构方向与气缸行程的对应关系'
        lines.extend(other[3])
        source = f'两侧独立接线与 I/O 声明互证，本侧气缸{stroke}'
    return _direction(request, role, source, [site['line'], *lines]), ''


def compound(names, drive, scope):
    """Use only the local, fully proved FB relation, with a second check at the output alias."""
    bind, request = drive['binding'], drive['request']
    parent, _, member = request.rpartition('.')
    definition = bind.get('definition_line')
    if (not definition or parent.casefold() != bind['inputs'].casefold()
            or not any(p.get('method') == 'library_contract' and p.get('definition_line') == definition
                       and bind.get('line') in p.get('source_lines', ()) for p in drive.get('proof', ()))):
        return None, '缺少本实例的功能块定义和调用依据'
    formal = (bind.get('input_formal', '') + '.' + member).casefold()
    output = COMPOUND_OUTPUTS.get(formal, '')
    if not output or output.partition('.')[0] != bind.get('output_formal', '').casefold():
        return None, '未找到本指令对应的功能块输出'
    pin = bind['outputs'] + '.' + output.partition('.')[2]
    links = names.output_links.get(pin.casefold(), ())
    if len(links) != 1 or not (terminal := _terminal(names, links[0])):
        return None, f'{pin} 没有唯一的输出接线与声明'
    link = links[0]
    command = names.resolve(request, scope)[1]
    powered = names.resolve(pin, scope)[1]
    if not command or not powered or command['source'] != '声明' or powered['source'] != '声明':
        return None, '缺少同一实例的指令与动作输出名称'
    labels = [command['label'], powered['label'], terminal['text'], link['text']]
    lines = [definition, bind['line'], *command['lines'], *powered['lines'], terminal['line'], _location(link)]
    if feedback := drive.get('feedback'):
        result = names.resolve(feedback, scope)[1]
        if not result or not feedback.casefold().startswith(bind['outputs'].casefold() + '.'):
            return None, '反馈来自其它实例或缺少声明'
        labels.append(result['label'])
        lines.extend(result['lines'])
    words = [_SUFFIX.search(t) for t in labels]
    if (not all(words) or len({_normal(w[1]) for w in words}) != 1
            or any(re.search(r'未|禁止|故障|报警|超时|不可|不允许|非', t) for t in labels)):
        return None, '指令、输出和接线的方向无法相互印证'
    noun = command['label'][:words[0].start()]
    if not noun or _SUFFIX.search(noun):
        return None, '指令缺少独立的机构名'
    device = parent.rpartition('.')[0]
    identity = names.instance_number(device, scope)
    heading = list(command['lines'])
    if identity:
        number, refs = identity
        heading.extend(refs)
        noun += f'（实例{number}）'
    return (_direction(request, noun, '指令所属机构', heading),
            _direction(pin, words[0][1], f'功能块输出接至 {link["address"]}', lines)), ''
