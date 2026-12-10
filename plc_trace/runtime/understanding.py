"""Offline wait-step analysis of concrete source writes and optional sampled signals."""
import csv
import json
import sys
from collections import Counter
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory

from plc_trace import __version__
from plc_trace.analysis.wait_steps import WaitIndex
from plc_trace.analysis.step_duty import Duty
from plc_trace.source.ir.exits import analysis_report, exit_facts
from plc_trace.runtime.workflow import _check_output_location, fingerprint, lock_run_dir, pipeline_fingerprint
from plc_trace.runtime.run_layout import LEGACY_DELIVERY, PROCESS, STATUS, checked_child, publish_run, publish_update, read_status, task_root
from plc_trace.trace.trace_to_pairs import _specified_period, trace_input_digest
from plc_trace.trace.branch_visits import first_writes
from plc_trace.trace.wait_observations import Observations
from plc_trace.trace.phase_replay import build_phase_report

LABELS = {'wait': '等待', 'action': '动作', 'decision': '逻辑判断', 'mixed': '动作与等待并存', 'transition': '直接过渡', 'review': '待核'}


def add_arguments(parser):
    parser.add_argument('--source', required=True, help='PLC 源码 XML 或 SMC2')
    parser.add_argument('--step', action='append', metavar='变量=步号',
                        help='可重复，省略则分析全部有具体写步出口的步序')
    parser.add_argument('--trace', help='可选，Sysmac CSV、分卷目录或原生 .trace 文件')
    parser.add_argument('--sample-interval-ms', type=float, help='已知固定采样周期（毫秒）')
    parser.add_argument('--out', required=True, help='任务目录。可指定本次 Trace 运行目录以追加等待核对')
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
                         '起始步归属', '归属来源', '归属依据', '待核事项', '证据状态', '候选职责'])
        for step in steps:
            r = step.report
            trace = r.get('trace', {})
            duty = Duty(**r['duty'])
            handshake = dict.fromkeys(c['condition'] for e in r['exits'] for c in e['conditions'] if c['handshake_peers'])
            writer.writerow([step.channel, step.value, LABELS[r['classification']], ' / '.join(r['comments']),
                             ' / '.join(f"{e['to']} {LABELS[e['classification']]}" for e in r['exits']),
                             ' / '.join(handshake), ' / '.join(r['peer_controllers']), trace.get('segments'),
                             trace.get('observed_exits'), trace.get('complete_dwells'),
                             (trace.get('dwell_ms') or {}).get('median'), trace.get('sampled_release_events'),
                             trace.get('observed_condition_waits'), duty.display_kind, duty.level, duty.basis,
                             duty.review, duty.state, '、'.join(duty.candidates)])


