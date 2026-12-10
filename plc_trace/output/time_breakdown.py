"""Render the entry-one time breakdown. All row facts are keyed by both Trace labels."""
import csv
import json
import re
from collections import Counter, defaultdict
from copy import copy
from dataclasses import replace
from itertools import groupby
from math import ceil
from pathlib import Path
from unicodedata import east_asian_width

from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter, quote_sheetname
from openpyxl.worksheet.hyperlink import Hyperlink

from plc_trace.analysis.step_duty import DUTY_SCHEMA, KINDS, Duty, exit_duty, unassigned
from plc_trace.description.step_semantics import evidence_lines
from plc_trace.description.dispatch_annotations import annotated_description
from plc_trace.description.trace_description_report import action_text, annotation_evidence_text, annotation_supplement, waiting_role
from plc_trace.output.process_stages import read_stages, stage_rows, write_sheets
from plc_trace.output.step_phases import has_split, phase_evidence, timing_note, write_coverage_sheet, write_phase_sheet
from plc_trace.trace.branch_report import BRANCH_FILE, EVIDENCE_FILE as BRANCH_EVIDENCE, STEP_KINDS_FILE, row_key, step_id
from plc_trace.trace.sample_continuity import GAP_FILE
from plc_trace.trace.trace_source_evidence import EVIDENCE_FILE, RELATION_TEXT


# Widths, palette, freeze and data height follow the BIFF template.
COLUMNS = (
    ('构成要素', 18.796875), ('动作时间', 6.3984375), ('完成时间', 7.19921875),
    ('动作', 16), ('动作描述', 39.3984375), ('描述来源', 10), ('时长（ms）', 15.8984375),
    ('目标时长', 15.8984375), ('开始标签', 24.09765625), ('结束标签', 29),
    ('动作号', 7.19921875), ('同步号', 7.19921875), ('工序号', 12.19921875),
    ('等待位标识（1：等待步）', 16.296875), ('备注', 33.296875), ('证据链', 72),
)
STEP_HEIGHT = 13.2
FONT = Font(name='Microsoft YaHei Light', size=9)
BOLD = Font(name=FONT.name, size=9, bold=True)
RED = Font(name=FONT.name, size=9, bold=True, color='FFFF0000')
THIN = Side(style='thin', color='FF000000')
GRID = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
CENTER = Alignment(horizontal='center', vertical='center')
LEFT = Alignment(horizontal='left', vertical='center')
GROUP = Alignment(horizontal='center', vertical='center', wrap_text=True)
FILLS = {name: PatternFill('solid', fgColor='FF'+color) for name, color in (
    ('表头', 'CCFFFF'), ('端列', 'CC99FF'), ('构成要素', 'FFCC99'),
    ('等待', 'FF0000'), ('暂定', 'FFF2CC'), ('待料', 'FFFF00'), ('堵料', '969696'))}


def _cell(sheet, row, col, value=None):
    cell = sheet.cell(row, col, value)
    if isinstance(value, str):
        cell.data_type = 's'  # A PLC comment starting with '=' is literal source text.
    cell.font, cell.border, cell.alignment = FONT, GRID, CENTER
    return cell


def _width(text):
    return sum(2 if east_asian_width(c) in ('W', 'F') else 1 for c in text)


def _details(book, original, start, end, heading, text):
    if '文本详情' not in book:
        sheet = book.create_sheet('文本详情')
        for idx, (name, width) in enumerate((('主表行', 10), ('开始标签', 34), ('结束标签', 34),
                                             ('字段', 18), ('完整内容', 112)), 1):
            cell = _cell(sheet, 1, idx, name)
            cell.fill = FILLS['表头']
            sheet.column_dimensions[cell.column_letter].width = width
        sheet.freeze_panes = 'A2'
    sheet = book['文本详情']
    first = sheet.max_row + 1
    # Keep long evidence readable within Excel's maximum row height and cell length.
    pieces, lines, height = [], [], 0
    for line in text.split('\n'):
        for pos in range(0, max(1, len(line)), 1000):
            part = line[pos:pos + 1000]
            n = max(1, ceil(_width(part) / 105))
            if lines and height + n > 24:
                pieces.append(('\n'.join(lines), height))
                lines, height = [], 0
            lines.append(part)
            height += n
    pieces.append(('\n'.join(lines), height))
    for row, (piece, height) in enumerate(pieces, first):
        for col, val in enumerate((original.row, start, end, heading, piece), 1):
            cell = _cell(sheet, row, col, val)
            cell.alignment = Alignment(horizontal='left', vertical='center', wrap_text=True)
        back = sheet.cell(row, 1)
        back.hyperlink = Hyperlink(ref=back.coordinate,
                                   location=f'{quote_sheetname(original.parent.title)}!{original.coordinate}')
        sheet.row_dimensions[row].height = min(409, max(20, 15 * height + 5))
    # openpyxl silently cuts a long cell mid-expression. Keep complete lines
    # and an explicit pointer on the main sheet. The linked rows hold all text.
    if heading == '证据链' and len(text.encode('utf-16-le')) > 2 * 32767:
        header = []
        for line in text.splitlines()[:8]:
            if len(line) > 500:
                break
            header.append(line)
        header.append(f'完整证据链见「文本详情」第 {first} 至 {sheet.max_row} 行（点击查看）')
        original.value = '\n'.join(header)
        original.data_type = 's'
    original.hyperlink = Hyperlink(ref=original.coordinate, location=f'{quote_sheetname(sheet.title)}!E{first}',
                                   tooltip='查看完整文本及证据')
    font = copy(original.font)
    font.underline = 'single'
    original.font = font
    if '\n' in text:
        alignment = copy(original.alignment)
        alignment.vertical = 'top'
        original.alignment = alignment


