"""Render one wait interval per visit and the decision interval starting at that same leave."""
from collections import defaultdict
import json
from pathlib import Path

from openpyxl.cell import Cell
from openpyxl.styles import Font, PatternFill
from openpyxl.worksheet.hyperlink import Hyperlink

from plc_trace.analysis.step_duty import Duty
from plc_trace.trace.process_visits import PLAN_FILE, VISIT_FILE


def read_stages(run, evidence=None):
    path = Path(run) / PLAN_FILE
    if not path.is_file():
        return {}
    plans = json.loads(path.read_text(encoding='utf-8'))['plans']
    from plc_trace.description.hmi_delivery import records
    from plc_trace.trace.branch_report import step_id
    terminology = records(run)
    for plan in plans.values():
        parent = plan['parent']
        if note := terminology.get(parent['id']):
            parent['hmi'] = note
            if note.get('annotation_conflict') or note.get('outlet_display'):
                continue
        # A visit can span multiple trace endpoints. Only reuse wording for
        # the same unique source write, never for one of the decision arms.
        info = (evidence or {}).get(step_id(plan['label']), {})
        wording = info.get('named_wording')
        if (wording and info.get('description_refs') == [parent['id']]
                and wording['original'] == parent['heading']):
            parent['named_wording'] = wording
    return plans


def stage_descriptions(plan):
    parent = plan['parent'].get('named_wording', {}).get('text') or plan['parent']['heading']
    if not parent:
        parent = '等待' + ('、'.join(plan['signals']) or '本步放行条件')
    if note := plan['parent'].get('hmi'):
        from plc_trace.description.hmi_delivery import describe
        parent = describe(parent, note)
    region = plan['decision']
    if not region:
        return parent, ''
    heads, nexts = {}, defaultdict(set)
    for edge in region['writes']:
        if edge['heading']:
            heads[edge['start']] = edge['heading']
        nexts[edge['start']].add(edge['end'])
    checks = [heads[v] for v in region['retry'] if v in heads and len(nexts[v]) > 1]
    back = [heads[v] for v in region['retry'] if v in heads and len(nexts[v]) == 1
            and any(len(nexts[n]) > 1 for n in nexts[v])]
    items = list(dict.fromkeys(checks)) or ['条件复核']
    if back:
        items.append('重试时' + '、'.join(dict.fromkeys(back)))
    options = region['options']
    labels = list(dict.fromkeys(o['label'] for o in options))
    items.append('选择' + '或'.join(labels) if all(labels) else region['heading'])
    return parent, '，'.join(items)


def decision_boundary(plan, *, manual):
    if manual:
        targets = plan['reference_targets']
        timing = plan['reference_time']
        observed = plan['trace']['reference_status'].get('observed', 0)
        note = (f"按本次访问首次采到人工终值计时。共命中 {observed} 次，"
                f"{timing['count']} 次可计时，{timing['same_window']} 次与起点同窗。")
    else:
        targets = [w['end'] for w in plan['decision']['options']]
        timing = plan['decision_time']
        note = f"按本次访问的源码选择写点计时，共 {timing['count']} 次。"
    end = ' OR '.join(f"{plan['channel']}={value}" for value in dict.fromkeys(targets))
    return end, timing, note


