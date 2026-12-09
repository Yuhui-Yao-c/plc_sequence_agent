# -*- coding: utf-8 -*-
"""v9.28 trace → step-pair extraction.

Reads TwinCAT Scope .trace XML via trace_jump_analyzer, or Sysmac Studio trace
tables and recording directories. Converts adjacent observed jumps into state-transition
pairs for downstream action descriptions and workbook rendering.

Pair construction (single-variable, per-jump):
  For a variable whose value sequence is  0 → 100 → 110 → 120 → 0,
  jumps = [(0→100,ts0),(100→110,ts1),(110→120,ts2),(120→0,ts3)]
  pairs  = [
    (var=0   → var=100, dur=unknown),  # running when the recording began
    (var=100 → var=110, dur=ts1-ts0),
    (var=110 → var=120, dur=ts2-ts1),
    (var=120 → var=0,   dur=ts3-ts2),              # reset exit, kept + flagged
  ]
  Keep each within-span jump. Time a dwell only when its entry and exit were observed.

Multi-cycle aggregation:
  The same (var, from_val, to_val) triple observed N times across cycles is
  collapsed into ONE row with median/min/max duration and occurrence count,
  per user requirement (median is more robust than mean to outlier cycles).

Outputs (in run dir):
  trace_collection_pairs.csv  — main pair table (column-compatible with
                                prediction_collection_pairs.csv + runtime cols)
  trace_sampling_gaps.json    — sampling boundaries and their raw endpoint values
  trace_variables.json        — per-variable metadata (reused from analyzer)
  trace_jumps.csv             — all raw jumps (audit)
  trace_segments.csv          — all value segments (audit)
  trace_cycles.json           — cycle boundary timestamps (audit)
  trace_source_evidence.json  — local source links and description evidence
  trace_pairs_review.csv      — unresolved source links or descriptions
  trace_pairs_summary.json    — run-level stats

Isolation: reads only the trace input + source-derived evidence files in run
(plcopen_action_trace.csv, step_comments.json, station_identity.json,
variable_documentation.json). Never opens GT or manual tables.
"""
from __future__ import annotations

import codecs
import csv
import hashlib
import json
import os
import re
import statistics
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from plc_trace.output.station_identity import source_station_displays
from plc_trace.runtime.run_layout import process_directory
from plc_trace.trace.sample_continuity import (CAPTURE_HEAD, GAP_HEAD, GAP_FACTOR, GAP_FILE,
                                                ChannelSamples, clock_breaks, gap_record, merge_recording)


# ---- Sysmac trace tables and recording directories ----

TABLE_SUFFIXES = {'.csv', '.tsv', '.txt'}
INTEGER_TYPES = {
    'SINT', 'INT', 'DINT', 'LINT', 'USINT', 'UINT', 'UDINT', 'ULINT',
    'BYTE', 'WORD', 'DWORD', 'LWORD',
}
REAL_TYPES = {'REAL', 'LREAL'}
NS_PER_MS = 1_000_000
CAPTURE_SETTINGS = ('tracetype', 'sampletimingtype', 'taskname', 'samplinginterval', 'samplerate')
SYSMAC_PART_NAME = re.compile(r'([0-9]{14})_([0-9]{5})')


@dataclass(frozen=True)
class TablePart:
    path: Path
    encoding: str
    delimiter: str
    channels: dict
    settings: tuple
    capture_start: Decimal | None
    first_index: int
    last_index: int
    row_count: int
    raw_range: tuple | None
    interval_ns: int | None
    clock_period_ns: float | None
    time_cuts: set


@dataclass(frozen=True)
class Recording:
    recording_id: str
    grouping_source: str
    parts: list[TablePart]


def _table_format(path):
    with path.open('rb') as stream:
        prefix = stream.read(8192)
    if prefix.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encoding = 'utf-16'
    else:
        try:
            codecs.getincrementaldecoder('utf-8-sig')().decode(prefix)
            encoding = 'utf-8-sig'
        except UnicodeDecodeError:
            encoding = 'gb18030'
    for line in prefix.decode(encoding, errors='ignore').splitlines():
        for delimiter in ('\t', ','):
            row = next(csv.reader([line], delimiter=delimiter))
            fields = {cell.strip().casefold() for cell in row}
            if len(row) > 1 and (row[0].strip().casefold() == 'tracetype'
                                 or {'index', 'rawtime'} <= fields):
                return encoding, delimiter
    return None


def is_omron_trace_input(path):
    """Recognize a trace directory or a Sysmac table passed as a single file."""
    path = Path(path)
    return path.is_dir() or (path.is_file() and (
        path.suffix.lower() in {'.csv', '.tsv'}
        or (path.suffix.lower() == '.txt' and _table_format(path) is not None)
    ))


def _find_tables(path):
    paths = sorted(path.iterdir()) if path.is_dir() else [path]
    tables, ignored = [], []
    for candidate in paths:
        if candidate.suffix.lower() not in TABLE_SUFFIXES or not candidate.is_file():
            continue
        fmt = _table_format(candidate)
        if fmt is None:
            ignored.append(candidate.name)
        else:
            tables.append((candidate, fmt))
    if not tables:
        raise ValueError(f'{path}: 找不到含 Index 和 RawTime 的 Sysmac Trace 表（CSV/TSV/TXT）')
    return tables, ignored