def _header(ws, proc, digest):
    ws.title = '时序拆解'
    ws.sheet_view.zoomScale = 70
    ws.freeze_panes = 'A3'
    ws.sheet_format.defaultRowHeight = STEP_HEIGHT
    for col, (name, width) in enumerate(COLUMNS, 1):
        dim = ws.column_dimensions[get_column_letter(col)]
        dim.width, dim.hidden = width, name in ('动作时间', '完成时间')
        top = _cell(ws, 1, col, {'构成要素': '动作分解', '开始标签': 'tag'}.get(name))
        top.fill = FILLS['构成要素' if name == '构成要素' else '表头']
        cell = _cell(ws, 2, col, name)
        cell.fill = FILLS['端列' if name in ('构成要素', '备注', '证据链') else '表头']
        if name not in ('动作', '动作号', '同步号', '工序号', '等待位标识（1：等待步）'):
            cell.alignment = LEFT
    cols = {name: col for col, (name, _) in enumerate(COLUMNS, 1)}
    for left, right in (('动作时间', '完成时间'), ('开始标签', '结束标签')):
        ws.merge_cells(start_row=1, end_row=1, start_column=cols[left], end_column=cols[right])
    ws.row_dimensions[1].height = ws.row_dimensions[2].height = STEP_HEIGHT
    ws['A1'].comment = Comment(f'{proc}。输入状态对 SHA256 前16位 {digest}。按工位和完整步序变量分块。', 'PLC Trace')
    notes = {'构成要素': '工位标识-源码例程原名。每个完整步序变量独立分块。批注中可查通道和所属源码位置。',
             '动作时间': '模板的独立动作时间。本表记录观测停留时长，见时长（ms）。',
             '完成时间': '多次采集按状态对归并，无法给出单次执行的累计完成时间。',
             '动作描述': '该开始步执行的指令、判断或等待条件。描述来源及源码引用见证据链。',
             '动作': '本机机构执行填「动作」，外部设备承接的具体任务填「第三方动作」，等许可、同步或记忆移交填「等待」，纯判断填「其它」。放行路径及待核依据见备注和证据链。',
             '时长（ms）': '起始步进入和离开均在同一连续采样段内时才计时。显示完整观测的中位数，单位为毫秒。拆行显示阶段自身可计时访问的中位数，缺少同步边界时留空。',
             '目标时长': '目标节拍需要独立的工程定额。',
             '等待位标识（1：等待步）': '「动作」为「等待」时填 1。黄色表示待料，灰色表示堵料，方向依据见证据链。',
             '备注': '只说明本行需要理解或核对的事，例如简短注释指哪个流程、可能的中间步或时长估算。'
                   '空白表示没有额外说明。详细依据见右侧证据链。',
             '证据链': '按起止标签追溯 Trace 跳变、源码写点、阶段边界和描述依据。单击有下划线的单元格阅读完整文本。'}
    for name, note in notes.items():
        ws.cell(2, cols[name]).comment = Comment(note, 'PLC Trace')



def _evidence(pair, desc, info, audits):
    start, end = pair['开始标签'], pair['结束标签']
    obs = f'Trace 观测 {start} → {end}'
    if pair.get('分支ID'):
        obs = f"{pair['本次状态']}　{start} → {end}"
        obs += f"\n源码写点 {pair['分支ID']}　{pair['源码位置']}\n{pair['收录依据']}"
        for ref in info.get('witnesses', ()):
            obs += (f"\n关联实测 {ref['start']} → {ref['end']}，采集 {ref['recording']}，样本 {ref['sample_index']}"
                    + (f"，判断 {ref['decision']}" if ref.get('decision') else ''))
    if count := pair.get('发生次数'):
        obs += f'，出现 {count} 次'
    if pair.get('有效计时次数') not in (None, ''):
        obs += f'，完整计时 {pair["有效计时次数"]} 次'
        for field, reason in [('采集首段未计时次数', '采集开始'), ('缺口后未计时次数', '恢复采样')]:
            if int(pair.get(field) or 0):
                obs += f'，{reason}时已在本步 {pair[field]} 次'
    duration = pair.get('中位数时长ms')
    if duration not in (None, ''):
        obs += f'，起始步停留中位数 {duration} ms'
    if pair.get('估算时长次数') not in (None, '', '0'):
        obs += f'（其中 {pair["估算时长次数"]} 次时长经估算）'
    audit = ' / '.join(name for name in ('trace_jumps.csv', 'trace_segments.csv') if name in audits)
    if 'trace_jumps.csv' in audits and pair.get('样例跳变索引') not in (None, ''):
        capture = pair.get('样例采集ID')
        audit += '，首个跳变' + (f'采集 {capture}，' if capture else '') + f'样本索引 {pair["样例跳变索引"]}'
    relation = RELATION_TEXT.get(pair.get('源码关系'), '源码关系待核')
    if pair.get('状态') == 'trace_observation':
        details = [f'{field}　{pair[field]}' for field in ('分支判定', '跳变来源', '源码步序路径', '所属程序段', '其他写入来源', '分支核对')
                   if pair.get(field)]
        parts = list(filter(None, [obs, audit, *details]))
        if group := pair.get('同端点工序写点'):
            parts.append(f'工序动作与选项旁路的写点 {group}，各自的放行条件和归属见「源码分支」')
        if candidate := pair.get('同端点候选分支'):
            first = '首个写点已定位' if pair.get('首个源码分支') else '本次首个写点待辨'
            parts.append(f'同端点源码候选 {candidate}。{first}。时长归整段观测，详见源码分支表。')
            parts.extend(filter(None, [pair.get('_candidate_text'), pair.get('_candidate_guard')]))
        if pair.get('分支核对'):
            parts.append('逐次首写点依据见 trace_branch_events.csv，可按采集ID、变量与样本索引核对')
        parts.append('动作描述对应开始标签 ' + start)
    else:
        loc = '，'.join(s for s in (pair.get('证据POU'), pair.get('证据节点')) if s)
        parts = [obs, audit or '观测依据仅有状态对 CSV，跳变和稳定段台账缺失', relation + (f'〔{loc}〕' if loc else '')]
        if EVIDENCE_FILE in audits:
            parts.append(f'{EVIDENCE_FILE} → pairs → {start}|||{end}')
        else:
            parts.append('本轮源码证据索引缺失')
        if guard := pair.get('原始条件'):
            parts.append('源码门控 ' + guard)
        if path := info.get('candidate_path'):
            steps = [path[0]['from'], *(edge['to'] for edge in path)]
            parts.append('源码候选路径（中间步未经本次采样确认） ' + ' → '.join(map(str, steps)))
    parts.extend(evidence_lines(info.get('step_semantics')))
    if variables := desc.get('动作变量') or pair.get('动作变量'):
        parts.append('源码动作变量（引用） ' + variables)
    detail = desc.get('证据')
    if detail:
        parts.append(detail)
    elif desc.get('动作描述'):
        parts.append('描述依据 ' + (desc.get('证据引用') or '定位信息未提供，待核'))
    else:
        parts.append('动作描述待核：' + (desc.get('待核原因') or desc.get('描述状态') or '缺少已确认的描述依据'))
    if reasoning := desc.get('推断依据'):
        parts.append((desc.get('证据等级') or '描述推断依据') + '：' + reasoning)
    if supplement := desc.get('注释补充'):
        parts.append('原注补充依据：' + supplement)
    if status := desc.get('描述状态'):
        parts.append('描述状态：' + status)
    annotations = [item for item in pair.get('备注', '').split(' | ') if item and item != relation]
    if annotations:
        parts.append('状态对记录：' + '；'.join(annotations))
    return '\n'.join(parts)