def stage_rows(plan):
    total = plan['trace']
    label, tag = plan['label'], plan['id']
    end = f'NOT ({label})'
    descriptions = stage_descriptions(plan)
    parent = plan['parent']
    chain = (f"访问组 {tag}。{parent['scope']} L{parent['line']}，{parent['id']}。\n"
             f"正常写入 {parent['start']} → {parent['end']}。{parent['guard']}\n"
             f"完整访问 {plan['parent_time']['count']} 次，左截断 {total['left_censored']} 次，右截断 {total['right_censored']} 次。"
             "逐次事件见「步序访问」，采样端点见「实测跳变」。")
    base = {'动作': '等待', '描述来源': '源码逻辑', '等待位标识（1：等待步）': 1, 'wait_role': '等待', 'level': '源码逻辑'}
    duty = parent['duty']
    decision = Duty(**duty)
    wait = decision.confirmed_wait
    parent_kind = {'动作': decision.display_kind,
                   'state': decision.state, 'rule': decision.rule, 'choices': decision.candidates,
                   'pending': decision.text() if decision.level in ('暂定','待核') else '',
                   'duty_note': decision.text(), '等待位标识（1：等待步）': 1 if wait else None,
                   'wait_role': '等待' if wait else '', 'level': duty['level']}
    fact = parent.get('outlet_reading') or {}
    if fact.get('wording_refs'):
        parent_kind['描述来源'] = '注释+逻辑'
    if fact.get('rule') in ('external_task', 'stable_feedback', 'peer_change', 'signal_handoff', 'timed_release'):
        from plc_trace.description.trace_description_report import annotation_evidence_text
        chain += '\n' + annotation_evidence_text(dict(outlet_reading=fact, description_refs=[parent['id']]))
    if wording := parent.get('named_wording'):
        from plc_trace.description.named_wording import naming_evidence
        chain += '\n' + naming_evidence(wording)
    if note := parent.get('hmi'):
        from plc_trace.description.hmi_delivery import evidence_text
        chain += '\n' + evidence_text(note)
        parent_kind['描述来源'] = parent_kind.get('描述来源', base['描述来源']) + '+HMI'
    chain += '\n动作分类 ' + decision.text()
    yield {**base, **parent_kind, '动作描述': descriptions[0], '开始标签': label, '结束标签': end,
           '时长（ms）': plan['parent_time']['median'], 'link': tag,
           '备注': '按本次步号满足至首次不满足配对计时。', '证据链': chain}
    if region := plan['decision']:
        target, timing, note = decision_boundary(plan, manual=bool(plan.get('use_reference_end')))
        proof = '、'.join(f"{w['start']}→{w['end']} {w['id']} L{w['line']}" for w in region['options'])
        yield {**base, '动作描述': descriptions[1], '开始标签': end,
               '结束标签': target, '时长（ms）': timing['median'],
               'link': tag + '/choice', '备注': note,
               '证据链': f"访问组 {tag}。起点复用上一行本次结束样点。\n{proof}。{note}"}


def append(sheet, values):
    cells = [Cell(sheet, value=v) for v in values]
    for cell in cells:
        if isinstance(cell.value, str):
            cell.data_type = 's'
    sheet.append(cells)


def format_sheet(sheet, widths):
    for cell, width in zip(sheet[1], widths):
        cell.fill = PatternFill('solid', fgColor='FFCCFFFF')
        cell.font = Font(bold=True)
        sheet.column_dimensions[cell.column_letter].width = width
    sheet.freeze_panes = 'C2'
    sheet.auto_filter.ref = sheet.dimensions


STATUS = {
    'normal_write_supported': '正常写点获端点支持', 'writer_unresolved': '离步已见，写入来源待辨',
    'boundary_unobserved': '已见后续步，选择时刻未采到', 'path_unresolved': '后续路径待辨',
    'off_local_path': '后续值无已知局部路径', 'parent_reentered': '再次进入父步', 'span_ended': '连续采集结束',
    'sampled': '跨样点计时', 'same_window': '起止同窗',
    'sampled_choice': '选择写点获采样支持', 'observed': '已采到', 'censored': '采集截断',
    'not_observed_in_visit': '本次窗口未采到', 'required_on_normal_local_paths': '源码正常路径必经，现场未采到',
}


