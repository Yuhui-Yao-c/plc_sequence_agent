"""Business duty of a source exit or starting step, independent of per-visit timing."""
import re
from dataclasses import dataclass, replace

KINDS = ('动作', '第三方动作', '等待', '其它')
DUTY_SCHEMA = 7
UNRESOLVED = '未判定'
BRANCH_DEPENDENT = '分支相关'


@dataclass(frozen=True)
class Duty:
    kind: str | None
    basis: str
    level: str = '源码逻辑'
    review: str = ''
    # Compatibility field for gaps in positive responsibility evidence, never a wait vote.
    flow_default: bool = False
    rule: str = ''
    candidates: tuple = ()
    state: str = ''

    def __post_init__(self):
        if self.kind is None:
            state = self.state or UNRESOLVED
            if self.level != '待核' or state not in (UNRESOLVED, BRANCH_DEPENDENT):
                raise ValueError('未归入业务类别的职责必须保留待核状态')
        elif self.kind in KINDS and self.level != '待核':
            state = '有据暂定' if self.level == '暂定' else self.level
        else:
            raise ValueError(f'无效的职责及状态 {self.kind!r} / {self.level!r}')
        object.__setattr__(self, 'state', state)
        object.__setattr__(self, 'flow_default', self.kind is None)
        object.__setattr__(self, 'candidates', tuple(self.candidates))

    @property
    def display_kind(self):
        return self.kind if self.kind in KINDS else '待核'

    @property
    def confirmed_wait(self):
        return self.kind == '等待' and self.level != '暂定'

    def with_review(self, *issues):
        parts = (part for issue in (self.review, *issues) for part in issue.split('。') if part)
        return replace(self, review='。'.join(dict.fromkeys(parts)))

    def text(self):
        if self.kind not in KINDS:
            choices = '、'.join(self.candidates)
            return self.state + '。' + self.basis + (f'。有依据的候选职责 {choices}' if choices else '')
        return f'{self.level}归属「{self.kind}」。{self.basis}'


REASONS = {
    'wait_or_entry_check_undetermined': '门控在入步时是否已满足待核',
    'unclassified_call': '调用的具体职责待核',
    'incomplete_guard': '出口条件不完整',
    'competing_write': '存在竞争写入',
}

DEVICE = re.compile(r'气缸|夹爪|电磁阀|电机|马达|伺服|机械手|机器人|轴组|泵|风机|真空|'
                    r'\b(?:motor|servo|cylinder|gripper|solenoid|pump|axis|robot)\b', re.I)
# These source readings describe PLC instructions. Their timing category is independent
# of whether an external condition can hold the program at the step.
CONTROL_READINGS = {'data_handoff', 'direct_transition', 'range_with_bypass', 'literal_destination', 'shared_enable', 'signal_handoff', 'dispatch_only'}


def accounting_wait(basis):
    return Duty('等待', basis + '。按工时口径，本步的程序处理计入等待', '工时口径')


def provisional(basis, *, kind, rule):
    if kind not in KINDS:
        raise ValueError('暂定分类需要有依据的业务类别')
    return Duty(kind, basis, '暂定', rule=rule)