def _channel_sort(name):
    return tuple(int(p) if i % 2 else p for i, p in enumerate(re.split(r'([+-]?\d+)', name.casefold()))), name


def _scope_owner(record, native):
    """Use the outer call site's program/action, or a Sysmac program/section pair."""
    scope = record.get('scope', '')
    if calls := record.get('instance_path'):
        scope = calls[0].get('scope', '')
    program = record.get('program', '')
    if program:
        if scope == program:
            return program, ''
        if scope.startswith(program + '::'):
            return program, scope[len(program) + 2:].split('::', 1)[0]
        return None
    if record.get('source_file') == 'indexed_candidates.csv' and ';' in scope:
        return None  # This inventory can aggregate several source locations.
    if native and scope and '<anonymous>' not in scope:
        # The Sysmac ledger constructs this path from Program and BodyContent
        # ancestors. Other exporters can use the same separator for folders.
        parts = scope.split('::')
        if all(parts):
            return parts[0], '::'.join(parts[1:])
    return None


def _row_owners(info, native_source):
    """Return the starting step's owner and, independently, its selected annotation's owner."""
    if info.get('relation') == 'ambiguous_scope':
        return None, None
    refs = set(info.get('description_refs', ()))
    direct = info.get('direct', ())
    annotations = [n for n in info.get('start_notes', ()) if n.get('id') in refs]
    annotations.extend(e for e in direct if e.get('source_id') in refs)
    # A program that only reads the state must not displace its writer. If
    # competing writers are found at the same level, keep the owner unresolved.
    tiers = (direct or info.get('candidate_path', ())[:1], info.get('start_state_writes', ()),
             info.get('start_commands', ()), annotations)
    records = [record for tier in tiers for record in tier]
    native = native_source or any(r.get('grade', '').startswith('omron_native_') or
                                  r.get('source_file') == 'native_command_evidence.csv' for r in records)
    owners_by_scope = defaultdict(set)
    for record in records:
        if owner := _scope_owner(record, native):
            owners_by_scope[record['scope']].add(owner)

    def unique(tier):
        choices = [owners_by_scope[record.get('scope', '')] for record in tier]
        if choices and all(choices):
            owners = set.union(*choices)
            if len(owners) == 1:
                return owners.pop()
        return None

    return unique(next((tier for tier in tiers if tier), ())), unique(annotations)


def _owner_key(row):
    return row.get('分支ID') or (row['开始标签'], row['结束标签'])


def _observation_owner(row, evidence, owners, native):
    """An unresolved destination need not make the starting routine ambiguous."""
    if row['分支ID']:
        return owners.get(row['分支ID'])
    start = evidence.get(step_id(row['开始标签']), {})
    # These are all source exits of this exact channel/value, including
    # unobserved exits. A title, a sample or an adjacent row is not a writer.
    if start.get('relation') == 'ambiguous_scope' or 'ambiguous_scope' in start.get('source_issues', ()):
        return None
    writes = start.get('start_state_writes')
    if writes:
        return _row_owners({'start_state_writes': writes}, native)[0]
    if row['候选写点'] and not row['其他写入来源']:
        choices = {owners.get(ident) for ident in row['候选写点'].split('、')}
        if len(choices) == 1:
            return choices.pop()
    return None


