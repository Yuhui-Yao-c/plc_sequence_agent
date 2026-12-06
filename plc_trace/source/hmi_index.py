"""Local HMI project adapters and the portable, read-only terminology index."""
import json
import re
import shutil
import subprocess
from pathlib import Path

from plc_trace.paths import RESOURCE_ROOT
from plc_trace.runtime.workflow import fingerprint

SCHEMA = 'plc.hmi-terms.v1'
INDEX = 'evidence/hmi_index.json'
BINDINGS = 'evidence/hmi_bindings.json'
SHA = re.compile(r'[0-9a-f]{64}')


def selected_input(raw, index):
    if not raw and not index:
        return None
    path = Path(raw or index).resolve(strict=True)
    if index:
        if not path.is_file():
            raise ValueError('HMI 索引须为 JSON 文件')
        return 'index', path
    if path.is_dir():
        candidates = [p for p in (path / 'project', path / 'mt8000/project') if p.is_file()]
        if not candidates:
            candidates = [p for p in path.iterdir() if p.is_file() and p.suffix.lower() == '.exob']
        if len(candidates) != 1:
            raise ValueError('HMI 目录需要唯一的 mt8000/project、project 或 .exob，请指定编译文件')
        path = candidates[0].resolve()
    elif path.suffix.lower() == '.emtp':
        candidates = [p for p in path.parent.iterdir() if p.is_file() and p.name.casefold() == path.with_suffix('.exob').name.casefold()]
        if len(candidates) != 1:
            raise ValueError('EasyBuilder .emtp 需要同名的 .exob 编译文件')
        path = candidates[0].resolve()
    return 'raw', path


def validate_index(index):
    def require(condition, field):
        if not condition:
            raise ValueError('无效 HMI 索引字段 ' + field)

    def number(value):
        return type(value) is int and value >= 0

    require(isinstance(index, dict) and index.get('schema') == SCHEMA, 'schema')
    require(isinstance(index.get('adapter'), str) and index['adapter'].strip(), 'adapter')
    for key in ('project_sha256', 'plc_sha256'):
        if key == 'project_sha256' or key in index:
            require(isinstance(index.get(key), str) and SHA.fullmatch(index[key]), key)
    require(isinstance(index.get('connections'), list), 'connections')
    require(isinstance(index.get('warnings', []), list) and all(isinstance(s, str) for s in index.get('warnings', [])), 'warnings')
    devices = set()
    for connection in index['connections']:
        require(isinstance(connection, dict) and isinstance(connection.get('id'), str) and connection['id'].strip()
                and connection['id'] not in devices and isinstance(connection.get('tags'), list), 'connection')
        devices.add(connection['id'])
        for tag in connection['tags']:
            require(isinstance(tag, dict) and isinstance(tag.get('symbol'), str) and tag['symbol'].strip()
                    and number(tag.get('offset')) and isinstance(tag.get('uses'), list), 'tag')
            for optional in ('plc_symbol', 'plc_type', 'scope'):
                if optional in tag:
                    require(isinstance(tag[optional], str) and tag[optional].strip(), optional)
            for use in tag['uses']:
                require(isinstance(use, dict) and all(number(use.get(k)) for k in ('window', 'control', 'offset'))
                        and isinstance(use.get('title', ''), str) and isinstance(use.get('role'), str)
                        and isinstance(use.get('states'), list), 'control')
                for state in use['states']:
                    require(isinstance(state, dict) and number(state.get('offset')) and isinstance(state.get('text'), str)
                            and ('value' not in state or type(state['value']) is int), 'state')
    return index


def load_project(selection, run):
    kind, path = selection
    target = run / INDEX
    target.parent.mkdir(parents=True, exist_ok=True)
    if kind == 'index':
        data = validate_index(json.loads(path.read_text(encoding='utf-8-sig')))
        shutil.copyfile(path, target)
        return data
    node = shutil.which('node')
    if not node:
        raise ValueError('解析原始 HMI 工程需要 Node.js，也可用 --hmi-index 读取已导出的索引')
    subprocess.run([node, str(RESOURCE_ROOT / 'hmi/export-index.mjs'), str(path), str(target)], check=True)
    data = validate_index(json.loads(target.read_text(encoding='utf-8')))
    if data['project_sha256'] != fingerprint(path):
        raise ValueError('解码期间 HMI 工程已变化')
    return data
