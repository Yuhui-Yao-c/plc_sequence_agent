"""Render source phases and measured coverage alongside the parent workbook."""
import json
from pathlib import Path
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, PatternFill
from openpyxl.worksheet.hyperlink import Hyperlink

from plc_trace.trace.phase_replay import PLAN_FILE

STATUS = dict(sampled='边界已采到', already_ready='无需追加等待', same_window='同采样窗，先后未辨',
              exit_window='放行只定位到离步采样窗', owner_unverified='同一反馈的其他写点未排除',
              concurrent_writer='同一反馈有其他写点使能', missing_signal='缺少同步信号', boundary_not_seen='驻留内未见完整边界',
              sample_gap='采样有缺口', signal_withdrawn='信号中途撤销', enable_interrupted='使能中断或待核',
              stale_feedback='入步高电平归属待核', unobserved_source_exit='仅有源码路径')
COLUMNS = [('父步序', 33), ('源码出口', 33), ('阶段', 8), ('动作', 9), ('动作描述', 43),
           ('时长中位数（ms）', 18), ('有效计时次数', 16), ('直接出口完整次数', 19), ('跨步父记录次数', 18),
           ('开始标签', 54), ('结束标签', 63), ('完整放行条件', 64), ('缺采信号或待核原因', 55),
           ('计时判定', 31), ('证据位置', 58), ('分支ID', 25), ('阶段ID', 31), ('同一反馈的其他写点', 58)]


def write_phase_sheet(book, run, parent_cells):
    path = Path(run)/PLAN_FILE
    if not path.is_file():
        return
    from plc_trace.output.time_breakdown import FILLS, _cell
    plans = json.loads(path.read_text(encoding='utf-8'))['branches']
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
        action_evidence, wait_evidence = [], []
        for cmd in p.get('commands', ()):
            source_lines = '、'.join(str(i['line']) for i in cmd['proof'])
            action_evidence.append(f"{cmd['call']} · XML {cmd['source']['source_line']} · {cmd['feedback']}"
                                   + (f' · 定义行 {source_lines}' if source_lines else ''))
        for name, writers in p.get('writers', {}).items():
            for w in writers:
                wait_evidence.append(f"{w['controller']}={w['step']} · {w['operation']} · XML {w['source']['source_line']}")
        other = [f"{w['source']['scope']} · XML {w['source']['source_line']} · {w['guard']}"
                 for c in p.get('commands', ()) for w in c.get('other_writers', ())]
        phases = p['phases'] or [{}]
        for n, phase in enumerate(phases, 1):
            states = phase.get('status', {})
            results = '、'.join(f'{STATUS.get(s,s)} {v} 次' for s,v in states.items())
            details = '、'.join(p['review'] or p.get('missing', ()))
            if not results and not details:
                results = '无可归属的完整访问'
            evidence = '\n'.join([*(action_evidence if phase.get('kind')=='动作' else wait_evidence), source])
            values = [parent, destination, n if phase else None, phase.get('kind'), phase.get('description'),
                      phase.get('median_ms'), phase.get('timed'), p['visits'].get('direct',0),
                      p['visits'].get('source_first_hop',0), phase.get('start'), phase.get('end'), p['exit_guard'],
                      details, results, evidence, p['branch'], phase.get('id'), '\n'.join(other)]
            row = sheet.max_row+1
            for col, value in enumerate(values, 1):
                cell = _cell(sheet, row, col, value)
                if col in (5, 10, 11, 12, 13, 14, 15, 18):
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
