"""Account for every concrete source exit, including exits without a bound phase plan."""

import re

from plc_trace.analysis.boundary_logic import FALSE, compatible
from plc_trace.analysis.wait_conditions import factor, required
from plc_trace.source.source_expressions import source_condition

UNPAIRED_FILE = 'trace_unpaired_writes.csv'
UNPAIRED_FIELDS = ('控制器', '上游起步候选', '写入目标值', '写点核对', '门控或待核原因', '程序段', 'XML行', '节点')
COVERAGE_FILE = 'trace_phase_coverage.csv'
FIELDS = ('分支ID', '控制器', '起步', '目标步', '本次主表', '拆分核对', '依据或待核原因',
          '本步调用', '动作完成条件', '动作前许可', '动作后许可', '其余门控', '完整出口条件', '程序段', 'XML行')


def coverage_record(channel, step, exit):
    plan = exit.get('phase_plan') or {}
    calls = [e for e in exit['compatible_effects'] if e['role'] in ('actuator_command', 'source_call')]
    reasons = plan.get('review', ())
    feedback = plan.get('done', '')
    fact = exit.get('reading') or {}
    requests = fact.get('pairs', ())
    if len(plan.get('phases', ())) > 1:
        verdict, reason = '已拆分', '动作反馈及独立放行均已绑定'
    elif reasons:
        verdict, reason = '拆分待核', '、'.join(reasons)
    elif plan.get('process_hold'):
        verdict, reason = '持续动作', fact['basis']
    elif feedback:
        if plan.get('remaining') != 'TRUE':
            verdict, reason = '附加门控待核', '已绑定本步反馈，其余门控是否构成独立等待尚无证明'
        else:
            verdict, reason = '仅动作边界', '出口已由本步命令使能及完成反馈解释'
    elif fact.get('rule') == 'device_command':
        verdict, reason = '设备发令', fact['basis']
    elif fact.get('rule') == 'external_task':
        verdict = '第三方动作'
        reason = fact['basis'] + '。设备回执 ' + '、'.join(t['accepted'] for t in fact['tasks'])
    elif requests:
        verdict, reason = '仅动作边界', fact['basis']
    elif fact.get('rule') == 'publish_permission':
        verdict, reason = '发布许可', fact['basis']
    elif exit['classification'] == 'decision':
        verdict, reason = '逻辑判断', exit['duty']['basis']
    elif fact.get('kind') == '等待':
        verdict, reason = '等待出口', fact['basis']
    elif fact.get('rule') == 'data_handoff':
        verdict, reason = '数据交接', fact['basis']
    elif calls:
        verdict, reason = '完成边界待核', '本步有调用，未证明其完成反馈构成此出口的必要边界'
    elif exit['classification'] == 'wait':
        verdict, reason = '等待出口', '已识别等待，本出口未绑定执行器动作'
    elif exit['compatible_effects']:
        verdict, reason = '仅见写入或其他指令', '未绑定本步命令与完成反馈'
    else:
        verdict, reason = '未见本步调用', '在此出口的兼容路径上未识别本步调用'
    if feedback and not plan.get('phases') and not reasons:
        raise ValueError('已绑定完成条件的出口缺少阶段或待核原因')
    call_sites = [f"{e['kind']} @ {e['source']['source_line']}" for e in calls]
    if requests:
        call_sites.extend(f"{p['request']} @ {p['source']['source_line']}" for p in requests)
        feedback = ' AND '.join(p['feedback'] for p in requests)
    return {'分支ID': exit['id'], '控制器': channel, '起步': step, '目标步': exit['to'],
            '拆分核对': verdict, '依据或待核原因': reason,
            '本步调用': '、'.join(call_sites),
            '动作完成条件': feedback, '动作前许可': plan.get('before', ''), '动作后许可': plan.get('after', ''),
            '其余门控': plan.get('remaining', ''), '完整出口条件': plan.get('exit_guard') or exit['guard'],
            '程序段': exit['source']['scope'], 'XML行': exit['source']['source_line']}


def unpaired_writes(index):
    """Retain discovered cursor writes that never became a concrete transition."""
    # An unused array member can have reset writes but no transition at all.
    # Preserve its identity in the write audit without admitting it as a step.
    def array_shape(name):
        return re.sub(r'\[(-?\d+(?:,-?\d+)*)\]',
                      lambda m: '[' + ','.join('*' for _ in m[1].split(',')) + ']', name.casefold())
    families = {array_shape(name) for name in index.channels if '[' in name}
    def audited(name):
        return name.casefold() in index.channels or ('[' in name and array_shape(name) in families)
    def key(channel, site):
        return channel.casefold(), site.get('scope'), site.get('source_line'), site.get('node'), site.get('offset')
    paired = {(*key(edge.channel, edge.site), edge.end) for edge in index.index.writes.values()}
    rows = {}
    def record(channel, site, starts, target, status, detail):
        if not audited(channel):
            return
        identity = (*key(channel, site), target)
        if identity in paired or identity in rows:
            return
        if channel.casefold() not in index.channels:
            detail = '同一步号数组中的成员，未定位到成对出口。' + detail
        rows[identity] = {'控制器': index.channels.get(channel.casefold(), channel), '上游起步候选': '、'.join(map(str,starts)),
            '写入目标值': target, '写点核对': status, '门控或待核原因': detail, '程序段': site['scope'],
            'XML行': site.get('source_line'), '节点': site.get('node', '')}
    for site in index.raw_move_sites:
        name = index.address(site['variable'], site)
        if not audited(name) or (*key(name, site), site['target']) in paired:
            continue
        starts = site['starts']
        status = '门控待核' if starts else '未限定具体起步'
        if site['target'] is None:
            status = '动态写入目标'
        if site['guard']:
            gate = factor(source_condition(site['guard']))
            if gate == FALSE or any(('eq', site['variable'].casefold(), step) in required(gate)
                                    and not compatible(gate, site['variable'], step, check_remaining=True)
                                    for step in starts):
                status = '门控恒假'
        detail = '。'.join(t for t in (site['guard'], site['issue']) if t)
        record(name, site, starts, site['target'], status, detail)
    for (name, dest), sites in index.index.entries.items():
        for site in sites:
            record(name, site, (), dest, '未限定具体起步', site.get('guard', ''))
    for (name, start), sites in index.index.unresolved.items():
        for site in sites:
            record(name, site, () if start is None else (start,), None, '动态写入目标或写点待核',
                   site.get('reason') or site.get('guard') or '')
    return sorted(rows.values(), key=lambda r:(r['控制器'].casefold(), r['XML行'] or 0, r['节点'] or ''))
