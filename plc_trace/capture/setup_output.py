"""Select, verify and publish an entrance-two capture run."""
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from plc_trace.runtime.workflow import fingerprint
from plc_trace.runtime.run_layout import (
    LEGACY_DELIVERY, PROCESS, STATUS, checked_child, publish_run, publish_update, read_status, select_directory, status_file,
)

SCOPE_ACTIONS = {
    'scope_review_pending': 'review_scope',
    'scope_recheck_pending': 'recheck_scope',
}


EVIDENCE_FILES = frozenset({
    'capture_context.csv', 'optional_variables.csv', 'scope_candidates.jsonl', 'scope_results.json',
    'scope_recheck.json', 'step_array_coverage.csv', 'step_variable_discovery.json', 'unresolved_types.csv',
})
ROOT_FILES = {'static_variables.txt', 'missing_member_types.csv'}
_VENDOR_FILE = re.compile(r'.+_trace_config(?:_preview)?(?:_partial)?\.(?:csv|trace)')


def artifact_name(basename, *, preview=False):
    process_file = basename in EVIDENCE_FILES or basename == STATUS or preview
    return f'{PROCESS}/{basename}' if process_file else basename


def recorded_artifact(status, basename):
    """Resolve evidence against the particular generation that wrote the manifest."""
    hashes = status.get('artifact_sha256', {})
    for name in (artifact_name(basename), artifact_name(basename, preview=True), f'evidence/{basename}', basename):
        if name in hashes:
            return name
    return artifact_name(basename)


def _recorded_path(name, status, out):
    if not isinstance(name, str):
        raise ValueError(f'已有采集配置包含无效的产物路径：{name}')
    prefix, _, base = name.rpartition('/')
    if not base or any(c in base for c in '/\\:\x00') or base == STATUS:
        raise ValueError(f'已有采集配置包含无效的产物路径：{name}')
    old_flat = 'trace_targets_stage' not in status
    modern = status.get('process_dir') == str(out / PROCESS)
    preview = status.get('trace_targets_stage') == 'preview'
    vendor = bool(_VENDOR_FILE.fullmatch(base))
    if modern:
        valid = ((base in ROOT_FILES or base in EVIDENCE_FILES or vendor)
                 and name == artifact_name(base, preview=preview and (vendor or base == 'static_variables.txt')))
    elif prefix == 'evidence':
        valid = not old_flat and base in EVIDENCE_FILES
    else:
        valid = not prefix and (base in ROOT_FILES or vendor
                         or old_flat and (base in EVIDENCE_FILES or base == 'trace_targets_preview.txt'))
    path = checked_child(out, name)
    if not valid or (vendor and str(path) not in (status.get('preview_configuration'), status.get('configuration'))):
        raise ValueError(f'已有采集配置包含无效的产物路径：{name}')
    return path


def matches_request(status, out, request):
    return (status.get('mode') == 'trace_setup' and status.get('out') == str(out)
            and status.get('request_sha256') == request)


def legacy_pending(status, source, out, digest, task_name, every_n_cycles):
    """An explicitly targeted older pending run can be revalidated from its XML."""
    task = status.get('task_name') if status.get('task_name_source') == '用户指定' else None
    cycles = status.get('every_n_cycles') if status.get('every_n_cycles_source') == '用户指定' else None
    return ('request_sha256' not in status and status.get('status') == 'scope_review_pending'
            and status.get('selection_mode') == 'automatic' and status.get('out') == str(out)
            and status.get('source') == str(source) and status.get('source_sha256') == digest
            and task == task_name and cycles == every_n_cycles and bool(status.get('inventory_sha256')))


def select_run_dir(base, request, *, compatible=None):
    return select_directory(base, lambda status, path: matches_request(status, path, request), compatible)