def _file_digest(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def trace_input_digest(path):
    """Keep the legacy file digest and bind a directory to its Trace files."""
    path = Path(path)
    if not path.is_dir():
        return _file_digest(path)
    tables, _ = _find_tables(path)
    digest = hashlib.sha256()
    for table, _ in tables:
        digest.update(table.name.encode('utf-8') + b'\0')
        digest.update(bytes.fromhex(_file_digest(table)))
    return digest.hexdigest()


def _read_header(reader, path, is_real_step=None, *, auxiliary=False):
    metadata = {}
    for row in reader:
        fields = [cell.strip().casefold() for cell in row]
        if 'index' in fields and 'rawtime' in fields:
            channels = {}
            recorded_columns = []
            for column, cell in enumerate(row):
                name, _, data_type = cell.strip().rpartition(':')
                name, data_type = name.strip(), data_type.strip().upper()
                if name and data_type:
                    recorded_columns.append(column)
                if not name:
                    continue
                selected = (data_type in INTEGER_TYPES or (auxiliary and data_type == 'BOOL') or
                            (data_type in REAL_TYPES and (auxiliary or is_real_step and is_real_step(name))))
                if not selected:
                    continue
                if name in channels:
                    raise ValueError(f'{path}:{reader.line_num}: 重复变量列 {name}')
                channels[name] = (column, data_type)
            return fields.index('index'), fields.index('rawtime'), channels, metadata, recorded_columns
        if len(row) > 1 and fields[0]:
            metadata[fields[0]] = row[1].strip()
    raise ValueError(f'{path}: 缺少 Index / RawTime 表头')


def _decimal(text):
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    if not number.is_finite() or number < 0 or number.adjusted() > 20:
        return None
    return number


def _raw_ns(text):
    if text.isascii() and text.isdecimal():
        return int(text)
    number = _decimal(text)
    if number is None or number.as_tuple().exponent > 6:
        return None
    return int(number)


def _sample_rows(reader, path, index_column, time_column):
    for row in reader:
        if not any(cell.strip() for cell in row):
            continue
        try:
            index = int(row[index_column])
            raw_time = _raw_ns(row[time_column].strip())
        except (IndexError, ValueError) as exc:
            raise ValueError(f'{path}:{reader.line_num}: 采样行的 Index 或 RawTime 列无效') from exc
        yield index, raw_time, row


def _scan_part(path, encoding, delimiter, specified_ns=None, is_real_step=None, *, auxiliary=False):
    with path.open(encoding=encoding, newline='') as stream:
        reader = csv.reader(stream, delimiter=delimiter)
        index_column, time_column, channels, metadata, _ = _read_header(reader, path, is_real_step, auxiliary=auxiliary)
        first_index = last_index = first_time = last_time = None
        count = 0
        precise = True
        intervals = []
        for index, raw_time, _ in _sample_rows(reader, path, index_column, time_column):
            if last_index is not None and index <= last_index:
                raise ValueError(f'{path}:{reader.line_num}: Index 必须严格递增')
            if first_index is None:
                first_index, first_time = index, raw_time
            if raw_time is None or (last_time is not None and raw_time <= last_time):
                precise = False
            if precise and last_time is not None:
                intervals.append((raw_time - last_time) / (index - last_index))
            last_index, last_time = index, raw_time
            count += 1
    if not count:
        raise ValueError(f'{path}: 无采样数据，请提供采集后导出的 Trace 记录')
    # Round the inferred nominal period to microseconds to avoid extending jitter.
    interval_ns = max(1, round(statistics.median(intervals) / 1000) * 1000) if precise and intervals else None
    settings = tuple(metadata.get(key, '').casefold() for key in CAPTURE_SETTINGS)
    periodic = settings[1] in ('interval', 'time', 'cyclic')
    period, cuts = clock_breaks(intervals, specified_ns) if precise and periodic else (None, set())
    return TablePart(path, encoding, delimiter, channels, settings,
                     _decimal(metadata.get('startrawtime', '')), first_index, last_index,
                     count, (first_time, last_time) if precise else None, interval_ns, period, cuts)


def _part_config(part):
    channels = tuple(sorted((name, kind) for name, (_, kind) in part.channels.items()))
    return part.settings, channels


def _start_bounds(value):
    """A rounded decimal is compatible with any start in its rounding interval."""
    exponent = value.as_tuple().exponent
    half_unit = Decimal(10) ** exponent / 2 if exponent > 0 else Decimal(0)
    return value - half_unit, value + half_unit


def _unnamed_recordings(parts):
    """Use exact starts for renamed exports and require an unambiguous fallback."""
    by_config = defaultdict(list)
    for part in parts:
        by_config[_part_config(part)].append(part)

    recordings = []
    for group in by_config.values():
        by_start = defaultdict(list)
        uncertain = []
        for part in group:
            start = part.capture_start
            if start and start.as_tuple().exponent <= 0:
                by_start[start].append(part)
            else:
                uncertain.append(part)
        if not by_start:
            recordings.append(Recording(group[0].path.name, 'single_directory', group))
            continue
        for part in uncertain:
            if part.capture_start:
                lower, upper = _start_bounds(part.capture_start)
                candidates = [start for start in by_start if lower <= start <= upper]
            else:
                candidates = list(by_start)
            if len(candidates) != 1:
                raise ValueError(f'{part.path}: 无法唯一确定所属采集，请保留 Sysmac 原始文件名或分目录运行')
            by_start[candidates[0]].append(part)
        for group in by_start.values():
            recordings.append(Recording(group[0].path.name, 'start_raw_time', group))
    return recordings


def _validate_recording(recording, duplicates):
    named = recording.grouping_source == 'filename'
    if named:
        parts = sorted(recording.parts, key=lambda p: p.path.name)
    else:
        parts = sorted(recording.parts, key=lambda p: (p.first_index, p.path.name))
    reference = parts[0]
    config = _part_config(reference)
    bounds = [_start_bounds(p.capture_start) for p in parts if p.capture_start]
    if bounds and max(lo for lo, _ in bounds) > min(hi for _, hi in bounds):
        files = ', '.join(p.path.name for p in parts)
        raise ValueError(f'采集 {recording.recording_id} 的 StartRawTime 互相冲突：{files}')

    accepted = []
    for part in parts:
        if _part_config(part) != config:
            raise ValueError(f'{part.path}: 采样配置或通道与同次采集的 {reference.path.name} 不一致')
        if accepted:
            prev = accepted[-1]
            if part.first_index <= prev.last_index:
                same_range = (part.first_index, part.last_index) == (prev.first_index, prev.last_index)
                if same_range and _file_digest(part.path) == _file_digest(prev.path):
                    duplicates.append(part.path.name)
                    continue
                raise ValueError(f'{part.path}: 与 {prev.path.name} 的 Index 重叠或顺序冲突，请检查原始分卷')
            if named and part.path.stem == prev.path.stem:
                raise ValueError(f'{part.path}: 与 {prev.path.name} 的分卷号重复')
        accepted.append(part)
    return Recording(recording.recording_id, recording.grouping_source, accepted)


def _prepare_parts(tables, specified_ns=None, is_real_step=None, *, auxiliary=False):
    """Identify the recording before validating or ordering its sample ranges."""
    named = defaultdict(list)
    unnamed = []
    for path, fmt in tables:
        part = _scan_part(path, *fmt, specified_ns=specified_ns, is_real_step=is_real_step, auxiliary=auxiliary)
        match = SYSMAC_PART_NAME.fullmatch(path.stem)
        if match:
            named[match[1]].append(part)
        else:
            unnamed.append(part)

    duplicates = []
    if named and unnamed:
        named_hashes = {_file_digest(p.path) for group in named.values() for p in group}
        for part in unnamed:
            if _file_digest(part.path) not in named_hashes:
                raise ValueError(f'{part.path}: 与原名分卷混用时无法确认采集归属，请恢复原文件名')
            duplicates.append(part.path.name)
    recordings = ([Recording(stamp, 'filename', group) for stamp, group in sorted(named.items())]
                  if named else _unnamed_recordings(unnamed))
    return [_validate_recording(rec, duplicates) for rec in recordings], duplicates


def _specified_period(sample_interval_ms):
    if sample_interval_ms is not None:
        try:
            period_ns = round(Decimal(str(sample_interval_ms)) * NS_PER_MS)
        except (InvalidOperation, ValueError, OverflowError) as exc:
            raise ValueError('采样间隔须是有限正数（毫秒）') from exc
        if period_ns <= 0:
            raise ValueError('采样间隔须是有限正数（毫秒）')
        return period_ns
    return None


def _sample_period(parts, specified_ns):
    if specified_ns is not None:
        return specified_ns, 'specified'
    intervals = [part.interval_ns for part in parts if part.interval_ns is not None]
    if intervals:
        return round(statistics.median(intervals)), 'raw_time'
    anchors = [part for part in parts if part.raw_range is not None]
    if len(anchors) > 1:
        first, last = anchors[0], anchors[-1]
        return max(1, (last.raw_range[0] - first.raw_range[0]) //
                   (last.first_index - first.first_index)), 'raw_time'
    return None, None


def _estimate_time(index, left, right, interval_ns, first_index):
    if left is not None and right is not None:
        left_idx, left_ns = left
        right_idx, right_ns = right
        return left_ns + (index - left_idx) * (right_ns - left_ns) // (right_idx - left_idx)
    anchor_idx, anchor_ns = left or right or (first_index, 0)
    return anchor_ns + (index - anchor_idx) * interval_ns


def recording_rows(parts, interval_ns, is_real_step=None, *, auxiliary=False):
    """Yield one recording's original Index, relative nanoseconds and discontinuities."""
    right_anchors = [None] * len(parts)
    next_anchor = None
    for pos in reversed(range(len(parts))):
        part = parts[pos]
        right_anchors[pos] = next_anchor
        if part.raw_range is not None:
            next_anchor = (part.first_index, part.raw_range[0])

    first_index = parts[0].first_index
    origin = parts[0].raw_range[0] if parts[0].raw_range is not None else (
        _estimate_time(first_index, None, right_anchors[0], interval_ns, first_index))
    previous_index = previous_ns = left_anchor = None
    previous_part = None
    for part, right_anchor in zip(parts, right_anchors):
        estimated = part.raw_range is None
        with part.path.open(encoding=part.encoding, newline='') as stream:
            reader = csv.reader(stream, delimiter=part.delimiter)
            index_column, time_column, columns, _, recorded_columns = _read_header(reader, part.path, is_real_step, auxiliary=auxiliary)
            count = 0
            for index, raw_time, row in _sample_rows(reader, part.path, index_column, time_column):
                if count == 0 and index != part.first_index:
                    raise ValueError(f'{part.path}: 解析期间首个采样索引变化，请在导出完成后重试')
                ns = _estimate_time(index, left_anchor, right_anchor, interval_ns, first_index) if estimated else raw_time
                if ns is None or (previous_ns is not None and ns <= previous_ns):
                    raise ValueError(f'{part.path}:{reader.line_num}: 合并后的时间戳没有递增，请检查采集分卷')
                if previous_index is not None and index <= previous_index:
                    raise ValueError(f'{part.path}:{reader.line_num}: 合并后的 Index 没有递增')
                reason = ''
                if previous_index is not None and index != previous_index + 1:
                    reason = 'Index 缺号'
                elif count in part.time_cuts:
                    reason = 'RawTime 间隔'
                elif count == 0 and previous_part and previous_part.raw_range and part.raw_range:
                    period = max(previous_part.clock_period_ns or 0, part.clock_period_ns or 0)
                    if period and ns - previous_ns > GAP_FACTOR * period:
                        reason = 'RawTime 间隔'
                yield part, index, ns - origin, estimated, reason, row, columns, recorded_columns, reader.line_num
                previous_index, previous_ns = index, ns
                count += 1
            if count != part.row_count or previous_index != part.last_index:
                raise ValueError(f'{part.path}: 解析期间分卷范围变化，请在导出完成后重试')
        if not estimated:
            left_anchor = (part.last_index, part.raw_range[1])
        previous_part = part


def _parse_one_recording(parts, channels, interval_ns, non_integer):
    gaps = []
    row_clock = ChannelSamples()
    previous_part = previous_index = None
    for part, index, elapsed, estimated, reason, row, columns, recorded_columns, line_num in recording_rows(
            parts, interval_ns, channels.__contains__):
        if part is not previous_part:
            selected = [(name, *columns[name], channel) for name, channel in channels.items()]
            previous_part = part
        if reason == 'Index 缺号':
            gaps.append({'after_index': previous_index, 'before_index': index})
        previous_index = index
        ts = (elapsed + NS_PER_MS // 2) // NS_PER_MS
        populated = any(c < len(row) and row[c].strip() for c in recorded_columns)
        row_clock.append(index, 1 if populated else None, ts, break_reason=reason)
        for name, column, kind, channel in selected:
            try:
                cell = row[column].strip()
                if cell and kind in REAL_TYPES:
                    real = Decimal(cell)
                    if real.is_finite() and real.adjusted() <= 308 and real == real.to_integral_value():
                        value = int(real)
                    else:
                        non_integer[name] = non_integer.get(name, 0) + 1
                        value = None
                else:
                    value = int(cell) if cell else None
            except (IndexError, InvalidOperation, ValueError) as exc:
                raise ValueError(f'{part.path}:{line_num}: {name} 的整型值无效') from exc
            channel.append(index, value, ts, estimated, reason)
    common = [{'left_ms': g['left_ms'], 'right_ms': g['right_ms'], 'duration_ms': g['right_ms'] - g['left_ms']}
              for g in row_clock.gaps]
    return {name: channel.finish() for name, channel in channels.items()}, gaps, common, ts


def parse_omron_trace(path, *, sample_interval_ms=None, matches=None, is_real_step=None):
    """Parse recordings independently and aggregate the selected channel union."""
    path = Path(path)
    tables, ignored = _find_tables(path)
    specified_ns = _specified_period(sample_interval_ms)
    recordings, duplicates = _prepare_parts(tables, specified_ns, is_real_step)

    channel_names = {name for rec in recordings for name in rec.parts[0].channels
                     if matches is None or matches(name)}
    if not channel_names:
        raise ValueError(f'{path}: 找不到符合范围的整型步序变量列')

    all_channel_results = {}
    recording_details = []
    all_file_audit = []
    all_gaps = []
    timing_methods = set()
    gap_records = []
    time_offset_ms = 0
    next_index = None

    for rec in recordings:
        parts = rec.parts
        channels = {name: ChannelSamples() for name in parts[0].channels if name in channel_names}
        detail = {
            'recording_id': rec.recording_id, 'grouping_source': rec.grouping_source,
            'files': [p.path.name for p in parts], 'samples': sum(p.row_count for p in parts),
            'channels_total': len(parts[0].channels), 'channels_selected': len(channels),
            'first_index': parts[0].first_index, 'last_index': parts[-1].last_index,
        }
        recording_details.append(detail)
        for part in parts:
            basis = 'estimated_by_index' if part.raw_range is None else 'raw_time_ns'
            all_file_audit.append({'file': part.path.name, 'recording_id': rec.recording_id,
                                   'first_index': part.first_index, 'last_index': part.last_index,
                                   'samples': part.row_count,
                                   'time_basis': basis if channels else 'not_selected'})
        if not channels:
            continue

        interval_ns, interval_source = _sample_period(parts, specified_ns)
        if any(p.raw_range is None for p in parts):
            if parts[0].settings[1] not in ('', 'interval', 'cyclic', 'time'):
                raise ValueError(f'采集 {rec.recording_id}: 非固定间隔采集的 RawTime 精度不足，请重新导出原始 CSV')
            if interval_ns is None:
                raise ValueError(f'采集 {rec.recording_id}: RawTime 精度不足。请加入本次采集的精确时间分卷，'
                                 '或指定 --sample-interval-ms')
        non_integer = {}
        ch_results, gaps, row_gaps, end_ts = _parse_one_recording(parts, channels, interval_ns, non_integer)
        if non_integer:
            detail['non_integer_step_samples'] = non_integer
        periods = {p.path.name: p.clock_period_ns / NS_PER_MS if p.clock_period_ns else None for p in parts}
        gap_audit = gap_record(rec.recording_id, {name: c.gaps for name, c in channels.items()},
                               periods, len(parts[0].channels))
        gap_audit['common_gaps'] = row_gaps
        gap_records.append(gap_audit)
        index_offset = 0 if next_index is None else next_index - parts[0].first_index
        detail.update(sample_interval_ms=interval_ns / NS_PER_MS if interval_ns is not None else None,
                      interval_source=interval_source, index_offset=index_offset,
                      time_offset_ms=time_offset_ms, duration_ms=end_ts,
                      active_channels=[name for name, result in ch_results.items() if not result['inactive']])
        timing_methods.add((interval_ns, interval_source))
        all_gaps.extend(dict(gap, recording_id=rec.recording_id) for gap in gaps)

        # Offsets preserve unique internal indices and display order. Every dwell
        # is still computed between samples within the same recording.
        merge_recording(all_channel_results, ch_results, index_offset, time_offset_ms)
        next_index = parts[-1].last_index + index_offset + 1
        time_offset_ms += end_ts + 1

    # Finalize: convert sets to sorted lists for JSON.
    for acc in all_channel_results.values():
        acc['unique_values'] = sorted(acc['unique_values'])
        acc['time_range'] = tuple(ts if ts is not None else 0 for ts in acc['time_range'])

    interval_ns, interval_source = (next(iter(timing_methods)) if len(timing_methods) == 1
                                    else (None, 'per_recording'))
    audit = {
        'format': 'omron_sysmac_table',
        'time_basis': 'relative_ms',
        'sample_interval_ms': interval_ns / NS_PER_MS if interval_ns is not None else None,
        'interval_source': interval_source,
        'samples_total': sum(d['samples'] for d in recording_details),
        'recordings': len(recordings),
        'recording_details': recording_details,
        'files': all_file_audit,
        'duplicate_files': duplicates,
        'ignored_tables': ignored,
        'index_gaps': all_gaps,
        'gap_records': gap_records,
    }
    return all_channel_results, audit


# ---- Common step-pair extraction ----


# State-variable symbol regex (same shape as gen_stepvars_xlsx._SYMBOL_RE).
# Matches  var[idx]  in labels like  EM06V.Process_steps[1]=100
_SYMBOL_RE = re.compile(r'([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\[\d+\])')


def _label(var, val):
    """Format a state label  var=value  with int coercion when possible."""
    if val == int(val):
        val = int(val)
    return f'{var}={val}'


def _var_root(var_name):
    """Extract the instance root for station lookup.

    EM06V.Process_steps[1] -> EM06V
    udt_EM01.adiAutoStep[5] -> udt_EM01
    """
    m = re.match(r'^([A-Za-z_]\w*)', var_name)
    return m.group(1) if m else var_name


def _val_to_int(v):
    """Coerce float to int when lossless (trace values are float from parser)."""
    try:
        if v == int(v):
            return int(v)
    except (TypeError, ValueError, OverflowError):
        pass
    return v


def _load_step_comments(run):
    """Load step_comments.json (start_label -> Chinese comment)."""
    p = os.path.join(run, 'step_comments.json')
    if os.path.exists(p):
        try:
            return json.load(open(p, encoding='utf-8'))
        except Exception:
            pass
    return {}


def _load_var_docs(run):
    """Load variable_documentation.json (root -> Chinese doc)."""
    p = os.path.join(run, 'variable_documentation.json')
    if not os.path.exists(p):
        return {}
    try:
        data = json.load(open(p, encoding='utf-8'))
        st = data.get('stations') or {}
        src = st if st else data.get('all', {})
        out = {}
        for k, v in src.items():
            t = re.sub(r'<[^>]+>', '', str(v)).strip()
            if t:
                out[k] = t
        return out
    except Exception:
        return {}


def _station_name(var_name, si_map, var_docs):
    """Resolve display station name for a trace variable."""
    exact = si_map.get(var_name)
    if exact and exact.get('display'):
        return exact['display']
    root = _var_root(var_name)
    if var_name.startswith(root + '[') and '.' not in var_name:
        return var_name
    si = si_map.get(root)
    if si and si.get('display'):
        return si['display']
    doc = var_docs.get(root)
    if doc:
        return f'{root}_{doc}'
    return root


# Column schema for trace_collection_pairs.csv.
# Includes the CANDIDATE_FIELDS subset that gen_workstation_xlsx.generate()
# and action_describe.cmd_a() actually read, plus runtime columns.
PAIR_FIELDS = [
    '构成要素', '动作', '动作描述', '开始标签', '结束标签', '状态',
    '证据POU', '证据节点', '原始条件', '控制器', '分支数',
    # Runtime columns (trace-specific):
    '动作变量', '发生次数', '中位数时长ms', '最小时长ms', '最大时长ms',
    '首次时间ms', '末次时间ms', '所属周期数', '备注', '估算时长次数', '源码关系',
    '样例跳变索引', '样例采集ID', '有效计时次数', '采集首段未计时次数', '缺口后未计时次数',
]


def generate(trace_path, run, source=None, proc_name=None,
             idle_threshold_ms=5000, *, pattern=None, sample_interval_ms=None, action_branches=False, branch_index=None, decision_reference=None, manual_decision_ends=None):
    """Run the full trace → pairs extraction.

    Parameters
    ----------
    trace_path : str
        TwinCAT Scope .trace file, Sysmac CSV/TSV/TXT table, or a directory
        of Sysmac recording parts named YYYYMMDDhhmmss_NNNNN.
    run : str
        Run output directory (must already contain source-derived evidence
        files from a prior workflow.create() call: plcopen_action_trace.csv,
        step_comments.json, station_identity.json, variable_documentation.json).
    source : str, optional
        Source XML path for PLCopen control evidence and process naming.
        With a prepared run, defaults to its recorded source for evidence.
    proc_name : str, optional
        Override process name.
    idle_threshold_ms : int
        Idle-segment threshold for cycle detection (ms).
    pattern : str, optional
        Workflow glob or re: pattern applied to the full variable name.
    sample_interval_ms : float, optional
        Sysmac sample period for timing reconstruction when RawTime is rounded.

    Returns
    -------
    dict with run stats and output paths.
    """
    from plc_trace.trace.trace_jump_analyzer import parse_trace, detect_cycles, _write_csv
    from plc_trace.trace.trace_source_evidence import EVIDENCE_FILE, RELATION_TEXT, TraceSourceIndex

    try:
        from plc_trace.output.utils import load_station_identity, infer_proc_name, em_sort_key_prefixed
    except ModuleNotFoundError as exc:
        if exc.name != 'utils':
            raise
        # Earlier workflow versions keep these helpers in the workstation writer.
        from plc_trace.output.gen_workstation_xlsx import load_station_identity, _em_sort_key as em_sort_key_prefixed

        def infer_proc_name(source, run, proc_name):
            return proc_name or (Path(source).stem if source else Path(run).name)

    run = process_directory(run)
    matches = None
    if pattern:
        from plc_trace.analysis.candidate_filter import glob_regex
        matches = glob_regex(pattern).fullmatch

    # ---- 1. Normalize the trace input ----
    source_writes = None
    real_steps = None
    def is_real_step(name):
        nonlocal source_writes, real_steps
        if real_steps is None:
            from plc_trace.capture.write_index import write_index
            source_writes = write_index(source, run, branch_index)
            real_steps = set(source_writes['real_step_channels'])
        return name.casefold() in real_steps

    if action_branches and source:
        from plc_trace.capture.write_index import write_index
        from plc_trace.trace.phase_replay import PhaseTiming
        run.mkdir(parents=True, exist_ok=True)
        source_writes = write_index(source, run, branch_index)
        real_steps = set(source_writes['real_step_channels'])
        state_channels = {name.casefold() for name, *_ in source_writes['writes']}
        auxiliary = set()
        for plan in source_writes.get('phase_plans', {}).values():
            if plan['phases']:
                timing = PhaseTiming(plan)
                auxiliary.update(n.casefold() for n in timing.required | timing.optional)
        auxiliary -= state_channels
        if auxiliary:
            pattern_match = matches
            matches = lambda name: name.casefold() not in auxiliary and (not pattern_match or pattern_match(name))

    if is_omron_trace_input(trace_path):
        variables, trace_input = parse_omron_trace(
            trace_path, sample_interval_ms=sample_interval_ms, matches=matches,
            is_real_step=is_real_step if source else None)
    else:
        trace_input = {}
        variables = parse_trace(trace_path, audit=trace_input, sample_interval_ms=sample_interval_ms)
        if not any(channel['sample_count'] for channel in variables.values()):
            raise ValueError(f'{trace_path}: 无采样数据，请提供采集后导出的 Trace 记录')
        if matches is not None:
            variables = {name: vd for name, vd in variables.items() if matches(name)}
    # Native microsecond clocks retain sub-ms samples and half-tick medians.
    fine_clock = trace_input.get('timestamp_unit') == 'us'

    def report_ms(value):
        return round(value, 4) if fine_clock else int(value)

    run.mkdir(parents=True, exist_ok=True)
    gap_records = trace_input.pop('gap_records')
    common_gaps = sum(len(r['common_gaps']) for r in gap_records)
    channel_gaps = sum(len(r['channel_gaps']) for r in gap_records)
    (run / GAP_FILE).write_text(json.dumps(
        {'schema': 1, 'time_unit': 'ms', 'threshold_factor': GAP_FACTOR, 'recordings': gap_records},
        ensure_ascii=False, indent=2), encoding='utf-8')
    active_count = sum(1 for v in variables.values() if not v['inactive'])
    inactive_count = sum(1 for v in variables.values() if v['inactive'])
    captures = [r for r in trace_input.get('recording_details', []) if 'index_offset' in r]
    index_starts = [r['first_index'] + r['index_offset'] for r in captures]
    time_starts = [r.get('time_start_ms', r['time_offset_ms']) for r in captures]

    # ---- 2. Write trace metadata (audit, same as trace_jump_analyzer) ----
    var_meta = {}
    for name, vd in variables.items():
        var_meta[name] = {
            'sample_count': vd['sample_count'],
            'time_range_ms': [report_ms(vd['time_range'][0]), report_ms(vd['time_range'][1])],
            'inactive': vd['inactive'],
            'jump_count': len(vd['jumps']),
            'unique_values': [_val_to_int(x) for x in vd['unique_values']],
        }
    (run / 'trace_variables.json').write_text(
        json.dumps(var_meta, ensure_ascii=False, indent=2), encoding='utf-8')

    # ---- 3. Write raw jumps + segments (audit) ----
    jump_fields = ['变量', 'from值', 'to值', '时间戳ms', '样本索引']
    if captures:
        jump_fields.append('采集ID')
    jump_fields.extend(['起始步首次观测ms', '计时状态', '有效停留ms'])
    jump_rows = []
    for name, vd in variables.items():
        for idx, from_v, to_v, ts in vd['jumps']:
            start = vd['dwell_starts'][idx]
            partial = vd['partial_dwells'].get(idx)
            row = {
                '起始步首次观测ms': report_ms(start), '计时状态': partial or '完整',
                '有效停留ms': '' if partial else report_ms(ts - start),
                '变量': name,
                'from值': _val_to_int(from_v),
                'to值': _val_to_int(to_v),
                '时间戳ms': report_ms(ts),
                '样本索引': idx,
            }
            if captures:
                capture = captures[bisect_right(index_starts, idx) - 1]
                row['样本索引'] = idx - capture['index_offset']
                row['采集ID'] = capture['recording_id']
            jump_rows.append(row)
    _write_csv(run / 'trace_jumps.csv', jump_rows, jump_fields)

    seg_fields = ['变量', '值', '起始ms', '结束ms', '时长ms']
    if captures:
        seg_fields.append('采集ID')
    seg_rows = []
    for name, vd in variables.items():
        for value, s_ts, e_ts, dur in vd['segments']:
            row = {
                '变量': name,
                '值': _val_to_int(value),
                '起始ms': report_ms(s_ts),
                '结束ms': report_ms(e_ts),
                '时长ms': report_ms(dur),
            }
            if captures:
                row['采集ID'] = captures[bisect_right(time_starts, s_ts) - 1]['recording_id']
            seg_rows.append(row)
    _write_csv(run / 'trace_segments.csv', seg_rows, seg_fields)

    # ---- 4. Detect cycles ----
    cycles = detect_cycles(variables, idle_threshold_ms=idle_threshold_ms)
    cycle_data = [{'boundary_ts': report_ms(ts), 'var': name} for ts, name in cycles]
    if captures:
        active_channels = [set(r['active_channels']) for r in captures]
        cycle_data = []
        for ts, name in cycles:
            index = bisect_right(time_starts, ts) - 1
            if name in active_channels[index]:
                cycle_data.append({'boundary_ts': report_ms(ts), 'var': name,
                                   'recording_id': captures[index]['recording_id']})
    (run / 'trace_cycles.json').write_text(
        json.dumps(cycle_data, ensure_ascii=False, indent=2), encoding='utf-8')

    # Recording starts separate observed intervals without counting them as
    # idle-detected boundaries in trace_cycles.json.
    boundaries = [c['boundary_ts'] for c in cycle_data]
    if captures:
        boundaries = sorted(set(boundaries) | set(time_starts[1:]))

    # ---- 5. Build adjacent-jump pairs per variable ----
    # pair_key = (var_name, from_val, to_val) -> list of duration_ms
    pair_occurrences = Counter()
    partial_counts = Counter()
    pair_durations = defaultdict(list)
    pair_first_ts = {}
    pair_example = {}
    pair_last_ts = {}
    pair_cycles = defaultdict(set)
    pair_estimated = defaultdict(int)

    for name, vd in variables.items():
        if vd['inactive']:
            continue
        for idx, from_v, to_v, ts in vd['jumps']:
            key = (name, from_v, to_v)
            pair_occurrences[key] += 1
            prev_ts = vd['dwell_starts'][idx]
            partial = vd['partial_dwells'].get(idx)
            if partial:
                partial_counts[key, partial] += 1
            else:
                pair_durations[key].append(report_ms(ts - prev_ts))
                if idx in vd['estimated_dwells']:
                    pair_estimated[key] += 1
            if key not in pair_first_ts:
                pair_first_ts[key] = report_ms(prev_ts)
                capture = captures[bisect_right(index_starts, idx) - 1] if captures else {}
                pair_example[key] = (idx - capture.get('index_offset', 0), capture.get('recording_id', ''))
            pair_last_ts[key] = report_ms(ts)
            pair_cycles[key].add(bisect_right(boundaries, ts))

    # ---- 6. Index source evidence for the exact observed variable names ----
    source_index = TraceSourceIndex(run, variables, source=source)
    sc_map = {} if source_index.control is not None else _load_step_comments(str(run))
    si_map = load_station_identity(str(run))
    var_docs = _load_var_docs(str(run))
    indexed_stations = {name: source_index.station(name) for name in variables
                        if source_index.control is not None and '[' in name and '.' not in name}

    # ---- 7. Assemble pair rows ----
    rows = []
    review_rows = []
    pair_evidence = {}
    for key, occurrences in pair_occurrences.items():
        durs = pair_durations[key]
        var_name, from_v, to_v = key
        from_int = _val_to_int(from_v)
        to_int = _val_to_int(to_v)
        start_label = _label(var_name, from_int)
        end_label = _label(var_name, to_int)
        evidence = source_index.lookup(start_label, end_label, sc_map.get(start_label, ''))
        pair_evidence[f'{start_label}|||{end_label}'] = evidence
        relation = evidence['relation']
        linked = evidence['direct'] or evidence['candidate_path']
        scopes = list(dict.fromkeys(e['scope'] for e in linked))
        refs = [e['source_id'] for e in linked]
        if source_index.control is not None and not linked and evidence['description_refs']:
            chosen = [n for n in evidence['start_notes'] if n['id'] in evidence['description_refs']]
            scopes = list(dict.fromkeys(n['scope'] for n in chosen))
            refs = evidence['description_refs']
        guards = {e['guard'] for e in linked if e['guard_complete']}
        commands = list(evidence['linked_commands'])
        # A PLCopen EQ-to-coil path is a useful reference, with incomplete gating.
        if relation == 'direct':
            commands.extend(
                c for c in evidence['start_commands']
                if c['role'] == 'connected_signal' and c['scope'] in scopes
            )
        action_vars = list(dict.fromkeys(c['arguments'] for c in commands))

        # Station name for grouping
        ws_name = indexed_stations.get(var_name) or _station_name(var_name, si_map, var_docs)

        median_dur = min_dur = max_dur = ''
        if durs:
            median = statistics.median(durs)
            median_dur = report_ms(median) if fine_clock else round(median)
            min_dur, max_dur = min(durs), max(durs)
        n_cycles = len(pair_cycles[key])

        remark = [RELATION_TEXT[relation]]
        if evidence['description'] and relation != 'direct':
            remark.append('描述取起始步源码注释；迁移关系另行核验')
        if to_int == 0:
            remark.append('返回步0')
        estimated_count = pair_estimated.get(key, 0)
        if estimated_count:
            remark.append(f'含估算时长（{estimated_count}/{len(durs)} 次）')
        start_context = evidence['start_comment']
        if start_context and not evidence['description']:
            remark.append(f'起始步注释参考 {start_context.splitlines()[0]}')
        if relation != 'direct':
            review_rows.append({
                '类型': relation,
                '变量': var_name,
                '开始标签': start_label,
                '结束标签': end_label,
                '说明': RELATION_TEXT[relation],
            })

        rows.append({
            '构成要素': ws_name,
            '动作': 'trace状态跳变',
            '动作描述': evidence['description'],
            '开始标签': start_label,
            '结束标签': end_label,
            '状态': 'trace_state_jump',
            '证据POU': '; '.join(scopes),
            '证据节点': '; '.join(dict.fromkeys(refs)),
            '原始条件': next(iter(guards)) if relation == 'direct' and len(guards) == 1 else '',
            '控制器': var_name,
            '分支数': len(guards) if relation == 'direct' else 0,
            '动作变量': '; '.join(action_vars),
            '发生次数': occurrences,
            '有效计时次数': len(durs),
            '采集首段未计时次数': partial_counts[key, CAPTURE_HEAD],
            '缺口后未计时次数': partial_counts[key, GAP_HEAD],
            '中位数时长ms': median_dur,
            '最小时长ms': min_dur,
            '最大时长ms': max_dur,
            '首次时间ms': pair_first_ts[key],
            '末次时间ms': pair_last_ts[key],
            '所属周期数': n_cycles,
            '备注': ' | '.join(remark),
            '估算时长次数': estimated_count,
            '样例跳变索引': pair_example[key][0],
            '样例采集ID': pair_example[key][1],
            '源码关系': relation,
        })

    # Sort: by station sort key, then variable, then from-value
    rows.sort(key=lambda r: (em_sort_key_prefixed(r['构成要素']),
                              em_sort_key_prefixed(r['控制器']),
                              r['开始标签']))
    display_names = source_station_displays(
        ((row['构成要素'], row['控制器'], row['证据POU']) for row in rows), si_map)
    for row in rows:
        row['构成要素'] = display_names.get(row['构成要素'], row['构成要素'])

    # ---- 8. Write outputs ----
    csv_path = run / 'trace_collection_pairs.csv'
    with csv_path.open('w', encoding='utf-8-sig', newline='') as f:
        w = csv.DictWriter(f, fieldnames=PAIR_FIELDS, extrasaction='ignore')
        w.writeheader()
        w.writerows(rows)

    rev_fields = ['类型', '变量', '开始标签', '结束标签', '说明']
    _write_csv(run / 'trace_pairs_review.csv', review_rows, rev_fields)
    control = source_index.control
    source_audit = ({'policy': control.policy, 'edges': len(control.edges),
                     'fb_state_variables': len(control.bindings_found), 'issues': dict(control.issues),
                     'indexed_stations': indexed_stations,
                     'pairs_without_local_control': sum('no_local_control' in row['source_issues']
                                                        for row in pair_evidence.values())}
                    if control is not None else {'policy': 'source_ledger'})
    (run / EVIDENCE_FILE).write_text(
        json.dumps({'schema': 1, 'source_audit': source_audit, 'pairs': pair_evidence}, ensure_ascii=False, indent=2),
        encoding='utf-8')

    proc = infer_proc_name(source, str(run), proc_name)

    summary = {
        'trace_path': str(trace_path),
        'trace_input': trace_input,
        'run': str(run),
        'proc_name': proc,
        'variables_total': len(variables),
        'variables_active': active_count,
        'variables_inactive': inactive_count,
        'total_jumps': len(jump_rows),
        'total_segments': len(seg_rows),
        'common_gap_count': common_gaps, 'channel_gap_count': channel_gaps,
        'valid_dwell_count': sum(map(len, pair_durations.values())),
        'partial_dwell_count': sum(partial_counts.values()),
        'pairs_without_valid_duration': sum(not ds for ds in pair_durations.values()),
        'cycles_detected': len(cycle_data),
        'unique_pairs': len(rows),
        'pairs_with_estimated_duration': len(pair_estimated),
        'pairs_with_action_vars': sum(1 for r in rows if r['动作变量']),
        'pairs_with_step_comment': sum(1 for r in rows if r['动作描述']),
        'pairs_reset_exit': sum(1 for r in rows if '返回步0' in r['备注']),
        'review_count': len(review_rows),
        'source_relations': dict(Counter(r['源码关系'] for r in rows)),
        'source_evidence_audit': source_audit,
        'outputs': {
            'pairs_csv': str(csv_path),
            'variables': str(run / 'trace_variables.json'),
            'jumps': str(run / 'trace_jumps.csv'),
            'segments': str(run / 'trace_segments.csv'),
            'cycles': str(run / 'trace_cycles.json'),
            'sampling_gaps': str(run / GAP_FILE),
            'review': str(run / 'trace_pairs_review.csv'),
            'source_evidence': str(run / EVIDENCE_FILE),
            'semantic_memory': str(run / 'trace_semantic_memory.json'),
            'summary': str(run / 'trace_pairs_summary.json'),
        },
    }
    if action_branches:
        from plc_trace.trace.branch_report import prepare
        summary['action_branches'] = prepare(run, source, rows, jump_rows, source_index, variables, branch_index, source_writes,
                                             trace_path=trace_path, sample_interval_ms=sample_interval_ms, decision_reference=decision_reference,
                                             manual_decision_ends=manual_decision_ends)
    (run / 'trace_pairs_summary.json').write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')

    return summary


def analyze_for_workflow(trace_path, run, *, source=None, pattern=None, sample_interval_ms=None):
    """Return the workbook timing mode and artifacts for the v9.25 workflow."""
    if is_omron_trace_input(trace_path):
        stats = generate(trace_path, run, source=source, pattern=pattern,
                         sample_interval_ms=sample_interval_ms)
        return 'sysmac', stats

    from plc_trace.trace.trace_jump_analyzer import analyze

    run = Path(run)
    stats = analyze(str(trace_path), str(run / 'final_prediction_pairs.csv'),
                    str(run / 'trace_analysis'))
    return 'legacy', stats


def load_trace_timing(run):
    """Read median durations and the pairs that include estimated timing."""
    p = Path(run) / 'trace_collection_pairs.csv'
    durations, estimated = {}, set()
    if not p.is_file():
        return durations, estimated
    with p.open(encoding='utf-8-sig', newline='') as f:
        for row in csv.DictReader(f):
            dur = (row.get('中位数时长ms') or '').strip()
            key = (row.get('开始标签', ''), row.get('结束标签', ''))
            try:
                durations[key] = _val_to_int(float(dur)) if dur else None
            except ValueError:
                durations[key] = None
            estimate_count = (row.get('估算时长次数') or '').strip()
            if estimate_count.isdecimal() and int(estimate_count) > 0:
                estimated.add(key)
    return durations, estimated


def load_trace_duration_map(run):
    """Return {(start_label, end_label): median_duration_ms} for Excel backfill."""
    return load_trace_timing(run)[0]


def main():
    import argparse
    ap = argparse.ArgumentParser(description='trace → step pairs extraction')
    ap.add_argument('--trace', required=True, help='.trace 文件、Sysmac CSV/TSV/TXT，或同次采集的分卷目录')
    ap.add_argument('--run', required=True, help='run目录（含源码证据文件）')
    ap.add_argument('--source', default=None, help='源码XML（控制证据与工序命名，默认取run清单）')
    ap.add_argument('--proc-name', default=None, help='工序名')
    ap.add_argument('--idle-threshold', type=int, default=5000,
                    help='周期检测空闲阈值(ms)，默认5000')
    ap.add_argument('--pattern', help='完整变量名的 glob 或 re: 模式')
    ap.add_argument('--sample-interval-ms', type=float,
                    help='已知固定采样周期(ms)，可用于识别异常间隔及重建精度不足的 Sysmac 时间')
    a = ap.parse_args()
    stats = generate(a.trace, a.run, a.source, a.proc_name,
                     idle_threshold_ms=a.idle_threshold, pattern=a.pattern,
                     sample_interval_ms=a.sample_interval_ms)
    print(json.dumps(stats, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