def _component_blocks(groups, row_owners, stages=None):
    """Split only at a channel or ownership change; retain the existing order of observed pairs."""
    station_blocks = []
    components = {}
    stages, displayed = stages or {}, set()
    for station, rows in groups:
        blocks = []
        channels = sorted(rows.groupby('_步序变量', sort=False), key=lambda group: _channel_sort(group[0]))
        for channel, records in channels:
            pairs = records.fillna('').to_dict('records')
            visible = []
            for pair in pairs:
                label = pair['开始标签'].casefold()
                if label in stages:
                    if label in displayed:
                        continue
                    pair['_visit_stage'] = label
                    displayed.add(label)
                visible.append(pair)
            for owner, batch in groupby(visible, key=lambda p: row_owners.get(_owner_key(p))):
                blocks.append((channel, owner, list(batch)))
        if blocks:
            station_blocks.append((station, blocks))
        for channel, owner, _ in blocks:
            label = station if len(blocks) == 1 else f'{station}\n{channel}'
            scope = ''
            if owner:
                program, routine = owner
                scope = program
                if routine:
                    scope += '::' + routine
                    name = program.rsplit('::', 1)[-1]
                    label = f'{name}_{routine}'
            components[station, channel, owner] = (label, scope)
    counts = Counter(label for label, _ in components.values())
    channel_counts = Counter((label, channel) for (_, channel, _), (label, _) in components.items())
    for key, (label, scope) in components.items():
        station, channel, _ = key
        if counts[label] > 1:
            identifier = (scope or station) if channel_counts[label, channel] > 1 else label
            components[key] = (f'{identifier}\n{channel}', scope)
    return station_blocks, components


def _remark(pair, desc, info, owner, role):
    notes = []
    observation = pair.get('状态') == 'trace_observation'
    if observation:
        notes.append(pair['分支判定'] + '。')
        if decision := pair.get('分支核对'):
            notes.append(decision + '。')
        if path := pair.get('源码步序路径'):
            notes.append(f'源码路径 {path}。')
    if supplement := desc.get('注释补充'):
        if owner and supplement != '例程归属待核':
            program, routine = owner
            notes.append(f'这条注释指「{routine or program.rsplit("::", 1)[-1]}」流程。')
        else:
            notes.append('这条注释所属的流程仍待确认。')
    relation = pair.get('源码关系')
    if relation in ('path_candidate', 'path_via_zero_candidate'):
        via = [str(edge['to']) for edge in info.get('candidate_path', ())[:-1]]
        if via:
            steps = '步 ' + '、'.join(via) if len(via) <= 3 else f'{len(via)} 个中间步'
            notes.append(f'两次采样间可能经过{steps}。')
        else:
            notes.append('两次采样间可能经过其他步。')
    elif relation == 'direct_unverified':
        notes.append('进入结束步的条件尚未核实。')
    elif relation == 'ambiguous_scope':
        notes.append('多个源码位置都可能控制本步，需确认归属。')
    elif relation == 'unresolved':
        notes.append('源码中尚未找到与这次跳变对应的路径。')
    if not desc.get('动作描述'):
        status = desc.get('描述状态')
        notes.append({'B档待处理': '动作描述待补写。', 'B档待修订': '动作描述需重新核对。'}.get(
            status, ('动作描述待核：' + desc['待核原因'] if desc.get('待核原因') else '动作描述缺少可核对的依据。')))
    if role in ('待料', '堵料'):
        direction = '上游供料' if role == '待料' else '下游接料'
        notes.append(f'等待{direction}。' if not desc.get('描述来源', '').startswith('B档')
                     else f'推断为等待{direction}，请核对。')
    if str(pair.get('有效计时次数')) == '0' and pair.get('本次状态') != '本次未观测':
        notes.append('进入本步的时刻未采到，时长留空。')
    if int(pair.get('缺口后未计时次数') or 0):
        notes.append(f'恢复采样后有 {pair["缺口后未计时次数"]} 次仅计跳变，见「采样缺口」。')
    if pair.get('估算时长次数') not in (None, '', 0, '0'):
        notes.append(f'有 {pair["估算时长次数"]} 次停留时长为估算值。')
    return ''.join(notes) or None


def restore_annotation_details(evidence, descriptions):
    """Re-render a saved A-only or older run from its own selected annotations."""
    for key, info in evidence.items():
        text = info.get('description')
        if not text or not info.get('description_source', '').startswith('A档'):
            continue
        start, end = key.split('|||', 1)
        row = descriptions.setdefault((start, end), {})
        if row.get('动作描述') not in (None, '', text) or row.get('描述来源', '').startswith('B档'):
            continue
        role, basis = waiting_role(info, start)
        row.update({'动作描述': text, '描述来源': info['description_source'], '描述状态': '源码注释',
                    '证据': annotation_evidence_text(info), '注释补充': annotation_supplement(info),
                    '等待判定': role, '等待依据': basis})


def _write_sampling_gaps(book, run):
    path = Path(run) / GAP_FILE
    if not path.is_file():
        return  # Re-rendering an older run.
    with path.open(encoding='utf-8') as stream:
        records = json.load(stream)['recordings']
    if not any(r['common_gaps'] or r['channel_gaps'] for r in records):
        return
    ws = book.create_sheet('采样缺口')
    ws.append(['时间为各次采集内的毫秒。两端有样本，中间无连续观测，端点值仅供核对。'])
    ws.merge_cells('A1:K1')
    ws.append(['范围', '采集ID', '通道', '前样本索引', '前样本时间(ms)', '前值', '后样本索引',
               '后样本时间(ms)', '后值', '间隔(ms)', '判据'])
    for record in records:
        rid = record['recording_id']
        for gap in record['common_gaps']:
            ws.append(['全部通道', rid, None, None, gap['left_ms'], None, None, gap['right_ms'],
                       None, gap['duration_ms'], '所有通道均缺少样本的区间'])
        for gap in record['channel_gaps']:
            ws.append(['单通道', rid, gap['channel'], gap['left_index'], gap['left_ms'], gap['left_value'],
                       gap['right_index'], gap['right_ms'], gap['right_value'],
                       round(gap['right_ms'] - gap['left_ms'], 6), gap['reason']])
    for col, width in enumerate([14, 20, 38, 15, 21, 12, 15, 21, 12, 18, 40], 1):
        ws.column_dimensions[get_column_letter(col)].width = width
        cell = ws.cell(2, col)
        cell.fill, cell.font, cell.alignment = FILLS['表头'], BOLD, CENTER
    ws.freeze_panes = 'D3'
    ws.auto_filter.ref = f'A2:K{ws.max_row}'


