#!/usr/bin/env python3
"""Trace analysis and capture setup using the full workflow source pipeline."""
import argparse, hashlib, json, sys
from pathlib import Path
from tempfile import TemporaryDirectory
from plc_trace import __version__
from plc_trace.runtime.run_layout import PROCESS, STATUS, checked_child, publish_update, read_status, select_directory, task_root
from plc_trace.runtime.workflow import create, fingerprint, lock_run_dir, pipeline_fingerprint

def _extract_source_evidence(src,out,include_comments=True,include_station_identity=True):
  """Extract variable_docs + station_identity (+ step_comments + network_comments
  when include_comments=True).  Each step is non-fatal — failure only degrades
  display names or descriptions, never blocks the main extraction.
  Called by the same Trace preparation path as full-workflow."""
  try:
   from plc_trace.source.extract_variable_docs import extract as extract_vdocs
   from plc_trace.source.variable_terms import TERMS_FILE
   extract_vdocs(str(src),str(out/'variable_documentation.json'),terms_path=out/TERMS_FILE)
  except Exception as exc:
   print(f'variable_documentation 提取失败（不影响主流程）：{exc}',file=sys.stderr)
  if include_comments:
   try:
    from plc_trace.source.extract_network_comments import extract as extract_ncomments
    extract_ncomments(str(src),str(out/'network_comments.json'))
   except Exception as exc:
    print(f'network_comments 提取失败（不影响主流程）：{exc}',file=sys.stderr)
   try:
    from plc_trace.source.extract_step_comments import extract as extract_scomments
    extract_scomments(str(src),str(out/'step_comments.json'))
   except Exception as exc:
    print(f'step_comments 提取失败（不影响主流程）：{exc}',file=sys.stderr)
  if include_station_identity:
   try:
    from plc_trace.output.station_identity import build_identity
    si_map,_=build_identity(str(out))
    (out/'station_identity.json').write_text(json.dumps(si_map,ensure_ascii=False,indent=1),encoding='utf-8')
   except Exception as exc:
    print(f'station_identity 构建失败（不影响主流程）：{exc}',file=sys.stderr)


_TRACE_PREPARED = 'trace_prepared.json'
_TRACE_STATS = ('variables_total', 'variables_active', 'total_jumps', 'cycles_detected',
                'unique_pairs', 'pairs_with_action_vars', 'pairs_with_step_comment',
                'pairs_reset_exit', 'review_count', 'source_relations', 'source_evidence_audit',
                'proc_name', 'trace_input', 'common_gap_count', 'channel_gap_count',
                'valid_dwell_count', 'partial_dwell_count', 'pairs_without_valid_duration', 'action_branches')


def _trace_inputs(src, trace, args):
 from plc_trace.trace.trace_to_pairs import trace_input_digest
 from plc_trace.description.trace_description_context import SCHEMA
 from plc_trace.source.hmi_index import selected_input
 selection = selected_input(getattr(args, 'hmi', None), getattr(args, 'hmi_index', None))
 return {
     **({'hmi': {'kind':selection[0], 'path':str(selection[1]), 'sha256':fingerprint(selection[1])}} if selection else {}),
     'source': str(src), 'source_sha256': fingerprint(src),
     'trace': str(trace), 'trace_sha256': trace_input_digest(trace),
     'branch_index_sha256': fingerprint(Path(args.branch_index)) if args.branch_index else None,
     'decision_reference_sha256': fingerprint(Path(args.decision_reference)) if getattr(args, 'decision_reference', None) else None,
     'manual_decision_ends_sha256': fingerprint(Path(args.manual_decision_ends)) if getattr(args, 'manual_decision_ends', None) else None,
     'description_schema': SCHEMA, 'pipeline_sha256': pipeline_fingerprint(),
     'options': {name: getattr(args, name) for name in ('batch_size', 'pattern', 'proc_name', 'sample_interval_ms')},
 }


