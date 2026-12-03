"""Business duty of a source exit or starting step, independent of per-visit timing."""
import re
from dataclasses import dataclass, replace
from unicodedata import normalize


@dataclass(frozen=True)
class Duty:
    kind: str
    basis: str
    level: str = '源码逻辑'
    review: str = ''
    # Only a flow default may be replaced by stronger row-local evidence.
    flow_default: bool = False

    def with_review(self, *issues):
        parts = (part for issue in (self.review, *issues) for part in issue.split('。') if part)
        return replace(self, review='。'.join(dict.fromkeys(parts)))

    def text(self):
        return f'{self.level}归属「{self.kind}」。{self.basis}'


REASONS = {
    'wait_or_entry_check_undetermined': '门控在入步时是否已满足待核',
    'unclassified_call': '调用的具体职责待核',
    'incomplete_guard': '出口条件不完整',
    'competing_write': '存在竞争写入',
}

# Match the purpose in the heading. An operand, a destination named "waiting
# position", or a wait mentioned inside a later branch is not a wait heading.
NUMBER = re.compile(r'^(?:步\s*|#\s*)?([+-]?\d+)(?:\s*[-—:>]+\s*|\s+|(?=[\u4e00-\u9fff]))')
WAIT = re.compile(r'^(?:(?:判断)?等待(?!位|点位|时间(?:参数|设定|设置)|参数)|(?:待料|堵料)(?:步|状态)?$|(?:工艺|动作)?延时(?:$|至|到|\s*\d)|'
                  r'(?:await\b|wait(?:ing)?\b)(?!\s*(?:position|pose|point|time setting)\b))', re.I)
# Interpret the purpose of an aligned step annotation, never a contact or variable name.
AUXILIARY = re.compile(r'^(?:判断|检查|核对|比较|选择|请求|允许|置位|复位|赋值|拷贝|计数|读取|发送|跳转|触发|'
                       r'提示|清零|清除|空步|预留)|(?:记忆|数据|记录|缓存|信号|标志|条件|模式|参数|报警).*(?:转移|移交|移动到|清理|清除|复位|清零|检测|判断|跳转|确认|同步)|'
                       r'(?:判断|复核|比较|位检测|状态检测)$|^(?:check|select|dispatch|request|set|reset|copy|clear|jump)\b', re.I)
MOTION = re.compile(r'夹紧|松开|张开|伸出|缩回|下降|上升|抬升|回落|回零|回原点|平移至|定位至|移动到|'
                    r'(?:前往|移至|走到|走向|走).{0,28}(?:位|点)|\bmove\s+(?:to|towards)\b', re.I)
DEVICE = re.compile(r'气缸|夹爪|电磁阀|电机|马达|伺服|机械手|机器人|轴组|泵|风机|真空|'
                    r'\b(?:motor|servo|cylinder|gripper|solenoid|pump|axis|robot)\b', re.I)
DRIVE = re.compile(r'开启|打开|关闭|启动|停止|正转|反转|定位|吸附|吹气|抽气|破真空|运行|'
                   r'\b(?:open|close|start|stop|position|rotate|extend|retract)\b', re.I)

# These source readings describe PLC instructions. Their timing category is independent
# of whether an external condition can hold the program at the step.
CONTROL_READINGS = {'data_handoff', 'direct_transition', 'range_with_bypass', 'literal_destination', 'shared_enable'}


def accounting_wait(basis):
    return Duty('等待', basis + '。按工时口径，本步的程序处理计入等待', '工时口径')


def heading_duty(note, start):
    """Interpret only an original, scoped step heading; retain the author's wording."""
    lines = (note or '').strip().splitlines()
    if not lines:
        return None
    title = normalize('NFKC', lines[0]).strip(' =\t')
    prefix = NUMBER.match(title)
    if prefix:
        number = start.rpartition('=')[2].strip()
        if not re.fullmatch(r'[+-]?\d+', number) or int(prefix[1]) != int(number):
            return None
        title = title[prefix.end():].strip(' *=-\t')
    basis = f'起始步原注「{title}」'
    if WAIT.match(title):
        return Duty('等待', basis, '源码注释')
    if AUXILIARY.search(title):
        return Duty('等待', basis + '。本步为流程处理', '源码注释')
    if MOTION.search(title) or (DEVICE.search(title) and DRIVE.search(title)):
        return Duty('动作', basis, '源码注释')
    return None


def provisional(basis, *, flow_default=False, kind='等待'):
    return Duty(kind, basis, '暂定', flow_default=flow_default)


