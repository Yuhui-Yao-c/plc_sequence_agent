"""Distinguish operator selections, production work and the path of one visit."""
import re

from plc_trace.analysis.boundary_logic import TRUE, combine, negate
from plc_trace.analysis.branch_semantics import source_location
from plc_trace.analysis.decision_checks import terms
from plc_trace.analysis.device_interfaces import ancestors, words
from plc_trace.analysis.step_phases import command_text, without
from plc_trace.analysis.wait_conditions import bool_test
from plc_trace.capture.step_discovery import fixed_path
from plc_trace.source.source_expressions import source_condition


def operator_bit(index, name, site, role, *, read_only=False):
    if not fixed_path(name) or index.operand_type(name, site) != 'BOOL':
        return False
    label = words(re.sub(r'\[\d+\]|\.', ' ', name)).casefold()
    if not re.search(r'\b(hmi|panel|operator)\b|触摸屏|操作面板', label):
        return False
    if read_only:
        paths = [n.casefold() for n in [name, *ancestors(name)]]
        if any(p in index.releases.destinations or p in index.releases.unknown_roots or index.writers.get(p)
               or p in index.scan.input_addresses for p in paths):
            return False
    return bool(re.search(role, label))


def selector_enable(index, edge):
    return index.bound(dict(edge.site, guard=edge.site.get('selector_enable') or 'TRUE'), edge.channel)


def only_step_moves(index, edge):
    moves = index.network_moves.get((edge.site['scope'], edge.site.get('network')), ())
    return all(index.address(m['variable'], edge.site).casefold() == edge.channel for m in moves)


def mode_dispatch(index, edge, gate, effects):
    if effects or edge.site.get('write_conflict') or edge.start == edge.end or not only_step_moves(index, edge):
        return None
    # Discount only the run contact physically upstream of the step selector.
    enable = selector_enable(index, edge)
    if enable != TRUE:
        run = bool_test(enable)
        if not run or not run[1] or not re.search(r'run(?:ning)?(?:\[\d+\])?$|运行$', run[0], re.I):
            return None
    choice = without(gate, {enable.key()})
    if choice.kind != 'or' or len(choice.args) != 2:
        return None
    for direct, arm in (choice.args, choice.args[::-1]):
        mode = bool_test(direct)
        if not mode or not operator_bit(index, mode[0], edge.site, r'\bmode\b|模式') or arm.kind != 'and':
            continue
        selected = negate(direct)
        if len(arm.args) != 2 or selected.key() not in {a.key() for a in arm.args}:
            continue
        condition = without(arm, {selected.key()})
        start = bool_test(condition)
        deps = edge.site.get('dependencies', ())
        if edge.complete and start and start[1] and not deps:
            signal, trigger = start[0], '接通'
        elif (len(deps) == 1 and deps[0]['kind'] == 'contact_edge' and len(deps[0]['reads']) == 1
              and deps[0]['expression'].casefold() == f"rising({deps[0]['reads'][0]})".casefold()
              and source_condition(deps[0]['expression']).key() == condition.key()):
            signal, trigger = index.address(deps[0]['reads'][0], edge.site), '上升沿'
        else:
            continue
        if not operator_bit(index, signal, edge.site, r'(?:\b(start|confirm|advance|continue)|启动|确认|步进)\s*$', read_only=True):
            continue
        return dict(rule='mode_dispatch', kind='其它', basis='模式触点的两种极性分别直接转步或检测面板启动，出口无机构调用',
                    text=f'按运行模式转步，{direct.text()} 时直接转步，{selected.text()} 时检查 {signal} {trigger}',
                    selector=mode[0], trigger=signal, direct=direct.text(), condition=condition.text(),
                    source=source_location(edge.site))


def production_route(index, exits):
    """Prove complementary writes to one destination, with a fully bound action on just one arm."""
    if len(exits) != 2:
        return None
    for normal, bypass in (exits, exits[::-1]):
        drive, skip = normal.write, bypass.write
        plan = normal.report.get('phase_plan') or {}
        if (drive.body != skip.body or drive.end != skip.end or drive.end == drive.start or not (drive.complete and skip.complete)
                or not only_step_moves(index, skip) or bypass.report['compatible_effects']
                or bypass.report.get('phase_plan') or normal.report.get('command_required_on_exit') is not True
                or plan.get('review') or [p['role'] for p in plan.get('phases', ())] != ['action']
                or plan.get('remaining') != 'TRUE' or not plan.get('commands')
                or any(c['when'] != 'TRUE' for c in plan['commands'])):
            continue
        enable = selector_enable(index, skip)
        if enable.key() != selector_enable(index, drive).key():
            continue
        remaining = without(bypass.condition, {a.key() for a in terms(enable, 'and')})
        bit = bool_test(remaining)
        if not bit or not bit[1] or not operator_bit(index, bit[0], skip.site, r'\b(button|option|bypass|skip)\b|按钮|旁路|选项', read_only=True):
            continue
        normal_enable = combine('and', enable, negate(remaining))
        done = source_condition(plan['done'])
        if (bypass.condition.key() != combine('and', enable, remaining).key()
                or normal_enable.key() != source_condition(plan['activation']).key()
                or normal.condition.key() != combine('and', normal_enable, done).key()):
            continue
        commands = plan['commands']
        work = '，'.join(dict.fromkeys(command_text(index, c) for c in commands))
        if all(c['call'].casefold() == 'axismove' for c in commands):
            work += '，确认各轴到位' if len(commands) > 1 else '，确认本轴到位'
        else:
            work += '，确认完成反馈'
        return dict(rule='production_with_bypass', kind='动作', selector=bit[0], target=drive.end,
                    normal=drive.id, bypass=skip.id, done=done.text(), action_text=work,
                    bypass_text=f'{bit[0]} 接通，旁路本步机构动作，转步{skip.end}',
                    text=f'{work}（{bit[0]} 接通时旁路）', basis='同一目标有互斥写点，选项断开时本步驱动机构并核对完成反馈，接通时直接转步',
                    source=source_location(drive.site), bypass_source=source_location(skip.site),
                    commands=[dict(instance=c['instance'], call=c['call'], target=c['target'], source=c['source'],
                                   feedback=c['feedback']) for c in commands])