def _trace_prepared_files(out):
 files = sorted(p for suffix in ('csv', 'json', 'jsonl') for p in out.glob(f'trace_*.{suffix}')
                if p.name != _TRACE_PREPARED)
 files += [out/'action_desc_a.csv', out/'workflow_manifest.json']
 for name in ('variable_documentation.json', 'step_comments.json', 'station_identity.json',
              'native_command_evidence.csv', 'plcopen_action_trace.csv', 'source_stage_candidates.csv',
              'source_transition_edges.csv', 'source_branch_index.json', 'program_analysis.json', 'indexed_candidates.csv', 'indexed_events.csv'):
  if (out/name).is_file():
   files.append(out/name)
 from plc_trace.source.hmi_index import INDEX, BINDINGS
 files += [out/p for p in (INDEX, BINDINGS) if (out/p).is_file()]
 files += sorted((out/'batches_desc').glob('*.input.json'))
 return {p.relative_to(out).as_posix(): fingerprint(p) for p in files}


def _run_trace_mode(src,root,args,inputs=None):
 """Prepare observed Trace pairs, then validate descriptions and render."""
 out = checked_child(root, PROCESS)
 trace = Path(args.trace).resolve()
 if not src.is_file():
  raise FileNotFoundError(f'PLC源码不存在：{src}')
 if not trace.exists():
  raise FileNotFoundError(f'Trace输入不存在：{trace}')
 from plc_trace.output.utils import infer_proc_name
 proc_name = infer_proc_name(str(src), str(root), args.proc_name)
 reference = getattr(args, 'manual_decision_ends', None) or getattr(args, 'decision_reference', None)
 if reference:
  from plc_trace.trace.process_visits import reference_targets
  if Path(reference).resolve().is_relative_to(root):
   raise ValueError('人工判断终点文件须位于本次输出目录之外')
  reference_targets(reference)
 if args.branch_index and Path(args.branch_index).resolve().is_relative_to(root):
  raise ValueError('复用索引须位于本次输出目录之外')
 if root.is_relative_to(trace) or any(p.is_relative_to(root) for p in (src,trace,Path(args.source).absolute(),Path(args.trace).absolute())):
  raise ValueError('输出目录须与PLC源码和Trace输入分开')
 cache_path = out/_TRACE_PREPARED
 inputs = inputs or _trace_inputs(src, trace, args)
 hmi = inputs.get('hmi')
 if hmi and Path(hmi['path']) in (src, trace):
  raise SystemExit('HMI 工程、PLC 源码和 Trace 需要各自的输入')
 if hmi and any(Path(p).resolve().is_relative_to(root) or root.is_relative_to(Path(p).resolve())
                for p in (hmi['path'], args.hmi or args.hmi_index)):
  raise ValueError('HMI 输入须位于本次输出目录之外')
 cached = None
 if args.resume:
  try:
   cached = json.loads(cache_path.read_text(encoding='utf-8'))
   manifest = json.loads((out/'workflow_manifest.json').read_text(encoding='utf-8'))
   if (manifest.get('mode') != 'trace' or not cached['run_id'] or cached['run_id'] != manifest.get('run_id')
       or cached['inputs'] != inputs or cached['files'] != _trace_prepared_files(out)
       or not set((*_TRACE_STATS, 'candidate_count')) <= cached['stats'].keys()
       or (out/'final_prediction_pairs.csv').exists()):
    raise ValueError('输入或准备产物已变化')
  except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
   raise SystemExit(f'Trace准备结果无法续跑（{exc}）。请用新目录或显式 --force 重建。') from exc
 stats = {'version':__version__,'mode':'trace','source':str(src),'trace':str(trace),'out':str(root),
          'process_dir':str(out),'delivery_dir':str(root),'request_sha256':_request_id(inputs),
          'preparation_reused': cached is not None}
 stage = 'source'
 previous_book = None
 try:
  if cached is None:
   print('Trace [1/4] 解析 PLC 源码并准备候选批次', file=sys.stderr, flush=True)
   manifest = create(str(src),str(root),batch_size=args.batch_size,
                     pattern=args.pattern,force=args.force,trace=trace,mode='trace',task_request=stats['request_sha256'])
   stats.update(run_id=manifest['run_id'],previous_output=manifest['previous_output'],
                candidate_count=manifest.get('candidate_count',0))

   stage = 'source_evidence'
   print('Trace [2/4] 提取源码变量文档和工位身份', file=sys.stderr, flush=True)
   _extract_source_evidence(src,out,include_comments=manifest['extraction']['format'] != 'plcopen')

   stage = 'trace'
   print('Trace [3/4] 解析采集数据并汇总状态对', file=sys.stderr, flush=True)
   from plc_trace.trace.trace_to_pairs import generate as gen_trace_pairs
   trace_stats = gen_trace_pairs(str(trace),str(out),source=str(src),pattern=args.pattern,
                                 proc_name=proc_name,
                                 sample_interval_ms=args.sample_interval_ms, action_branches=True, branch_index=args.branch_index,
                                 decision_reference=getattr(args, 'decision_reference', None),
                                 manual_decision_ends=getattr(args, 'manual_decision_ends', None))
   stats.update({k: trace_stats[k] for k in _TRACE_STATS})
   analysis_file = out/'program_analysis.json'
   if analysis_file.is_file():
    stats['semantic_quality'] = json.loads(analysis_file.read_bytes())['quality']
   if hmi:
    stage = 'hmi'
    from plc_trace.description.hmi_terms import prepare as prepare_hmi
    stats['hmi'] = prepare_hmi((hmi['kind'], Path(hmi['path'])), src, out, inputs['source_sha256'],
                               manifest['extraction']['format'] == 'plcopen')
   stage = 'description'
   print('Trace [4/4] 准备动作描述批次', file=sys.stderr, flush=True)
   from plc_trace.description.action_describe import cmd_a, cmd_build
   cmd_a(str(out))
   cmd_build(str(out))
   if _trace_inputs(src, trace, args) != inputs:
    raise ValueError('准备过程中源码、Trace或程序发生变化，请重建')
   prepared = {'run_id': stats['run_id'], 'inputs': inputs, 'files': _trace_prepared_files(out),
               'stats': {k: stats[k] for k in (*_TRACE_STATS, 'candidate_count', 'hmi', 'semantic_quality') if k in stats}}
   tmp_path = cache_path.with_suffix('.tmp')
   tmp_path.write_text(json.dumps(prepared, ensure_ascii=False, indent=2), encoding='utf-8')
   tmp_path.replace(cache_path)
  else:
   previous_book = read_status(root).get('workstation_xlsx')
   print('Trace 续跑：准备产物已核验，合并 B 档结果并刷新交付表', file=sys.stderr, flush=True)
   stats.update(cached['stats'],run_id=cached['run_id'])

  stage = 'description'
  from plc_trace.description.action_describe import cmd_validate
  cmd_validate(str(out), stats=stats)

  stage = 'workbook'
  from plc_trace.output.gen_workstation_xlsx import generate as gen_ws
  proc = stats['proc_name'] or '工序'
  pending = bool(stats['b_tier_pending_rows'] or stats['b_tier_invalid_rows'])
  filename = f'{proc}_trace步序采集表.xlsx'
  workbook = checked_child(root, Path(PROCESS) / filename if pending else filename)
  marker = (Path(PROCESS) / STATUS).as_posix()
  old_status = read_status(root)
  previous_book = old_status.get('workstation_xlsx')
  owned = {marker: fingerprint(root / marker)} if (root / marker).is_file() else {}
  if previous_book:
   old_path = Path(previous_book['out'])
   if (old_status.get('run_id') != stats['run_id'] or old_path not in (out / filename, root / filename)):
    raise ValueError('已有采集表不属于本次运行')
   if old_path.exists():
    owned[old_path.relative_to(root).as_posix()] = previous_book['sha256']
  from plc_trace.trace.branch_report import BRANCH_FILE
  with TemporaryDirectory(dir=out, prefix='.workbook-') as temporary:
   ready = Path(temporary) / 'ready'
   staged = ready / workbook.relative_to(root)
   staged.parent.mkdir(parents=True)
   rendered = gen_ws(str(out/BRANCH_FILE),out=str(staged),proc_name=proc,run=str(out),sheet='trace步序采集表')
   stats['workstation_xlsx'] = dict(rendered, out=str(workbook), stage='preview' if pending else 'final', sha256=fingerprint(staged))
   if pending:
    stats['status'] = 'prepared_b_tier_pending'
   elif (stats['action_branches']['review_pairs'] or stats['review_count'] or stats['description_review_count'] or stats['channel_gap_count']
         or stats['pairs_without_valid_duration'] or stats['common_gap_count']
         or stats['action_branches'].get('process_stages', {}).get('timing_disagreements')
         or stats['action_branches'].get('process_stages', {}).get('unmatched_references')
         or 'unresolved_device_coverage' in stats.get('semantic_quality', {}).get('diagnostics', ())
         or rendered['action_kind_review_rows'] or rendered['action_kind_route_review_rows']):
    stats['status'] = 'done_with_review'
   else:
    stats['status'] = 'done'
   status = json.dumps(stats,ensure_ascii=False,indent=2)
   (ready / PROCESS).mkdir(exist_ok=True)
   (ready / marker).write_text(status,encoding='utf-8')
   publish_update(root, ready, owned, marker)
 except Exception as exc:
  stats.update(status='xlsx_failed' if stage == 'workbook' else 'failed', failed_stage=stage, error=str(exc))
  if previous_book:
   stats['workstation_xlsx'] = previous_book
  else:
   stats.pop('workstation_xlsx', None)
  status = json.dumps(stats,ensure_ascii=False,indent=2)
  if stats.get('run_id'):
   status_path = checked_child(root, Path(PROCESS) / STATUS)
   tmp_path = status_path.with_suffix('.tmp')
   tmp_path.write_text(status,encoding='utf-8')
   tmp_path.replace(status_path)
 print(status)
 if 'error' in stats:
  sys.exit(2)