def run(args):
    source = Path(args.source).resolve()
    trace = Path(args.trace).resolve() if args.trace else None
    out = task_root(args.out)
    _check_output_location(out)
    if any(p.is_relative_to(out) for p in [source, Path(args.source).absolute()]) or (
            trace and (trace.is_relative_to(out) or out.is_relative_to(trace) or Path(args.trace).absolute().is_relative_to(out))):
        raise ValueError('源码、采集与输出目录必须分开')
    if args.sample_interval_ms is not None:
        if not trace:
            raise ValueError('指定采样周期需要 --trace')
        _specified_period(args.sample_interval_ms)
    with lock_run_dir(out):
        parent = read_status(out)
        attached = parent.get('mode') == 'trace'
        evidence = Path(PROCESS) / '等待核对' if attached else Path(PROCESS)
        marker = (evidence / STATUS).as_posix()
        summary = 'wait_steps.csv'
        inputs = dict(source_sha256=fingerprint(source), trace_sha256=trace_input_digest(trace) if trace else None)
        pipeline = pipeline_fingerprint()
        if attached:
            prepared = checked_child(out, Path(PROCESS) / 'trace_prepared.json')
            if not prepared.is_file():
                raise ValueError('追加等待核对需要当前布局的 Trace 任务，请先用新版生成采集表')
            cached = json.loads(prepared.read_bytes())
            base = cached['inputs']
            if (parent.get('run_id') != cached['run_id'] or pipeline != base['pipeline_sha256']
                    or inputs['source_sha256'] != base['source_sha256']
                    or trace and inputs['trace_sha256'] != base['trace_sha256']):
                raise ValueError('等待核对与本轮 Trace 的源码、采集或程序版本不一致')
            if trace and args.sample_interval_ms is None:
                args.sample_interval_ms = base['options']['sample_interval_ms']
        elif parent and parent.get('mode') != 'wait-steps':
            raise ValueError('输出目录属于其他任务，请指定本次 Trace 目录或空目录')
        request = dict(**inputs, pipeline_sha256=pipeline, steps=sorted(set(args.step or ())),
                       sample_interval_ms=args.sample_interval_ms, parent_run_id=parent.get('run_id') if attached else None)
        current = checked_child(out, marker)
        prior = json.loads(current.read_bytes()) if current.is_file() else {}
        owned = {}
        if prior:
            if prior.get('mode') != 'wait-steps' or prior.get('out') != str(out):
                raise ValueError('已有核对文件不属于本次任务')
            prior_summary = (f'{LEGACY_DELIVERY}/{summary}' if prior.get('version') == '24.0.0'
                             and prior.get('delivery_dir') == str(out / LEGACY_DELIVERY) else summary)
            expected = {prior_summary, *((evidence / n).as_posix() for n in (
                'wait_steps.json', 'program_analysis.json', 'wait_observations.jsonl', 'trace_step_phases.json', 'trace_phase_visits.jsonl'))}
            owned = dict(prior.get('artifact_sha256', {}))
            if not {prior_summary, (evidence / 'wait_steps.json').as_posix()} <= owned.keys() <= expected:
                raise ValueError('已有等待核对报告的文件清单无效')
            current_hashes = {name: fingerprint(path) for name in owned
                              if (path := checked_child(out, name)).is_file()}
            if not args.force and current_hashes != owned:
                raise ValueError('已有等待核对文件缺失或已修改，请核对该次运行')
            owned = current_hashes
            owned[marker] = fingerprint(current)
            if not args.force and prior.get('request') == request:
                print(json.dumps(prior, ensure_ascii=False, indent=2))
                return prior
            if not args.force:
                raise ValueError('已有其它范围的等待核对，请合并 --step 并用 --force 替换本次核对')
        elif not attached and out.exists() and (not out.is_dir() or (any(out.iterdir()) and not args.force)):
            raise ValueError('请指定空的输出目录，或用 --force 归档已有工作流结果')
        print('解析 PLC 写步出口、放行条件与信号写入点', file=sys.stderr, flush=True)
        index = WaitIndex(source)
        steps = [index.analyze(*key) for key in index.targets(args.step)]
        if not steps:
            raise ValueError('源码中没有找到可解析的具体写步出口')
        with TemporaryDirectory(dir=out.parent, prefix='.plc-waits-') as temporary:
            staged_run = Path(temporary) / 'result'
            stage = staged_run / evidence
            stage.mkdir(parents=True)
            recordings = []
            if trace:
                print('逐次核对采样边界、对端步序与已采集的条件', file=sys.stderr, flush=True)
                @lru_cache(maxsize=1024)
                def resolve_first(key):
                    _, outcomes = index.index.project([key])
                    return first_writes(outcomes[key])

                with (stage/'wait_observations.jsonl').open('w', encoding='utf-8') as stream:
                    replay = Observations(steps, lambda event: stream.write(json.dumps(event, ensure_ascii=False,
                                          allow_nan=False, separators=(',', ':')) + '\n'), index.trace_aliases(), resolve_first)
                    recordings = replay.run(trace, args.sample_interval_ms)
            plans = {edge.write.id: edge.report['phase_plan'] for step in steps for edge in step.exits
                     if edge.report.get('phase_plan')}
            observations = {(s.channel.casefold(), s.value, to) for s in steps
                            for to in s.report.get('trace', {}).get('exit_counts', {})}
            _, outcomes = index.index.project(observations) if plans and observations else ({}, {})
            phase_counts = build_phase_report(stage, plans, plans, outcomes, index.trace_aliases(),
                                              trace, args.sample_interval_ms)
            counts = Counter(s.report['classification'] for s in steps)
            csv_summary(staged_run / summary, steps)
            exits = {e.write.id: exit_facts(index, e.write, e.report) for s in steps for e in s.exits}
            program = analysis_report(index, exits)
            write_json(stage/'program_analysis.json', program)
            write_json(stage/'wait_steps.json', dict(schema='plc-wait-steps/v4', dialect=index.dialect,
                       source_issues=index.issues, recordings=recordings, steps=[s.report for s in steps]))
            if inputs['source_sha256'] != fingerprint(source) or (trace and inputs['trace_sha256'] != trace_input_digest(trace)):
                raise ValueError('运行中源文件或采集发生变化，请使用同一份输入重试')
            status = dict(mode='wait-steps', version=__version__, out=str(out), source=str(source),
                          trace=str(trace) if trace else None, **inputs, pipeline_sha256=pipeline, request=request,
                          process_dir=str(out / evidence), delivery_dir=str(out), summary=str(out / summary),
                          semantic_quality=program['quality'], source_steps=len(steps), classifications=counts, recordings=len(recordings), step_phases=phase_counts,
                          status='done_with_review' if any(v for k,v in index.issues.items() if k != 'adapter_counts') or counts['review'] or phase_counts['review_exits'] or any(
                              s.report['unresolved_exits'] or any(e['competing_write'] or e['classification']=='review'
                              for e in s.report['exits']) or (trace and not s.report['trace']['observed_exits'])
                              for s in steps) else 'done')
            status['artifact_sha256'] = {p.relative_to(staged_run).as_posix(): fingerprint(p)
                                         for p in staged_run.rglob('*') if p.is_file()}
            write_json(staged_run / marker, status)
            if attached:
                publish_update(out, staged_run, owned, marker, archive=bool(prior))
            else:
                publish_run(out, staged_run, args.force)
    print(json.dumps(status, ensure_ascii=False, indent=2))
    return status
