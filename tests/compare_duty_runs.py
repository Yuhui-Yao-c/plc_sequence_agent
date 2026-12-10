"""Compare entry-one classifications and timing for two runs with the same XML and Trace."""
import argparse
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path

from openpyxl import load_workbook
from plc_trace.analysis.step_duty import KINDS


def ledger(path, fields):
    with path.open(encoding='utf-8-sig', newline='') as f:
        return [tuple(row[k] for k in fields) for row in csv.DictReader(f)]


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for data in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(data)
    return h.hexdigest()


def report_rows(workbook):
    result = []
    book = load_workbook(workbook, read_only=True, data_only=True)
    try:
        rows = iter(book['时序拆解'])
        next(rows)
        col = {cell.value: i for i, cell in enumerate(next(rows))}
        for row in rows:
            start = row[col['开始标签']].value
            if not start:
                continue
            cell = row[col['动作']]
            kind = cell.value
            if kind not in KINDS and kind != '待核':
                raise ValueError(f'{cell.coordinate} 的归属无效 {kind!r}')
            grade = '待核' if kind == '待核' else '暂定' if '暂定' in cell.number_format else '已归属'
            result.append(((start, row[col['结束标签']].value, row[col['时长（ms）']].value), (kind, grade)))
    finally:
        book.close()
    return result


def load(root):
    run = root / '过程'
    meta = json.loads((run / 'workflow_status.json').read_bytes())
    info = meta['workstation_xlsx']
    folder = root if info['stage'] == 'final' else run
    filename = str(info['out']).replace('\\', '/').rsplit('/', 1)[-1]
    inputs = json.loads((run / 'trace_prepared.json').read_bytes())['inputs']
    return run, meta['version'], inputs, report_rows(folder / filename)


def compare(before, after):
    a, b = load(before), load(after)
    # Allow relocation while requiring the same data, sampling configuration and references.
    keys = {k for k in a[2].keys() | b[2].keys() if k.endswith('_sha256') and k != 'pipeline_sha256'} | {'options'}
    if not a[2].get('source_sha256') or not a[2].get('trace_sha256') or any(a[2].get(k) != b[2].get(k) for k in keys):
        raise ValueError('源码、采集输入或运行选项不一致，不能作为同输入回归')
    checks = {f: digest(a[0]/f) == digest(b[0]/f) for f in ('trace_jumps.csv','trace_segments.csv')}
    for name, fields in [('trace_branch_observations.csv',
                           '开始标签 结束标签 发生次数 有效计时次数 中位数时长ms 分支判定 分支ID'),
                          ('trace_action_branches.csv', '分支ID 开始标签 结束标签 源码位置 原始条件')]:
        checks[name] = ledger(a[0]/name, fields.split()) == ledger(b[0]/name, fields.split())
    checks['主表逐行端点与时长'] = [k for k,_ in a[3]] == [k for k,_ in b[3]]
    def stats(data):
        return dict(version=data[1], rows=len(data[3]), kinds=dict(Counter(
                        k for _,(k,_) in data[3] if k in KINDS)),
                    provisional=sum(g=='暂定' for _,(_,g) in data[3]),
                    unassigned=sum(g=='待核' for _,(_,g) in data[3]),
                    timed_unassigned=sum(g=='待核' and bounds[2] is not None for bounds,(_,g) in data[3]))
    # Prevent inventing a row migration when an upgrade splits or reorders evidence.
    changes = (Counter((src,dst) for (_,src),(_,dst) in zip(a[3], b[3]) if src != dst)
               if all(checks.values()) else None)
    return dict(before=stats(a), after=stats(b), checks=checks,
                changes=None if changes is None else [
                    dict(before=k[0], after=k[1], count=n) for k,n in sorted(changes.items())])


if __name__ == '__main__':
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument('before', type=Path)
    args.add_argument('after', type=Path)
    paths = args.parse_args()
    result = compare(paths.before, paths.after)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if all(result['checks'].values()) else 1)
