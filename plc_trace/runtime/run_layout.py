"""Public task directory and transactional publication shared by the three CLI modes."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

DELIVERY = '交付'
PROCESS = '过程'
HISTORY = '历史运行'
STATUS = 'workflow_status.json'


def task_root(path):
    path = Path(path)
    if path.is_symlink():
        raise ValueError('任务根目录不能是符号链接')
    root = path.resolve()
    for ancestor in (root, *root.parents):
        if ancestor.name in (PROCESS, DELIVERY):
            process = ancestor.parent / PROCESS
            if any((process / marker).is_file() for marker in (STATUS, 'workflow_manifest.json')):
                raise ValueError(f'--out 需要任务根目录：{ancestor.parent}')
    return root


def status_file(root):
    """Old flat runs remain readable. A new run's status lives with its evidence."""
    process = root / PROCESS
    if process.is_symlink():
        raise ValueError(f'过程目录不能指向其它位置：{process}')
    return (process if process.is_dir() else root) / STATUS


def read_status(root):
    path = status_file(root)
    preparing = not path.exists() and path.parent == root / PROCESS
    if preparing:
        path = path.with_name('workflow_manifest.json')
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        value = json.loads(path.read_bytes())
    except (FileNotFoundError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    if preparing:
        return dict(value, out=str(root)) if value.get('mode') == 'trace' and value.get('request_sha256') else {}
    return value


def process_directory(run):
    root = Path(run)
    return status_file(root).parent


def checked_child(root, name):
    """Reject redirected children, including broken links, before publication."""
    path = root / name
    if not path.is_relative_to(root) or '..' in path.relative_to(root).parts:
        raise ValueError(f'无效的产物路径：{name}')
    for part in (path, *path.parents):
        if part == root:
            break
        if part.is_symlink():
            raise ValueError(f'目标文件或证据目录指向其它位置：{part}')
    return path


def select_directory(base, match, compatible=None):
    """Use a matching run before an empty slot, even when directory numbers have gaps."""
    occupied, older = set(), []
    stem = os.path.normcase(base.name)
    for path in base.parent.iterdir() if base.parent.is_dir() else ():
        name = os.path.normcase(path.name)
        if name == stem:
            index = 1
        elif name.startswith(stem + '_'):
            suffix = name[len(stem) + 1:]
            if not suffix.isascii() or not suffix.isdecimal() or suffix.startswith('0') or int(suffix) < 2:
                continue
            index = int(suffix)
        else:
            continue
        if not path.is_symlink() and path.is_dir():
            status = read_status(path)
            if match(status, path):
                return path
            if compatible and compatible(status, path):
                older.append((index, path))
            if not any(path.iterdir()):
                continue
        occupied.add(index)
    if older:
        return min(older)[1]
    index = 1
    while index in occupied:
        index += 1
    return base if index == 1 else base.with_name(f'{base.name}_{index}')


def publish_run(root, stage, force=False):
    """Install a staged run. Keep previous versions inside the new process directory."""
    for name in (PROCESS, DELIVERY):
        (stage / name).mkdir(exist_ok=True)
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        raise ValueError(f'输出路径须为运行目录：{root}')
    previous = None
    prior_history = None
    if root.exists() and any(root.iterdir()):
        if not force:
            raise SystemExit(f'请指定空目录，或用 --force 归档已有工作流结果：{root}')
        marker_dir = status_file(root).parent
        if not any((marker_dir / n).is_file() and not (marker_dir / n).is_symlink()
                   for n in (STATUS, 'workflow_manifest.json')):
            raise ValueError(f'目录非空且未识别到工作流产物：{root}')
        history = stage / PROCESS / HISTORY
        old = root / PROCESS / HISTORY
        if marker_dir == root / PROCESS and old.is_dir() and not old.is_symlink():
            old.rename(history)
            prior_history = old
        else:
            history.mkdir()
        previous = history / uuid4().hex
        try:
            root.rename(previous)
        except BaseException:
            if prior_history:
                history.rename(prior_history)
            raise
    elif root.exists():
        root.rmdir()
    try:
        stage.rename(root)
    except BaseException:
        if previous:
            previous.rename(root)
        if prior_history:
            history.rename(prior_history)
        raise
    return str(root / previous.relative_to(stage)) if previous else None


def publish_update(root, stage, owned, marker, *, archive=False):
    """Replace only verified task files, install the status last and roll back on failure."""
    from plc_trace.runtime.workflow import fingerprint
    new = {p.relative_to(stage).as_posix() for p in stage.rglob('*') if p.is_file()}
    keys = sorted(owned.keys() | new, key=lambda key: (key == marker, key))
    with TemporaryDirectory(dir=stage.parent, prefix='rollback-') as temp:
        backup = Path(temp) / 'files'
        backup.mkdir()
        saved, installed, created = [], [], []
        try:
            for name in (DELIVERY, PROCESS):
                if (stage / name).is_dir():
                    folder = checked_child(root, name)
                    if not folder.exists():
                        folder.mkdir()
                        created.append(folder)
            for key in keys:
                path = checked_child(root, key)
                if key in owned:
                    if not path.is_file() or fingerprint(path) != owned[key]:
                        raise ValueError(f'待更新的采集产物缺失或已修改：{path}')
                elif path.exists():
                    raise ValueError(f'目标位置已有其他文件，请核对：{path}')
                if not archive and key in owned and key in new and fingerprint(stage / key) == owned[key]:
                    continue
                if key in owned:
                    old = backup / key
                    old.parent.mkdir(parents=True, exist_ok=True)
                    path.replace(old)
                    saved.append(key)
                if key in new:
                    for parent in reversed(path.parents):
                        if parent.is_relative_to(root) and not parent.exists():
                            parent.mkdir()
                            created.append(parent)
                    (stage / key).replace(path)
                    installed.append(key)
            if archive and saved:
                history = checked_child(root, Path(PROCESS) / HISTORY)
                history.mkdir(exist_ok=True)
                backup.rename(history / uuid4().hex)
        except BaseException:
            for key in reversed(installed):
                (root / key).unlink()
            for key in reversed(saved):
                (backup / key).replace(root / key)
            for path in reversed(created):
                path.rmdir()
            raise
    # A migrated checkpoint may have an empty legacy evidence directory.
    for folder in {Path(key).parent for key in owned.keys() - new}:
        path = root / folder
        if folder.parts and folder.as_posix() not in (PROCESS, DELIVERY) and path.is_dir() and not any(path.iterdir()):
            path.rmdir()
