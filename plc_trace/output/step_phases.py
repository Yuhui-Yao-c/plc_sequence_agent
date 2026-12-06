"""Render source phases and measured coverage alongside the parent workbook."""
import csv
import json
from pathlib import Path
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, PatternFill
from openpyxl.worksheet.hyperlink import Hyperlink

from plc_trace.analysis.phase_coverage import COVERAGE_FILE, FIELDS as COVERAGE_FIELDS, UNPAIRED_FILE, UNPAIRED_FIELDS
from plc_trace.analysis.step_phases import capture_boundaries
from plc_trace.trace.phase_replay import PLAN_FILE, association

STATUS = dict(participation_changed='选用的动作在驻留内切换', sampled='边界已采到', already_ready='无需追加等待', same_window='同采样窗，先后未辨',
              exit_window='放行只定位到离步采样窗', owner_unverified='同一反馈的其他写点未排除',
              concurrent_writer='同一反馈有其他写点使能', missing_signal='缺少同步信号', boundary_not_seen='驻留内未见完整边界',
              sample_gap='采样有缺口', signal_withdrawn='信号中途撤销', enable_interrupted='使能中断或待核',
              stale_feedback='入步高电平归属待核', unobserved_source_exit='仅有源码路径')
COLUMNS = [('父步序', 33), ('源码出口', 33), ('阶段', 8), ('动作', 9), ('动作描述', 43),
           ('时长中位数（ms）', 18), ('有效计时次数', 16), ('直接出口完整次数', 19), ('跨步父记录次数', 18),
           ('开始标签', 54), ('结束标签', 63), ('完整放行条件', 64), ('缺采信号或待核原因', 55),
           ('计时判定', 31), ('证据位置', 58), ('分支ID', 25), ('阶段ID', 31), ('同一反馈的其他写点', 58),
           ('阶段有效开始条件', 62), ('阶段有效结束条件', 62)]


def read_phase_plans(run, labels=None):
    path = Path(run) / PLAN_FILE
    if not path.is_file():
        return {}
    plans = json.loads(path.read_text(encoding='utf-8'))['branches']
    from plc_trace.description.hmi_delivery import records, describe
    terminology = records(run)
    for plan in plans.values():
        parent = f"{plan['channel']}={plan['step']}", f"{plan['channel']}={plan['to']}"
        start, end = (labels or {}).get(plan['branch'], parent)
        phases = plan['phases']
        if phases and (phases[0].get('capture_start') != start or phases[-1].get('capture_end') != end):
            plan['phases'] = list(capture_boundaries(plan, start, end))
        for phase in plan['phases']:
            if note := terminology.get(phase['id']):
                phase['hmi'] = note
                phase['description'] = describe(phase['description'], note)
    return plans


def has_split(plan):
    return (not plan.get('review') and {p['kind'] for p in plan['phases']} == {'动作', '等待'})


def restore_first_hops(rows, run):
    """Older observation ledgers retain the routes but predate the first-hop column."""
    if not rows or '首个源码分支' in rows[0]:
        return
    from plc_trace.trace.branch_report import EVIDENCE_FILE, number
    path = Path(run) / EVIDENCE_FILE
    if not path.is_file():
        return
    origins = {(o['channel'].casefold(), o['start'], o['end']): o
               for o in json.loads(path.read_text(encoding='utf-8')).get('observations', ())}
    for row in rows:
        key = (row['控制器'].casefold(), *(number(row[k].rsplit('=', 1)[1]) for k in ('开始标签', '结束标签')))
        ident, _ = association(dict(origin=origins.get(key, {}), branch=row.get('分支ID'),
                                    state=row.get('分支判定'), unresolved=row.get('待核写入'),
                                    pending_exits=row.get('待核出口')))
        row['首个源码分支'] = ident or ''


def phase_evidence(plan, phase):
    source = plan['source']
    lines = [f"{plan['branch']} · {source['scope']} · XML {source['source_line']}",
             f"完整出口条件 {plan['exit_guard']}", f"阶段使能 {phase['start']}", f"阶段完成 {phase['end']}"]
    if note := phase.get('hmi'):
        from plc_trace.description.hmi_delivery import evidence_text
        lines.append(evidence_text(note))
    if phase['role'] == 'after':
        lines.append('追加等待计至独立许可满足。后续写步的扫描时间及其他门控耗时留在父记录。')
    if phase['kind'] == '动作':
        for cmd in plan['commands']:
            proof = '、'.join(str(i['line']) for i in cmd['proof'])
            lines.append(f"{cmd['call']} · XML {cmd['source']['source_line']} → {cmd['feedback']}"
                         + (f' · 功能块定义行 {proof}' if proof else ''))
    else:
        for signal, writers in plan.get('writers', {}).items():
            for w in writers:
                lines.append(f"{signal} · {w['controller']}={w['step']} · {w['operation']} · XML {w['source']['source_line']}")
        for expression, release in plan.get('releases', {}).items():
            if release['kind']=='on_delay':
                lines.append(f"{expression} · TON {release['preset']} · 输入 {release['input']} · XML {release['source']['source_line']}")
            elif release['kind']=='input_response':
                lines.append(f"反馈条件 {expression}。反向监视 {release['monitor']['signal']} · XML {release['monitor']['source']['source_line']}")
                for ref in release['mapping']:
                    lines.append(f"{ref['signal']} ← {ref.get('address') or ref['source']} · XML {ref['line']}" +
                                 (f" · ST 第 {ref['st_line']} 行" if 'st_line' in ref else ''))
    return '\n'.join(lines)