def write_sheets(book, run, plans, links):
    if not plans:
        return
    sheet = book.create_sheet('工艺阶段')
    append(sheet, ['访问组', '父步', '职责', '起步', '目标', '源码原注或分支', '完整条件或依据', '程序段',
                   'XML行', '写点ID', '计时次数', '中位数ms'])
    anchors = {}
    for plan in plans.values():
        ident, label = plan['id'], plan['label']
        region = plan['decision']
        writes = [('等待完成', plan['parent'])]
        if region:
            writes.extend(('复核或重试' if w['start'] in region['retry'] else '复核前置', w) for w in region['writes'])
            writes.extend(('流程选择', w) for w in region['options'])
        for role, w in writes:
            timing = plan['parent_time'] if role == '等待完成' else {}
            append(sheet, [ident, label, role, w['start'], w['end'], w.get('label') or w['heading'], w['guard'],
                           w['scope'], w['line'], w['id'], timing.get('count'), timing.get('median')])
            if role == '等待完成':
                anchors[ident] = sheet.max_row
        if region:
            for manual in ([False, True] if 'reference_time' in plan else [False]):
                target, timing, note = decision_boundary(plan, manual=manual)
                append(sheet, [ident, label, '人工终值' if manual else '源码选择写点', f'NOT ({label})', target,
                               stage_descriptions(plan)[1], note, None, None, None, timing['count'], timing['median']])
                if manual == bool(plan.get('use_reference_end')):
                    anchors[ident + '/choice'] = sheet.max_row
        for signal, writers in plan.get('writers', {}).items():
            for w in writers:
                append(sheet, [ident, label, '握手信号写入', w['step'], str(w.get('value')), signal, w['guard'],
                               w['source']['scope'], w['source'].get('source_line')])
        for step, effects in (region or {}).get('effects', {}).items():
            for e in effects:
                append(sheet, [ident, label, '复核路径指令', int(step), e['target'], e['kind'], e['guard'],
                               e['source']['scope'], e['source'].get('source_line')])
        for w in plan['unpaired']:
            append(sheet, [ident, label, w['写点核对'], w['上游起步候选'], w['写入目标值'], None,
                           w['门控或待核原因'], w['程序段'], w['XML行']])
    for key, row in anchors.items():
        cell = links.get(key)
        if cell is not None and cell.hyperlink is None:
            cell.hyperlink = Hyperlink(ref=cell.coordinate, location=f"'工艺阶段'!A{row}")
    format_sheet(sheet, [22, 30, 18, 14, 14, 39, 82, 40, 12, 24, 12, 15])
    sheet = book.create_sheet('步序访问')
    heads = ['访问组', '访问ID', '采集ID', '控制器', '步号', '起始样点', '结束样点', '首个退出值',
             '父步时长ms', '父步下界ms', '父步上界ms', '离步事件', '判断开始事件', '离步来源',
             '首个后续步', '后续样点', '后续观测差ms', '源码候选分支', '判断计时状态', '判断时长ms',
             '人工终点核对', '采到的人工终值', '左截断', '右截断', '人工终点样点', '到人工终点时长ms', '人工终点计时状态']
    append(sheet, heads)
    widths = [21,22,20,28,9,13,13,13,15,15,15,26,26,19,13,13,16,46,22,15,23,17,10,10,16,20,22]
    with (Path(run) / VISIT_FILE).open(encoding='utf-8') as stream:
        for i, line in enumerate(stream):
            r = json.loads(line)
            entry, leave, timing = (r[n] or {} for n in ('entry', 'leave', 'parent_time'))
            d = r.get('decision', {})
            out, ref = d.get('first_outside', {}), d.get('reference', {})
            if i and i % 1048575 == 0:
                format_sheet(sheet, widths)
                sheet = book.create_sheet('步序访问')
                append(sheet, heads)
            append(sheet, [r['plan'], r['id'], r['recording'], r['channel'], r['step'], entry.get('index'),
                           leave.get('index'), leave.get('to'), timing.get('ms'), timing.get('lower_ms'), timing.get('upper_ms'),
                           leave.get('id'), d.get('start_event'), STATUS.get(leave.get('cause')), out.get('value'), out.get('index'),
                           out.get('offset_ms'), '、'.join(out.get('paths', ())), STATUS.get(d.get('status')), (d.get('time') or {}).get('ms'),
                           STATUS.get(ref.get('status')), ref.get('value'), int(r['left_censored']), int(r['right_censored']),
                           ref.get('index'), ref.get('time', {}).get('ms'), STATUS.get(ref.get('time', {}).get('status'))])
    format_sheet(sheet, widths)