def _request_id(inputs):
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def _trace_command(args):
    from plc_trace.output.utils import infer_proc_name
    src = Path(args.source).resolve()
    if args.out:
        root = task_root(args.out)
        with lock_run_dir(root):
            return _run_trace_mode(src, root, args)
    base = Path(args.output_root).resolve() / (infer_proc_name(src) + '_trace')
    with lock_run_dir(base.with_name(base.name + '.selection')):
        inputs = _trace_inputs(src, Path(args.trace).resolve(), args)
        request = _request_id(inputs)
        def matches(status, path):
            return (status.get('mode') == 'trace' and status.get('out') == str(path)
                    and status.get('request_sha256') == request)
        root = select_directory(base, matches)
        root = task_root(root)
        args.resume = args.resume or (not args.force and matches(read_status(root), root))
        with lock_run_dir(root):
            return _run_trace_mode(src, root, args, inputs)


def _expand_trace_shorthand(parser, args):
    """Translate the two Trace conversation forms to existing subcommands."""
    if not args or args[0].startswith('-') or Path(args[0]).suffix.lower() not in ('.xml', '.smc2', '.txt'):
        return args

    routes = {'-t': ('trace', '--trace'), '--trace-setup': ('trace-setup', '--pattern')}
    marker_index = next((i for i in range(1, len(args)) if args[i] in routes), None)
    if marker_index is None:
        parser.error('Trace 简写须为 源码 Trace路径 [HMI工程路径] -t 或 源码 [模式1 模式2 ...] --trace-setup')
    source, values, marker = args[0], args[1:marker_index], args[marker_index]
    if ((marker == '-t' and len(values) not in (1, 2))
            or any(not value.strip() or value.startswith('-') for value in values)):
        parser.error('Trace 采集输入 Trace 路径和可选 HMI 工程路径，采集配置输入匹配模式')
    if marker == '-t' and len(values) == 2 and Path(values[1]).resolve() in (Path(source).resolve(), Path(values[0]).resolve()):
        parser.error('HMI 工程、PLC 源码和 Trace 需要各自的输入')
    suffix = args[marker_index + 1:]
    root = Path('outputs')
    if '-output' in suffix:
        if suffix.index('-output') != len(suffix) - 2 or not suffix[-1].strip() or suffix[-1].startswith('-'):
            parser.error('简写的输出选项须在末尾写成 -output "输出根目录"')
        root = Path(suffix[-1])
        suffix = suffix[:-2]
    if suffix:
        if marker != '--trace-setup':
            parser.error('Trace 分析简写仅接受末尾的 -output "输出根目录"')
        from plc_trace.capture.extract_step_variables import add_task_arguments
        sampling = argparse.ArgumentParser(prog=parser.prog + ' … --trace-setup', add_help=False, allow_abbrev=False)
        add_task_arguments(sampling)
        sampling.parse_args(suffix)

    mode, option = routes[marker]
    options = [f'{option}={value}' for value in values]
    if marker == '-t' and len(values) == 2:
        options[1] = f'--hmi={values[1]}'
    command = [mode, f'--source={source}', *options, *suffix]
    return [*command, f'-output={root}']