def timing_note(plan, phase):
    parts = [f"{STATUS.get(s, s)} {v} 次" for s, v in phase.get('status', {}).items()]
    if plan.get('missing'):
        parts.append('缺采 ' + '、'.join(plan['missing']))
    return '。'.join(parts) or '无可归属的完整访问'


def write_phase_sheet(book, run, parent_cells, plans=None):
    if plans is None:
        plans = read_phase_plans(run)
    if not plans and not (Path(run) / PLAN_FILE).is_file():
        return
    from plc_trace.output.time_breakdown import FILLS, _cell
    sheet = book.create_sheet('步内拆解')
    for col, (name, width) in enumerate(COLUMNS, 1):
        c = _cell(sheet, 1, col, name)
        c.fill = FILLS['表头']
        sheet.column_dimensions[c.column_letter].width = width
    sheet.freeze_panes = 'F2'
    sheet['F1'].comment = Comment('仅汇总可计时的完整访问。同窗未辨的上下界保存在逐次台账。父步停留单独统计。', 'PLC Trace')
    sheet['I1'].comment = Comment('实测跳过中间步，仅能由源码关联首个出口。这些父记录的时长留在实测跳变表。', 'PLC Trace')
    for p in sorted(plans.values(), key=lambda p:(p['channel'].casefold(),p['step'],p['to'],p['branch'])):
        row = sheet.max_row+1
        if p['branch'] in parent_cells:
            cell = parent_cells[p['branch']]
            cell.hyperlink = Hyperlink(ref=cell.coordinate, location=f"'步内拆解'!A{row}", display=cell.value)
        parent = f"{p['channel']}={p['step']}"
        destination = f"{p['channel']}={p['to']}"
        site = p['source']
        source = f"{site['scope']} · XML {site['source_line']}"
        other = [f"{w['source']['scope']} · XML {w['source']['source_line']} · {w['guard']}"
                 for c in p.get('commands', ()) for w in c.get('other_writers', ())]
        phases = p['phases'] or [{}]
        for n, phase in enumerate(phases, 1):
            states = phase.get('status', {})
            results = '、'.join(f'{STATUS.get(s,s)} {v} 次' for s,v in states.items())
            details = '、'.join(p['review'] or p.get('missing', ()))
            if not results and not details:
                results = '无可归属的完整访问'
            evidence = phase_evidence(p, phase) if phase else source
            values = [parent, destination, n if phase else None, phase.get('kind'), phase.get('description'),
                      phase.get('median_ms'), phase.get('timed'), p['visits'].get('direct',0),
                      p['visits'].get('source_first_hop',0), phase.get('capture_start'), phase.get('capture_end'), p['exit_guard'],
                      details, results, evidence, p['branch'], phase.get('id'), '\n'.join(other), phase.get('start'), phase.get('end')]
            row = sheet.max_row+1
            if phase.get('id') in parent_cells:
                cell = parent_cells[phase['id']]
                cell.hyperlink = Hyperlink(ref=cell.coordinate, location=f"'步内拆解'!A{row}", display=cell.value)
            for col, value in enumerate(values, 1):
                cell = _cell(sheet, row, col, value)
                if col in (5, 10, 11, 12, 13, 14, 15, 18, 19, 20):
                    cell.alignment = Alignment(horizontal='left', vertical='center', wrap_text=True)
                if col == 4 and value == '等待':
                    cell.fill = PatternFill('solid', fgColor='FFFFE699')
                if col == 6:
                    cell.number_format = '0.####'
            if phase.get('kind') == '动作' and p.get('commands'):
                text = '\n'.join(c['ready_when'] for c in p['commands'] if c['ready_when'])
                if text:
                    sheet.cell(row,11).comment = Comment('本次目标的重新确认条件\n'+text, 'PLC Trace')
            sheet.row_dimensions[row].height = 64
    sheet.auto_filter.ref = sheet.dimensions


def write_coverage_sheet(book, run):
    write_audit_sheet(book, Path(run) / COVERAGE_FILE, '拆分核对', COVERAGE_FIELDS,
                     (27, 32, 11, 11, 12, 24, 60, 48, 56, 40, 54, 50, 86, 46, 12))
    write_audit_sheet(book, Path(run) / UNPAIRED_FILE, '未成对写点', UNPAIRED_FIELDS,
                     (33, 21, 16, 25, 88, 50, 13, 32))


def write_audit_sheet(book, path, title, fields, widths):
    if not path.is_file():
        return
    from plc_trace.output.time_breakdown import FILLS, _cell
    sheet = book.create_sheet(title)
    for col, (field, width) in enumerate(zip(fields, widths), 1):
        cell = _cell(sheet, 1, col, field)
        cell.fill = FILLS['表头']
        sheet.column_dimensions[cell.column_letter].width = width
    with path.open(encoding='utf-8-sig', newline='') as stream:
        for number, row in enumerate(csv.DictReader(stream), 2):
            for col, key in enumerate(fields, 1):
                value = row[key]
                cell = sheet.cell(number, col)
                if key in ('起步', '目标步', 'XML行', '写入目标值') and value.lstrip('-').isdigit():
                    cell.value = int(value)
                else:
                    cell.value = value
                    cell.data_type = 's'
    sheet.auto_filter.ref = sheet.dimensions
    sheet.freeze_panes = 'F2'
