"""Project proven wording into descriptions without changing their source verdict or boundaries."""
import json
from pathlib import Path

from plc_trace.analysis.atomic_boundaries import stable_id
from plc_trace.source.hmi_index import BINDINGS


def records(run):
    path = Path(run) / BINDINGS
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding='utf-8'))['records']


def attach_context(run, branches):
    for key, item in records(run).items():
        info = branches.get(key)
        if info is None:
            continue
        info['hmi'] = item
        # Keep the original source anchor for a verified HMI replacement.
        if item.get('annotation_conflict') or item.get('outlet_display'):
            info.pop('named_wording', None)
        if packet := info.get('description_context'):
            packet['hmi_terms'] = {'wording':item['text'], 'symbols':sorted({p['symbol'] for p in item['evidence']})}
            packet['basis'] = stable_id('TB4', [packet['basis'], item])
            info['basis'] = packet['basis']


def describe(base, note):
    if not base or not note:
        return base
    if note.get('annotation_conflict'):
        return note['text']
    outlet = note.get('outlet_display')
    if outlet and outlet['source'] in base:
        return base.replace(outlet['source'], outlet['text'], 1)
    if base.strip('。 ') in {'赋值','写入'} and note['text'].startswith('将'):
        return note['text']
    return base.rstrip('。') + '。' + note['text']


def evidence_text(note):
    head = f"HMI 命名对应 PLC {note['scope']} L{note['source_line']}。完整索引见 evidence/hmi_bindings.json"
    lines = [head]
    if issue := note.get('annotation_conflict'):
        lines.append(f"状态措辞待核。PLC 原注“{issue['annotation']}”，本出口要求 {issue['symbol']}={issue['value']}（{issue['screen']}）。")
    for item in note['evidence']:
        state = item.get('state', {})
        label = state.get('text', '').replace('\n','')
        detail = (f"状态 {state.get('value','')} “{label}” @{state['offset']}" if state else
                  f"数值控件，PLC 声明 L{item.get('declaration_line')} “{item.get('parameter_label','')}”")
        line = (f"设备 {item['device']} · {item['tag']} · 窗口 {item['window']} {item['title']} · "
                f"控件 {item['control']} @{item['offset']} · {detail}")
        if 'write_line' in item:
            line += f" · PLC 写入 L{item['write_line']}"
        lines.append(line)
    return '\n'.join(dict.fromkeys(lines))