def _branch_sheet(book, run, kinds):
    path = Path(run) / BRANCH_FILE
    if not path.is_file():
        return
    sheet = book.create_sheet('源码分支')
    fields = ('分支ID', '开始标签', '结束标签', '本次状态', '转移条件', '关联实测跳变', '源码位置', '适用工况',
              '发生次数', '有效计时次数', '中位数时长ms', '动作', '归属依据')
    sheet.append(fields)
    aliases = {'转移条件': '原始条件', '关联实测跳变': '关联实测'}
    numeric = {'发生次数': int, '有效计时次数': int, '中位数时长ms': float}
    with path.open(encoding='utf-8-sig', newline='') as stream:
        for row_index, row in enumerate(csv.DictReader(stream), 2):
            step = kinds.get(row['开始标签'].casefold(), {})
            duty = step.get('exit_kinds', {}).get(row['分支ID'], {}).get('duty')
            if duty:
                decision = Duty(**duty)
                row['动作'] = decision.display_kind + ('（暂定）' if decision.level == '暂定' else '')
                row['归属依据'] = decision.text()
            for col, key in enumerate(fields, 1):
                value = row.get(aliases.get(key, key))
                if value and key in numeric:
                    value = numeric[key](value)
                _cell(sheet, row_index, col, value if value != '' else None)
    for cell in sheet[1]:
        cell.fill = FILLS['表头']
        sheet.column_dimensions[cell.column_letter].width = 54 if cell.value in ('源码位置', '转移条件', '适用工况', '归属依据') else 23
    sheet.freeze_panes = 'D2'
    sheet.auto_filter.ref = sheet.dimensions


def _observation_sheets(book, run, rows, labels, component_width):
    candidates = json.loads((Path(run) / BRANCH_EVIDENCE).read_text(encoding='utf-8'))['candidates']
    fields = ('构成要素', '开始标签', '结束标签', '发生次数', '有效计时次数', '中位数时长ms',
              '分支判定', '样例采集ID', '样例跳变索引', '分支ID')
    for title, selected, headers in (
            ('实测跳变', rows, (*fields, '跳变来源', '源码步序路径', '所属程序段', '其他写入来源', '首个源码分支', '源码唯一次数', '采样支持次数', '首写点待辨次数', '分支核对')),
            ('分支待核', (r for r in rows if r['分支判定'] != '分支已观测' or r['待核出口']),
             (*fields[:7], '跳变来源','源码步序路径','所属程序段','候选写点及位置', '待核出口', '工况核对信号','其他写入来源'))):
        ws = book.create_sheet(title)
        for col, name in enumerate(headers, 1):
            c = _cell(ws, 1, col, name)
            c.fill = FILLS['表头']
            ws.column_dimensions[c.column_letter].width = 68 if name in ('候选写点及位置','源码步序路径','其他写入来源','所属程序段') else 30 if col in (2, 3, 7) else 21
        ws.column_dimensions['A'].width = component_width
        for i, row in enumerate(selected, 2):
            for col, name in enumerate(headers, 1):
                value = row.get(name, '')
                if name == '构成要素':
                    value = labels.get(_owner_key(row), value)
                elif name == '候选写点及位置':
                    items = (candidates[ident] for ident in row['候选写点'].split('、') if ident)
                    value = '\n'.join(filter(None, [*(f"{e['from']} → {e['to']}　{e['location']}" for e in items), row.get('待核写入')]))
                elif name in ('发生次数', '有效计时次数', '中位数时长ms', '样例跳变索引', '源码唯一次数', '采样支持次数', '首写点待辨次数') and value:
                    value = float(value)
                cell = _cell(ws, i, col, value if value != '' else None)
                if name in ('构成要素','候选写点及位置','其他写入来源','源码步序路径','所属程序段'):
                    cell.alignment = Alignment(vertical='top', wrap_text=True)
        ws.freeze_panes = 'D2'
        ws.auto_filter.ref = ws.dimensions


def _origin(desc):
    text, status, source = (desc.get(k, '') for k in ('动作描述', '描述状态', '描述来源'))
    if source.endswith('+HMI'):
        original = _origin({**desc, '描述来源':source.removesuffix('+HMI')})
        return original + '+HMI' if original else ''
    if text and source == 'A档(源码逻辑)':
        return '源码逻辑'
    if text and (status == '源码注释' or (not status and source.startswith('A档') and '注释' in source)):
        return {'A档(注释与分支条件)': '注释+逻辑', 'A档(注释与分支采样)': '注释+采样'}.get(source, '注释')
    if text and source.startswith('B档') and status in ('', 'LLM推断待核验'):
        return 'LLM'
    return ''