def unassigned(basis, rule, *, choices=(), branch=False):
    candidates = tuple(k for k in KINDS if k in choices)
    return Duty(None, basis, '待核', rule=rule, candidates=candidates,
                state=BRANCH_DEPENDENT if branch else UNRESOLVED)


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
    effects = item.get('compatible_effects', ())
    commands = list(dict.fromkeys(f"{e['kind']} {e['output']['symbol']} ({e['output']['address']})"
                                  if e.get('output') else e.get('drive', {}).get('request', e['kind']) for e in effects if e['role'] == 'actuator_command'))
    issues = [REASONS.get(r, r) for r in item.get('review_reasons', item.get('reasons', ()))]
    issues.extend(plan.get('review', ()))
    fact = item.get('reading') or {}
    has_command = bool(commands or plan.get('commands') or 'actuator_command' in evidence)
    if kind == 'transition' and not has_command and fact.get('rule') in (None, 'direct_transition','literal_destination'):
        duty = accounting_wait('源码直接写入下一步')
    elif kind == 'decision' and not has_command:
        decision = item.get('decision') or fact
        duty = Duty('其它', decision['basis'])
        if equalities := decision.get('unchecked_equalities'):
            issues.append('启用限值时，等于边界的情形未由该侧放行或越限条件覆盖（' + '、'.join(equalities) + '）')
    elif fact.get('rule') in CONTROL_READINGS and not has_command:
        if fact['rule'] != 'data_handoff' and any(e['role'] == 'source_call' for e in effects):
            duty = unassigned(fact['basis'] + '。同一步另有调用，机构归属待核', 'unbound_call')
        else:
            duty = accounting_wait(fact['basis'])
    elif fact.get('rule') == 'request_feedback' and not (has_command or fact.get('mechanism')):
        duty = unassigned(fact['basis'] + '。请求和回执已关联，设备职责未定', 'unidentified_request')
    elif fact and fact.get('rule') not in CONTROL_READINGS | {'bound_axis_identity'}:
        duty = Duty(fact['kind'], fact['basis'])
    elif phases:
        duty = Duty(phases[0]['kind'], '起始阶段已绑定本步命令及其边界' if len(phases) > 1 else '本出口已绑定执行指令和完成反馈')
        if plan.get('remaining') not in (None, '', 'TRUE'):
            issues.append('完成反馈之外的门控是否造成独立等待待核')
    elif kind == 'wait':
        duty = Duty('等待', '源码出口含' + release + '条件' if release else '源码出口已有等待判定')
    elif has_command:
        operations = commands or list(dict.fromkeys(c['call'] for c in plan.get('commands', ())))
        duty = Duty('动作', '本出口相容路径有执行器指令' + (' ' + '、'.join(operations) if operations else ''))
        if item.get('command_required_on_exit') is False:
            duty = provisional(duty.basis, kind='动作', rule='conditional_command')
            issues.append('执行器使能与该出口的对应关系待核')
        if kind == 'mixed':
            issues.append('执行与独立等待的阶段边界待核')
    elif kind == 'mixed':
        duty = unassigned('本步含不同职责，当前出口的机构执行证据待核', 'unbound_stage')
        issues.append('阶段边界待核')
    elif release or signals:
        duty = provisional('本出口含' + (release or '候选对端放行') + '条件，是否造成停留待核',
                           kind='等待', rule='release_candidate')
    elif any(e['role'] == 'signal_write' for e in effects):
        duty = unassigned('本步含数据或信号写入，尚未确定其职责', 'unbound_write')
    else:
        duty = unassigned('当前写点缺少独立放行、机构执行或纯顺控操作的完整依据', 'insufficient_evidence')
    if signals:
        duty = replace(duty, basis=duty.basis + '。关联许可或对端步序 ' + signals)
    return duty.with_review(*issues)


def start_duty(exits, start, unresolved=False):
    """Aggregate all source exits. A visible subset or an observed destination cannot vote."""
    duties = [Duty(**e['duty']) for e in exits]
    if len(duties) == 1 and not unresolved:
        return duties[0]
    kinds = {d.kind for d in duties}
    # One outlet may still contain both motion and a peer release. An
    # incomplete set of local feedback bindings cannot establish unanimity.
    if len(exits) > 1 and kinds == {'动作'} and not unresolved and any(
            e.get('signals') and not (e.get('phase_plan') or {}).get('phases')
            and any(c.get('same_site') for c in e.get('port_candidates', ())) for e in exits):
        return provisional('各出口均有机构指令，部分出口还含关联许可，完成反馈尚未全部绑定',
                           kind='动作', rule='partial_completion').with_review('各出口的动作与等待边界待核')
    if len(kinds) == 1 and not unresolved:
        kind = next(iter(kinds))
        level = ('待核' if kind not in KINDS else '暂定' if any(d.level == '暂定' for d in duties) else
                 '工时口径' if any(d.level == '工时口径' for d in duties) else '源码逻辑')
        duty = Duty(kind, f'起始步的 {len(exits)} 个源码出口归属一致' if kind in KINDS
                    else f'起始步的 {len(exits)} 个出口均缺少分类依据', level,
                    rule='all_exits',
                    candidates=tuple(k for k in KINDS if any(k in d.candidates for d in duties)))
    else:
        known = kinds.intersection(KINDS)
        choices = known.union(k for d in duties for k in d.candidates)
        duty = unassigned('实际写点未锁定，须沿候选出口分别核对职责', 'competing_duties',
                          choices=choices, branch=len(exits) > 1)
    issue = ('还有未解析的写步出口' if unresolved else
             '各出口承担不同职责，本次实际出口待核' if len(kinds) > 1 else
             '具体放行路径待核' if any(d.review for d in duties) else '')
    return duty.with_review(issue)
