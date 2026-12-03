"""Offline wait-step analysis of concrete source writes and optional sampled signals."""
import csv
import json
import os
import sys
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from plc_trace import __version__
from plc_trace.analysis.wait_steps import WaitIndex
from plc_trace.runtime.workflow import _check_output_location, _fresh_output, fingerprint, lock_run_dir, pipeline_fingerprint
from plc_trace.trace.trace_to_pairs import _specified_period, trace_input_digest
from plc_trace.trace.wait_observations import Observations
from plc_trace.trace.phase_replay import build_phase_report

LABELS = {'wait': '等待', 'action': '动作', 'decision': '逻辑判断', 'mixed': '动作与等待并存', 'transition': '直接过渡', 'review': '待核'}


def add_arguments(parser):
    parser.add_argument('--source', required=True, help='PLC 源码 XML 或 SMC2')
    parser.add_argument('--step', action='append', metavar='变量=步号',
                        help='可重复，省略则分析全部有具体写步出口的步序')
    parser.add_argument('--trace', help='可选，Sysmac CSV、分卷目录或原生 .trace 文件')
    parser.add_argument('--sample-interval-ms', type=float, help='已知固定采样周期（毫秒）')
    parser.add_argument('--out', required=True, help='独立运行目录')
    parser.add_argument('--force', action='store_true', help='归档已有工作流产物后重新生成')


def write_json(path, data):
    with path.open('w', encoding='utf-8') as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write('\n')


def csv_summary(path, steps):
    with path.open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['步序变量', '步号', '源码判定', '步注释', '出口与判定', '握手许可条件',
                         '对端步序', '观测停留段', '观测退出次数', '完整停留次数', '停留中位数(ms)', '采样见门控放行次数', '实测条件等待次数',
                         '起始步归属', '归属来源', '归属依据', '待核事项'])
        for step in steps:
            r = step.report
            trace = r.get('trace', {})
            handshake = dict.fromkeys(c['condition'] for e in r['exits'] for c in e['conditions'] if c['handshake_peers'])
            writer.writerow([step.channel, step.value, LABELS[r['classification']], ' / '.join(r['comments']),
                             ' / '.join(f"{e['to']} {LABELS[e['classification']]}" for e in r['exits']),
                             ' / '.join(handshake), ' / '.join(r['peer_controllers']), trace.get('segments'),
                             trace.get('observed_exits'), trace.get('complete_dwells'),
                             (trace.get('dwell_ms') or {}).get('median'), trace.get('sampled_release_events'),
                             trace.get('observed_condition_waits'), *(r['duty'][k] for k in ('kind', 'level', 'basis', 'review'))])


def run(args):
    source = Path(args.source).resolve()
    trace = Path(args.trace).resolve() if args.trace else None
    out = Path(args.out).resolve()
    _check_output_location(out)
    if any(p.is_relative_to(out) for p in [source, Path(args.source).absolute()]) or (
            trace and (trace.is_relative_to(out) or out.is_relative_to(trace) or Path(args.trace).absolute().is_relative_to(out))):
        raise ValueError('源码、采集与输出目录必须分开')
    if args.sample_interval_ms is not None:
        if not trace:
            raise ValueError('指定采样周期需要 --trace')
        _specified_period(args.sample_interval_ms)
    with lock_run_dir(out):
        if out.exists() and (not out.is_dir() or (any(out.iterdir()) and not args.force)):
            raise ValueError('请指定空的输出目录，或用 --force 归档已有工作流结果')
        inputs = dict(source_sha256=fingerprint(source), trace_sha256=trace_input_digest(trace) if trace else None)
        print('解析 PLC 写步出口、放行条件与信号写入点', file=sys.stderr, flush=True)
        index = WaitIndex(source)
        steps = [index.analyze(*key) for key in index.targets(args.step)]
        if not steps:
            raise ValueError('源码中没有找到可解析的具体写步出口')
        with TemporaryDirectory(dir=out.parent, prefix='.plc-waits-') as temporary:
            stage = Path(temporary) / 'result'
            stage.mkdir()
            recordings = []
            if trace:
                print('逐次核对采样边界、对端步序与已采集的条件', file=sys.stderr, flush=True)
                with (stage/'wait_observations.jsonl').open('w', encoding='utf-8') as stream:
                    replay = Observations(steps, lambda event: stream.write(json.dumps(event, ensure_ascii=False,
                                          allow_nan=False, separators=(',', ':')) + '\n'), index.trace_aliases())
                    recordings = replay.run(trace, args.sample_interval_ms)
            plans = {edge.write.id: edge.report['phase_plan'] for step in steps for edge in step.exits
                     if edge.report.get('phase_plan')}
            observations = {(s.channel.casefold(), s.value, to) for s in steps
                            for to in s.report.get('trace', {}).get('exit_counts', {})}
            _, outcomes = index.index.project(observations) if plans and observations else ({}, {})
            phase_counts = build_phase_report(stage, plans, plans, outcomes, index.trace_aliases(),
                                              trace, args.sample_interval_ms)
            counts = Counter(s.report['classification'] for s in steps)
            csv_summary(stage/'wait_steps.csv', steps)
            write_json(stage/'wait_steps.json', dict(schema='plc-wait-steps/v2', dialect=index.dialect,
                       source_issues=index.issues, recordings=recordings, steps=[s.report for s in steps]))
            if inputs['source_sha256'] != fingerprint(source) or (trace and inputs['trace_sha256'] != trace_input_digest(trace)):
                raise ValueError('运行中源文件或采集发生变化，请使用同一份输入重试')
            status = dict(mode='wait-steps', version=__version__, out=str(out), source=str(source),
                          trace=str(trace) if trace else None, **inputs, pipeline_sha256=pipeline_fingerprint(),
                          source_steps=len(steps), classifications=counts, recordings=len(recordings), step_phases=phase_counts,
                          status='done_with_review' if any(v for k,v in index.issues.items() if k != 'adapter_counts') or counts['review'] or phase_counts['review_exits'] or any(
                              s.report['unresolved_exits'] or any(e['competing_write'] or e['classification']=='review'
                              for e in s.report['exits']) or (trace and not s.report['trace']['observed_exits'])
                              for s in steps) else 'done')
            write_json(stage/'workflow_status.json', status)
            previous = _fresh_output(out, args.force)
            try:
                out.rmdir()
                os.replace(stage, out)
            except OSError:
                if previous and not out.exists():
                    Path(previous).rename(out)
                raise
    print(json.dumps(status, ensure_ascii=False, indent=2))
    return status
