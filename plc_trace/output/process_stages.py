"""Render one wait interval per visit and the decision interval starting at that same leave."""
from collections import defaultdict
import json
from pathlib import Path

from openpyxl.cell import Cell
from openpyxl.styles import Font, PatternFill
from openpyxl.worksheet.hyperlink import Hyperlink

from plc_trace.trace.process_visits import PLAN_FILE, VISIT_FILE


def read_stages(run):
    path = Path(run) / PLAN_FILE
    return json.loads(path.read_text(encoding='utf-8'))['plans'] if path.is_file() else {}


def stage_descriptions(plan):
    parent = plan['parent']['heading']
    if not parent:
        parent = '等待' + ('、'.join(plan['signals']) or '本步放行条件')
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


def stage_rows(plan):
    total = plan['trace']
    label, tag = plan['label'], plan['id']
    leave = f'离开({label})'
    descriptions = stage_descriptions(plan)
    parent = plan['parent']
    chain = (f"访问组 {tag}。{parent['scope']} L{parent['line']}，{parent['id']}。\n"
             f"正常写入 {parent['start']} → {parent['end']}。{parent['guard']}\n"
             f"完整访问 {plan['parent_time']['count']} 次，左截断 {total['left_censored']} 次，右截断 {total['right_censored']} 次。"
             "逐次事件见「步序访问」，采样端点见「实测跳变」。")
    base = {'动作': '等待', '描述来源': '源码逻辑', '等待位标识（1：等待步）': 1, 'wait_role': '等待', 'level': '源码逻辑'}
    yield {**base, '动作描述': descriptions[0], '开始标签': f'进入({label})', '结束标签': leave,
           '时长（ms）': plan['parent_time']['median'], 'link': tag,
           '备注': '按同一次访问计时，离步写入来源见明细。', '证据链': chain}
    if region := plan['decision']:
        dests = ' 或 '.join(dict.fromkeys(f"{w['start']}→{w['end']}" for w in region['options']))
        proof = '、'.join(f"{w['id']} L{w['line']}" for w in region['options'])
        note = (f"可计时 {plan['decision_time']['count']} 次。"
                "正常路径可停留或重试，分支采样和外部写入见「工艺阶段」。")
        yield {**base, '动作描述': descriptions[1], '开始标签': leave,
               '结束标签': f"首次选择({plan['channel']}: {dests})", '时长（ms）': plan['decision_time']['median'],
               'link': tag + '/choice', '备注': note,
               '证据链': f"访问组 {tag}。沿用上一行同一次离步事件。\n{proof}。{note}"}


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
    'sampled_choice': '选择写点获采样支持', 'observed': '已采到', 'censored': '采集截断',
    'not_observed_in_visit': '本次窗口未采到', 'required_on_normal_local_paths': '源码正常路径必经，现场未采到',
}


def write_sheets(book, run, plans, links):
    if not plans:
        return
    sheet = book.create_sheet('工艺阶段')
    append(sheet, ['访问组', '父步', '职责', '起步', '目标', '源码原注或分支', '完整条件或依据', '程序段',
                   'XML行', '写点ID', '计时次数', '中位数ms'])
    for plan in plans.values():
        ident, label = plan['id'], plan['label']
        region = plan['decision']
        writes = [('等待完成', plan['parent'])]
        if region:
            writes.extend(('复核或重试' if w['start'] in region['retry'] else '进入复核', w) for w in region['writes'])
            writes.extend(('流程选择', w) for w in region['options'])
        for role, w in writes:
            timing = plan['parent_time'] if role == '等待完成' else {}
            append(sheet, [ident, label, role, w['start'], w['end'], w.get('label') or w['heading'], w['guard'],
                           w['scope'], w['line'], w['id'], timing.get('count'), timing.get('median')])
            link = ident if role == '等待完成' else ident + '/choice' if role == '流程选择' else None
            if link in links and links[link].hyperlink is None:
                cell = links[link]
                cell.hyperlink = Hyperlink(ref=cell.coordinate, location=f"'工艺阶段'!A{sheet.max_row}")
        if region:
            timing = plan['decision_time']
            append(sheet, [ident, label, '离步后判断', None, region['step'], stage_descriptions(plan)[1],
                          '逐次共享父步退出事件，分支写点获采样支持方可计时。', None, None, None, timing['count'], timing['median']])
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
    format_sheet(sheet, [22, 30, 18, 14, 14, 39, 82, 40, 12, 24, 12, 15])
    sheet = book.create_sheet('步序访问')
    heads = ['访问组', '访问ID', '采集ID', '控制器', '步号', '进入样点', '离开样点', '首个退出值',
             '父步时长ms', '父步下界ms', '父步上界ms', '离步事件', '判断开始事件', '离步来源',
             '首个后续步', '后续样点', '后续观测差ms', '源码候选分支', '判断计时状态', '判断时长ms',
             '人工终点核对', '采到的人工终值', '左截断', '右截断']
    append(sheet, heads)
    widths = [21,22,20,28,9,13,13,13,15,15,15,26,26,19,13,13,16,46,22,15,23,17,10,10]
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
                           STATUS.get(ref.get('status')), ref.get('value'), int(r['left_censored']), int(r['right_censored'])])
    format_sheet(sheet, widths)