def _row_duty(pair, source, plan=None):
    start = pair['开始标签']
    step = source.get(start.casefold(), {})
    if 'fact_schema' in step and step['fact_schema'] != DUTY_SCHEMA:
        return unassigned('旧版分类依据需由当前源码重新生成', 'stale_evidence')
    branch = pair.get('分支ID') or pair.get('首个源码分支')
    production = step.get('production_route')
    if not branch and production:
        group = set((pair.get('同端点工序写点') or '').split('、'))
        if (group != {production['normal'], production['bypass']} or
                pair.get('结束标签', '').casefold() != f"{start.rsplit('=', 1)[0]}={production['target']}".casefold()):
            return unassigned('本次区间尚未绑定至已核对的生产出口或旁路', 'unmatched_interval',
                              branch=True, choices=('其它', '动作'))
        sampled = pair.get('采样归属分支')
        if sampled in group:
            return Duty(**step['exit_kinds'][sampled]['duty']).with_review('该区间全部退出窗口的采样均支持此分支')
        return Duty(**step['duty']).with_review('按生产动作计，时长为整个步号区间，逐次支路见实测记录')
    candidate_id = pair.get('端点唯一源码写点')
    if (not branch and candidate_id and candidate_id == pair.get('同端点候选分支') and step.get('fact_schema') == DUTY_SCHEMA
            and (record := step.get('exit_kinds', {}).get(candidate_id, {}).get('duty'))):
        candidate = Duty(**record)
        target = step['exit_kinds'][candidate_id].get('required_for_target')
        if (target is not None and candidate.level == '源码逻辑' and candidate.kind == '等待'
                and not pair.get('其他写入来源') and not pair.get('待核写入')
                and pair.get('结束标签', '').casefold() == f"{start.rsplit('=', 1)[0]}={target}".casefold()):
            others = '、'.join(map(str, step['exit_kinds'][candidate_id]['competing_targets']))
            return candidate.with_review(f'写入 {target} 必须满足此条件。另有写入 {others} 的分支，执行顺序待核')
        shared = step.get('duty', {})
        if (shared.get('kind') == candidate.kind and shared.get('level') in ('源码逻辑', '工时口径')
                and not pair.get('其他写入来源') and not pair.get('待核写入')
                and all(e.get('duty', {}).get('kind') == candidate.kind and e['duty'].get('level') in ('源码逻辑', '工时口径')
                        for e in step['exit_kinds'].values())):
            return Duty(**shared).with_review('起始步各出口归属一致，本次具体写点待核')
        if candidate.kind in KINDS:
            candidate = replace(candidate, level='暂定', rule='candidate_outlet')
        return candidate.with_review('按该端点唯一源码路径归属，实际写点待核')
    # An exact exit can differ from the shared heading or from another exit
    # with identical endpoints. Never transfer a sibling's classification.
    item = step.get('exit_kinds', {}).get(branch, {}) if branch else step
    if 'duty' in item and step.get('fact_schema') != DUTY_SCHEMA and item['duty'].get('level') == '源码注释':
        duty = unassigned('旧版注释归属需由当前源码重新生成', 'stale_evidence')
    elif 'duty' in item:
        duty = Duty(**item['duty'])
    elif item:
        duty = exit_duty({**item, 'phase_plan': plan} if plan else item, start)
    elif branch:
        duty = unassigned('本写点未匹配到本步的源码依据', 'unmatched_outlet')
    else:
        duty = unassigned('观测起步尚未定位至源码职责', 'unmatched_start')

    if pair.get('首个源码分支') and not pair.get('分支ID') and item:
        duty = replace(duty, basis=f"按起始步首个源码写点 {branch} 归属。{duty.basis}")
    return duty


def _delivery_rows(pair, desc, info, audits, owner, kinds, plan):
    start, end = pair['开始标签'], pair['结束标签']
    if plan and has_split(plan):
        for phase in plan['phases']:
            kind = phase['kind']
            note = timing_note(plan, phase)
            chain = f"阶段 {phase['id']}\n{phase_evidence(plan, phase)}\n有效计时 {phase['timed']} 次。{note}"
            chain = '\n'.join([chain, *evidence_lines(info.get('step_semantics'), kind)])
            yield {'动作': kind, '动作描述': phase['description'], '描述来源': '源码逻辑+HMI' if phase.get('hmi') else '源码逻辑',
                   '时长（ms）': phase['median_ms'], '开始标签': phase['capture_start'], '结束标签': phase['capture_end'],
                   '等待位标识（1：等待步）': 1 if kind == '等待' else None, '证据链': chain,
                   '备注': note, 'link': phase['id'], 'level': '源码逻辑', 'wait_role': '等待' if kind == '等待' else ''}
        return

    duty = _row_duty(pair, kinds, plan)
    if plan and not plan['review'] and len(plan['phases']) == 1:
        duty = Duty(plan['phases'][0]['kind'], '本出口已绑定执行指令和完成反馈', review=duty.review)
    elif plan and plan['review']:
        duty = duty.with_review(*plan['review'])
    kind = duty.display_kind
    role = '等待' if duty.confirmed_wait else ''
    remark = _remark(pair, desc, info, owner, role) or ''
    if pair.get('同端点候选分支') and not pair.get('首个源码分支'):
        remark = '。'.join(filter(None, [remark.rstrip('。'), '该端点的源码写点为候选，时长按两个步号采计']))
    pending = duty.text() if duty.level in ('暂定','待核') else ''
    details = '。'.join(filter(None, [pending, duty.review]))
    if details:
        remark = '。'.join(filter(None, [remark.rstrip('。'), details]))
    duration = pair.get('中位数时长ms', '')
    yield {'动作': kind, '动作描述': desc.get('动作描述') or None, '描述来源': _origin(desc) or None,
           '时长（ms）': float(duration) if duration not in (None, '') else None,
           '开始标签': start, '结束标签': end, '等待位标识（1：等待步）': 1 if role else None,
           '备注': remark or None, '证据链': _evidence(pair, desc, info, audits) + '\n动作分类 ' + duty.text() + ('。' + duty.review if duty.review else ''),
           'link': pair.get('分支ID'), 'wait_role': role, 'level': duty.level, 'state': duty.state,
           'rule': duty.rule, 'choices': duty.candidates,
           'pending': pending, 'duty_note': details, 'route_review': duty.review}