def main():
 p=argparse.ArgumentParser(description='PLC Trace 步序采集与采集配置')
 p.add_argument('--version', action='version', version=f'%(prog)s {__version__}')
 p.epilog = ('Trace 简写可用 源码 Trace路径 [HMI工程路径] -t [-output 输出根目录] '
             '或 源码 [模式1 模式2 ...] --trace-setup [任务选项] [-output 输出根目录]')
 sub=p.add_subparsers(dest='mode',required=True)
 x=sub.add_parser('trace',help='trace步序采集模式：trace跳变→状态对→A/B档动作描述→交付表')
 x.add_argument('--source',required=True,help='PLC源码XML路径（用于动作变量映射/步注释/工位身份）')
 hmi=x.add_mutually_exclusive_group()
 hmi.add_argument('--hmi',help='可选 HMI 编译工程或工程目录，用于动作描述命名')
 hmi.add_argument('--hmi-index',help='可选，复用独立的 plc.hmi-terms.v1 JSON 索引')
 endpoints=x.add_mutually_exclusive_group()
 endpoints.add_argument('--manual-decision-ends',metavar='JSON',help='将人工指定的终值表达式及其配对时长用于主表')
 endpoints.add_argument('--decision-reference',metavar='JSON',help='逐次对照人工终值，主表按源码选择写点计时')
 x.add_argument('--branch-index',help='可选，复用同版源码和解析程序生成的 source_branch_index.json')
 x.add_argument('--trace',required=True,help='trace输入：TwinCAT .trace文件 / Sysmac CSV表 / Sysmac采集目录')
 x.add_argument('--sample-interval-ms',type=float,help='已知固定采样周期(ms)，可用于识别异常间隔及重建精度不足的 Sysmac 时间')
 x.add_argument('--proc-name',default=None,help='工序名称；缺省优先使用源码所在工序目录名')
 target=x.add_mutually_exclusive_group(required=True)
 target.add_argument('--out',help='本次任务目录')
 target.add_argument('-output',dest='output_root',help='在此根目录按工序和采集选用任务目录')
 x.add_argument('--pattern',default=None,help='可选：变量名称过滤模式（glob或re:前缀正则）')
 x.add_argument('--batch-size',type=int,default=120)
 execution=x.add_mutually_exclusive_group()
 execution.add_argument('--force',action='store_true',help='归档旧输出目录并从空目录开始')
 execution.add_argument('--resume',action='store_true',help='校验并合并同一轮的B档批次')
 x.set_defaults(func=_trace_command)
 from plc_trace.capture.extract_step_variables import add_arguments as setup_arguments, run as trace_setup
 x=sub.add_parser('trace-setup',help='从源码提取变量并生成 Trace 采集配置')
 setup_arguments(x)
 x.set_defaults(func=trace_setup)
 from plc_trace.runtime.understanding import add_arguments as wait_arguments, run as wait_steps
 x=sub.add_parser('wait-steps',help='分析等待步、各出口的放行条件及可选 Trace 证据')
 wait_arguments(x)
 x.set_defaults(func=wait_steps)
 a=p.parse_args(_expand_trace_shorthand(p, sys.argv[1:]))
 a.func(a)
if __name__=='__main__':main()