def verify_files(out, status):
    hashes = status.get('artifact_sha256', {})
    legacy = 'trace_targets_stage' not in status
    required = {'static_variables.txt'}
    state = status.get('status')
    if state not in SCOPE_ACTIONS.keys() | {'needs_review', 'done', 'done_with_review'}:
        raise ValueError('已有采集配置的工作流状态无效，请核对后显式重建')
    if status.get('selection_mode') == 'automatic':
        required.update(('step_variable_discovery.json', 'scope_candidates.jsonl',
                         'optional_variables.csv', 'capture_context.csv'))
        if not legacy:
            required.add('step_array_coverage.csv')
        if state != 'scope_review_pending' and any(status.get(k) for k in
                ('scope_candidates', 'single_write_candidates', 'distributed_write_candidates')):
            required.add('scope_results.json')
    if state == 'scope_recheck_pending':
        required.update(('scope_recheck.json', 'scope_results.json'))
        if legacy:
            required.add('trace_targets_preview.txt')
        queue = recorded_artifact(status, 'scope_recheck.json')
        if status.get('scope_recheck') != str(out / queue) or status.get('configuration'):
            raise ValueError('范围补核目录的状态与交付文件不一致，请核对后显式重建')
    if not legacy:
        required = {recorded_artifact(status, name) for name in required}
        stage = 'preview' if state in SCOPE_ACTIONS else 'final'
        listing = (artifact_name('static_variables.txt', preview=stage == 'preview')
                   if 'process_dir' in status else 'static_variables.txt')
        if status.get('trace_targets_stage') != stage or status.get('trace_targets') != str(out / listing):
            raise ValueError('已有步序清单的阶段或交付路径与任务状态不一致，请核对后显式重建')
    for field in ('configuration', 'preview_configuration', 'trace_targets', 'member_type_template'):
        if not status.get(field) and not (field == 'configuration' and state in {'done', 'done_with_review'}):
            continue
        artifact = Path(status.get(field) or '')
        if not artifact.is_relative_to(out):
            raise ValueError('已有采集配置的交付路径无效，请核对后显式重建')
        required.add(artifact.relative_to(out).as_posix())
    if not isinstance(hashes, dict) or not required.issubset(hashes):
        raise ValueError('已有采集配置缺少文件校验记录，请显式重建')
    for name, expected in hashes.items():
        path = _recorded_path(name, status, out)
        if path.is_symlink() or not path.is_file() or fingerprint(path) != expected:
            raise ValueError(f'已有采集配置文件缺失或已修改：{name}。请核对后显式重建')


def verify_scope_upgrade(previous, roles, families):
    """A legacy timing claim can be reviewed in place without changing approved work."""
    by_name = {r['name'].casefold(): r for r in roles}
    fields = ('role', 'use', 'reason', 'basis', 'owner_scope', 'dedicated_step_array', 'interface_peer',
              'service_evidence', 'boundaries', 'timing_basis')
    for row in previous['decisions']:
        key = row['name'].casefold()
        if row.get('legacy_boundaries'):
            continue
        updated = by_name.get(key, {})
        if (any(row.get(field) != updated.get(field) for field in fields)
                or row['admission'] == 'captured' and updated.get('admission') != 'captured'):
            raise ValueError(f'补判只能更新缺少独立计时依据的历史判断：{row["name"]}')
    if any(family not in families for family in previous.get('station_families', ())):
        raise ValueError('补判须保留已核实的工位变量族')


def publish(out, files, *, force, completing, preview=False):
    marker = artifact_name(STATUS)
    with TemporaryDirectory(prefix='.trace-setup-', dir=out.parent) as temporary:
        stage = Path(temporary) / 'ready'
        stage.mkdir()
        (stage / PROCESS).mkdir()
        for name, contents in files.items():
            base = name.rpartition('/')[-1]
            if (not base or any(c in base for c in '/\\:\x00')
                    or not (base in ROOT_FILES or base in EVIDENCE_FILES or base == STATUS or _VENDOR_FILE.fullmatch(base))
                    or name != artifact_name(base, preview=preview)):
                raise ValueError(f'无效的采集产物路径：{name}')
            (stage / name).write_bytes(contents)
        if not completing:
            publish_run(out, stage, force)
            return
        previous = read_status(out)
        owned = dict(previous.get('artifact_sha256', {}))
        for key in owned:
            _recorded_path(key, previous, out)
        if ('artifact_sha256' not in previous and 'request_sha256' not in previous
                and previous.get('status') == 'scope_review_pending' and (out / 'static_variables.txt').is_file()):
            owned['static_variables.txt'] = fingerprint(out / 'static_variables.txt')
        previous_marker = status_file(out)
        if previous_marker.is_file():
            owned[previous_marker.relative_to(out).as_posix()] = fingerprint(previous_marker)
        publish_update(out, stage, owned, marker)
        if previous.get('delivery_dir') == str(out / LEGACY_DELIVERY):
            old = out / LEGACY_DELIVERY
            if not old.is_symlink() and old.is_dir() and not any(old.iterdir()):
                old.rmdir()