def exit_duty(item, start, *, only_exit=False):
    """Keep compatible commands and bypasses attached to their own concrete write."""
    kind = item.get('classification')
    plan = item.get('phase_plan') or {}
    phases = plan.get('phases') or []
    evidence = set(item.get('evidence', ()))
    release = '、'.join(label for key, label in (
        ('peer_handshake', '跨步序握手'), ('peer_step', '对端步号'), ('timer', '定时放行')) if key in evidence)
    signals = item.get('signals') or [c['condition'] for c in item.get('conditions', ())
                                      if c['handshake_peers'] or c['peer_step_controller']]
    signals = '、'.join(signals)
    heading = heading_duty(item.get('comment'), start)
    effects = item.get('compatible_effects', ())
    commands = list(dict.fromkeys(f"{e['kind']} {e['output']['symbol']} ({e['output']['address']})"
                                  if e.get('output') else e['kind'] for e in effects if e['role'] == 'actuator_command'))
    issues = [REASONS.get(r, r) for r in item.get('review_reasons', item.get('reasons', ()))]
    issues.extend(plan.get('review', ()))
    fact = item.get('reading') or {}
    has_command = bool(commands or plan.get('commands') or 'actuator_command' in evidence)
    if kind == 'decision' and not has_command:
        decision = item.get('decision') or fact
        duty = Duty('其它', decision['basis'])
        if equalities := decision.get('unchecked_equalities'):
            issues.append('启用限值时，等于边界的情形未由该侧放行或越限条件覆盖（' + '、'.join(equalities) + '）')
    elif fact.get('rule') in CONTROL_READINGS and not has_command:
        if fact['rule'] != 'data_handoff' and any(e['role'] == 'source_call' for e in effects):
            duty = provisional(fact['basis'] + '。同一步另有调用，机构归属待核', flow_default=True)
        else:
            duty = accounting_wait(fact['basis'])
    elif fact.get('rule') == 'request_feedback' and not (has_command or (heading and heading.kind == '动作')):
        duty = provisional(fact['basis'] + '。已绑定请求和回执，对应的执行机构待核', flow_default=True)
    elif fact and fact.get('rule') not in CONTROL_READINGS:
        duty = Duty(fact['kind'], fact['basis'])
    elif phases:
        duty = Duty(phases[0]['kind'], '起始阶段已绑定本步命令及其边界' if len(phases) > 1 else '本出口已绑定执行指令和完成反馈')
        if plan.get('remaining') not in (None, '', 'TRUE'):
            issues.append('完成反馈之外的门控是否造成独立等待待核')
    elif kind == 'transition' and not has_command:
        duty = accounting_wait('源码直接写入下一步')
    elif kind == 'wait':
        if 'wait_comment' in evidence and not (evidence - {'wait_comment', 'position_name'}):
            duty = heading or Duty('等待', '本步原注提及等待，出口有门控，具体职责待核', '暂定')
        else:
            duty = Duty('等待', '源码出口含' + release + '条件' if release else '源码出口已有等待判定')
    elif has_command:
        operations = commands or list(dict.fromkeys(c['call'] for c in plan.get('commands', ())))
        duty = Duty('动作', '本出口相容路径有执行器指令' + (' ' + '、'.join(operations) if operations else ''))
        if item.get('command_required_on_exit') is False:
            # A conditional actuator on a bypass does not erase the stated
            # purpose of a timed/peer release or a single mixed outlet.
            if heading and (heading.kind == '动作' or release or (only_exit and kind == 'mixed')):
                duty = replace(heading, basis=heading.basis + '。' + duty.basis)
            else:
                duty = provisional(duty.basis, kind='动作')
            issues.append('执行器使能与该出口的对应关系待核')
        if kind == 'mixed':
            issues.append('执行与独立等待的阶段边界待核')
    elif heading:
        duty = heading
        if any(e['role'] == 'source_call' for e in effects):
            duty = provisional(heading.basis + '。本步调用的机构归属待核', kind=heading.kind, flow_default=True)
    elif kind == 'mixed':
        duty = provisional('本步含不同职责，当前出口的机构执行证据待核', flow_default=True)
        issues.append('阶段边界待核')
    elif release or signals:
        duty = Duty('等待', '本出口含' + (release or '候选对端放行') + '条件，是否造成停留待核', '暂定')
    elif any(e['role'] == 'signal_write' for e in effects):
        duty = provisional('本步相容路径含数据或信号写入，尚未绑定本步驱动的机构', flow_default=True)
    else:
        duty = provisional('本步尚未定位机构执行指令，按工时口径暂归等待', flow_default=True)
    if signals:
        duty = replace(duty, basis=duty.basis + '。关联许可或对端步序 ' + signals)
    return duty.with_review(*issues)


def start_duty(exits, start, unresolved=False):
    """Aggregate all source exits. A visible subset or an observed destination cannot vote."""
    duties = [Duty(**e['duty']) for e in exits]
    headings = {heading_duty(e.get('comment'), start) for e in exits}
    common = next(iter(headings)) if len(headings) == 1 else None
    if len(duties) == 1 and not unresolved:
        return duties[0]
    kinds = {d.kind for d in duties}
    if len(kinds) == 1 and not unresolved:
        kind = next(iter(kinds))
        if common and common.kind == kind and all(d.level != '暂定' for d in duties):
            duty = common
        else:
            level = ('暂定' if any(d.level == '暂定' for d in duties) else
                     '源码注释' if any(d.level == '源码注释' for d in duties) else
                     '工时口径' if any(d.level == '工时口径' for d in duties) else '源码逻辑')
            duty = Duty(kind, f'起始步的 {len(exits)} 个源码出口归属一致', level,
                        flow_default=all(d.flow_default for d in duties))
    elif common and common.kind == '等待':
        duty = common
    else:
        duty = provisional('本次实际写点待辨，尚未确认哪条机构指令对应本次区间', flow_default=True)
    issue = ('还有未解析的写步出口' if unresolved else
             '各出口承担不同职责，本次实际出口待核' if len(kinds) > 1 else
             '具体放行路径待核' if any(d.review for d in duties) else '')
    return duty.with_review(issue)