def write_breakdown(groups, descriptions, out, proc, digest, run, evidence, *, observations=None, plans=None):
    book = Workbook()
    sheet = book.active
    _header(sheet, proc, digest)
    branch_mode = observations is not None
    columns = COLUMNS
    if branch_mode:
        sheet['A1'].comment = Comment(f'{proc}。源码分支文件 SHA256 前16位 {digest}。实测次数和时长可逐行核对「实测跳变」。', 'PLC Trace')
    plans = plans or {}
    audits = {name for name in ('trace_jumps.csv', 'trace_segments.csv', EVIDENCE_FILE) if (Path(run) / name).is_file()}
    manifest = Path(run) / 'workflow_manifest.json'
    native_source = False
    if evidence and manifest.is_file():
        with manifest.open(encoding='utf-8-sig') as stream:
            native_source = json.load(stream).get('extraction', {}).get('format') == 'omron_iec61131_10'
    owners, annotation_owners = {}, {}
    for key, info in evidence.items():
        pair_key = key if branch_mode else tuple(key.split('|||', 1))
        owners[pair_key], annotation_owners[pair_key] = _row_owners(info, native_source)
    for row in observations or ():
        owners[_owner_key(row)] = _observation_owner(row, evidence, owners, native_source)
    stages = read_stages(run, evidence) if branch_mode else {}
    kind_file = Path(run) / STEP_KINDS_FILE
    kinds = json.loads(kind_file.read_text(encoding='utf-8')) if kind_file.is_file() else {}
    if (any(s.get('fact_schema', DUTY_SCHEMA) != DUTY_SCHEMA or ('duty' in s and 'fact_schema' not in s) for s in kinds.values())
            or any('duty' not in p['parent'] for p in stages.values())):
        raise ValueError('旧版归属协议可能含默认等待或注释依据，请用原 XML 和 Trace 重新运行 plc_cli.py trace')
    station_blocks, components = _component_blocks(groups, owners, stages)
    longest = max((_width(line) for name, _ in components.values() for line in name.splitlines()), default=0)
    component_width = min(42, max(COLUMNS[0][1], longest + 3))
    sheet.column_dimensions['A'].width = component_width
    # Stage reduction can hide individual pairs from the main sheet. Use
    # the same component identity on their unabridged observation sheets.
    by_channel = defaultdict(set)
    for (_, channel, owner), (name, _) in components.items():
        by_channel[channel.casefold(), owner].add(name)
    component_labels = {}
    for row in observations or ():
        key = _owner_key(row)
        matches = by_channel.get((row['控制器'].casefold(), owners.get(key)), ())
        if len(matches) == 1:
            component_labels[key], = matches
    review_rows = b_rows = measured = 0
    waits, kind_counts, main_sources = Counter(), Counter(), Counter()
    levels, states = Counter(), Counter()
    unresolved_time_rows = 0
    duty_review = []
    route_review_rows = 0
    phase_links = {}
    r = 3
    for station, blocks in station_blocks:
        total = None
        missing_times = 0
        for idx, (channel, owner, records) in enumerate(blocks):
            if idx and channel != blocks[idx - 1][0]:
                for gap in (r, r + 1):
                    sheet.row_dimensions[gap].height = 10
                r += 2
            first = r
            for pair in records:
                start, end = pair['开始标签'], pair['结束标签']
                key = row_key(pair) if branch_mode else (start, end)
                desc = descriptions.get(key, {})
                if pair.get('状态') == 'trace_observation':
                    desc = desc.get('观测描述', {}).get((start,end), desc)
                info = evidence.get(key if branch_mode else f'{start}|||{end}', {})
                if candidate := pair.get('同端点候选分支'):
                    source = evidence.get(candidate, {})
                    text = descriptions.get(candidate, {}).get('动作描述') or annotated_description(source)
                    pair['_candidate_text'] = '候选分支职责 ' + text if text else ''
                    pair['_candidate_guard'] = '候选写点门控 ' + source['site']['guard'] if source.get('site') else ''
                if branch_mode and info.get('description') and not desc.get('描述状态'):
                    # An A-only preparation or older export predates the resolved observation rows.
                    role, ref = waiting_role(info, start)
                    desc = {'动作描述': action_text(annotated_description(info), start), '描述状态': '源码注释',
                            '描述来源': info['description_source'], '证据': annotation_evidence_text(info),
                            '注释补充': annotation_supplement(info), '等待判定': role, '等待依据': ref}
                plan = plans.get(pair.get('分支ID'))
                stage = stages.get(pair.get('_visit_stage'))
                rendered = (stage_rows(stage) if stage else
                            _delivery_rows(pair, desc, info, audits, annotation_owners.get(key), kinds, plan))
                for values in rendered:
                    start, end = values['开始标签'], values['结束标签']
                    origin, role, ms = values['描述来源'], values['wait_role'], values['时长（ms）']
                    if values['动作'] in KINDS:
                        kind_counts[values['动作']] += 1
                    elif values['动作'] != '待核' or values['level'] != '待核':
                        raise ValueError('非法归属或待核状态')
                    levels[values['level']] += 1
                    state = values.get('state', values['level'])
                    states[state] += 1
                    if values['动作'] == '待核':
                        unresolved_time_rows += int(ms is not None)
                    if values['level'] in ('暂定', '待核'):
                        duty_review.append((r, components[station, channel, owner][0], start, end, ms,
                                            values['动作'], state, '、'.join(values.get('choices', ())),
                                            values.get('rule',''), values.get('duty_note','')))
                    route_review_rows += int(bool(values.get('route_review')))
                    base_origin = (origin or '').removesuffix('+HMI')
                    b_rows += int(base_origin == 'LLM')
                    main_sources[origin or '待核'] += 1
                    review_rows += int(bool(values.get('pending')) or
                                       (base_origin != '源码逻辑' and (pair.get('源码关系') != 'direct' or base_origin not in ('注释', '注释+逻辑', '注释+采样'))))
                    if role:
                        waits[role] += 1
                    if ms is None:
                        missing_times += 1
                    else:
                        measured += 1
                        total = (total or 0) + ms
                    for col, (heading, width) in enumerate(columns, 1):
                        value = values.get(heading)
                        cell = _cell(sheet, r, col, value)
                        if heading == '动作' and value and values['link']:
                            phase_links[values['link']] = cell
                        if heading == '动作' and values['level'] == '暂定':
                            # Retain the four machine-readable kinds, show uncertainty in Excel.
                            cell.number_format = ';;;@"（暂定）"'
                            cell.fill = FILLS['暂定']
                        elif heading == '动作' and value == '待核':
                            cell.fill = FILLS['暂定']
                        elif heading == '动作' and value == '等待':
                            cell.fill = FILLS['等待']
                        elif col >= 4 and role in ('待料', '堵料'):
                            cell.fill = FILLS[role]
                        if heading in ('动作时间', '完成时间', '时长（ms）', '目标时长'):
                            cell.number_format = '0.00##'
                        if heading in ('动作描述', '备注', '证据链'):
                            cell.alignment = LEFT
                        if heading == '描述来源' and base_origin == 'LLM':
                            cell.font = RED
                        if heading == '动作' and values.get('duty_note'):
                            cell.comment = Comment(values['duty_note'], 'PLC Trace')
                        if isinstance(value, str) and ('\n' in value or _width(value) > width - 1):
                            _details(book, cell, start, end, heading, value)
                    sheet.row_dimensions[r].height = STEP_HEIGHT
                    r += 1
            # For an unsplit station the template's merged group includes its total.
            last = r if len(blocks) == 1 else r - 1
            name, scope = components[station, channel, owner]
            label = _cell(sheet, first, 1, name)
            label.fill, label.font, label.alignment = FILLS['构成要素'], BOLD, GROUP
            basis = f'源码位置：{scope}' if scope else '这些步序的源码例程尚未确定，保留工位分组。'
            label.comment = Comment(f'工位：{station}\n完整通道：{channel}\n{basis}', 'PLC Trace')
            if last > first:
                sheet.merge_cells(start_row=first, end_row=last, start_column=1, end_column=1)
            needed = sum(max(1, ceil(_width(line) / (component_width - 1))) for line in name.splitlines())
            if needed > last - first + 1:
                _details(book, label, records[0]['开始标签'], records[0]['结束标签'], '构成要素', label.value)
        subtotal = '本工位各行停留中位数之和，不能作为单次循环时间。'
        if missing_times:
            subtotal = f'有 {missing_times} 行缺少完整计时，小计仅含有时长的行。'
        values = {'动作描述': '总时长', '时长（ms）': round(total, 4) if total is not None else None, '备注': subtotal}
        if branch_mode:
            values = {'动作描述': '工位分支汇总', '备注': '各行对应不同工况，时长按分支分别统计。'}
        for col, (heading, _) in enumerate(columns[1:], 2):
            cell = _cell(sheet, r, col, values.get(heading))
            cell.font = BOLD
            if heading == '时长（ms）':
                cell.number_format = '0.00##'
            if heading in ('动作描述', '备注'):
                cell.alignment = LEFT
        if len(blocks) > 1:
            label = _cell(sheet, r, 1, station)
            label.fill, label.font = FILLS['构成要素'], BOLD
        sheet.row_dimensions[r].height = 13.8
        r += 1
    if branch_mode:
        write_phase_sheet(book, run, phase_links, plans)
        write_sheets(book, run, stages, phase_links)
        _observation_sheets(book, run, observations, component_labels, component_width)
        _branch_sheet(book, run, kinds)
        write_coverage_sheet(book, run)
    _write_sampling_gaps(book, run)
    if duty_review:
        ws = book.create_sheet('职责待核')
        ws.append(('主表行', '工位', '开始标签', '结束标签', '时长（ms）', '动作', '证据状态', '候选职责', '判定规则', '依据及待核事项'))
        for item in duty_review:
            ws.append(item)
            ws.cell(ws.max_row, 1).hyperlink = Hyperlink(ref=ws.cell(ws.max_row, 1).coordinate,
                                                        location=f"'时序拆解'!D{item[0]}")
        ws.freeze_panes = 'C2'
        ws.auto_filter.ref = ws.dimensions
        for cell, width in zip(ws[1], (10, 42, 40, 40, 14, 12, 14, 24, 32, 90)):
            cell.fill, cell.font = FILLS['表头'], BOLD
            ws.column_dimensions[cell.column_letter].width = width
    book.save(out)
    return {'rows': sum(levels.values()), 'phase_rows': sum(len(p['phases']) for p in plans.values()
                                                                if has_split(p) and p['phases'][0]['id'] in phase_links),
            'visit_groups': len(stages), 'visit_decisions': sum(bool(s['decision']) for s in stages.values()),
            'main_description_sources': dict(main_sources), 'trace_review_rows': review_rows, 'b_desc_rows': b_rows,
            'trace_duration_backfilled': measured > 0, 'wait_rows': dict(waits),
            'action_kind_rows': dict(kind_counts), 'action_kind_sources': dict(levels),
            'action_kind_states': dict(states), 'action_kind_unassigned_rows': levels['待核'],
            'action_kind_provisional_rows': levels['暂定'],
            'action_kind_unassigned_timed_rows': unresolved_time_rows,
            'action_kind_review_rows': levels['暂定'] + levels['待核'], 'action_kind_route_review_rows': route_review_rows}
