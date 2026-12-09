"""Translate established source facts into a reading for one exit or one observation."""
import re
from decimal import Decimal

from plc_trace.analysis.boundary_logic import integer
from plc_trace.analysis.branch_semantics import symbol_reading
from plc_trace.description.dispatch_annotations import DECISION
from plc_trace.description.trace_description_report import action_text
from plc_trace.trace.trace_call_evidence import named_arguments


def structural_wording(index, edge, note, fact):
    """Attach business names after the executable duty and its evidence are fixed."""
    if not fact or fact['rule'] not in ('stable_feedback', 'peer_change', 'signal_handoff', 'publish_permission', 'timed_field_release'):
        return None
    wording = []
    def label(signal):
        item = symbol_reading(index, signal, edge.site)
        if item.get('declaration_line'):
            wording.append(dict(text=item['text'], signal=signal, line=item['declaration_line']))
        return item['text']
    title = action_text(note, f'step={edge.start}').strip()
    heading = len(title.splitlines()) == 1 and len(title) <= 65
    if fact['rule'] == 'timed_field_release':
        paths = fact['timed_inputs']
        use_note = heading and title.startswith('等待') and len(title) > 2
        subject = title if use_note else '等待' + '、'.join(label(p['signal']) for p in paths)
        times = sorted({p['preset_ms'] for p in paths})
        preset = f'，预置 {times[0]:g} ms' if len(times) == 1 else ''
        count = f'{len(paths)} 路' if len(paths) > 1 else ''
        text = f'{subject}（{count}输入稳定确认{preset}）'
    elif fact['rule'] == 'stable_feedback':
        blocks = fact['blocks']
        use_note = heading and re.search(r'核对|检查|判断|校验|确认|verify|check', title, re.I)
        subject = title if use_note else '核对输入反馈'
        times = set()
        for item in blocks:
            scale = item['timing'].get('scale_ns')
            if scale:
                ms = Decimal(integer(item['preset']) * scale) / 1_000_000
                times.add(f'{ms:f} ms')
            else:
                times.add(item['preset'])
        period = '，稳定时间 ' + next(iter(times)) if len(times) == 1 else ''
        text = f'{subject}（{len(blocks)} 路稳定确认{period}）'
    elif fact['rule'] == 'peer_change':
        changes = fact['changes']
        low = all(not c['level'] for c in changes)
        high = all(c['level'] for c in changes)
        use_note = heading and ((low and re.search(r'复位|清零|撤销|reset|clear', title, re.I))
                                or (high and re.search(r'置位|set', title, re.I)))
        text = title if use_note else '等待'+'、'.join(label(c['signal'])+('置位' if c['level'] else '复位') for c in changes)
    else:
        use_note = False
        ops = []
        for level, verb in ((True, '置位'), (False, '复位')):
            writes = [w for w in fact['writes'] if w['level'] == level]
            if writes:
                conditional = any(not (w['enabled_on_exit'] and w['precedes']) for w in writes)
                names = [label(w['signal']) for w in writes]
                names = [n if names.count(n) == 1 else w['signal'] for n,w in zip(names,writes)]
                ops.append(('按支路条件' if conditional else '')+verb+'、'.join(names))
        text = '，'.join(ops)
    if use_note:
        wording.append(dict(text=title, line=edge.site['source_line'], source='本写点网段'))
    return dict(fact, text=text, wording_refs=wording)


def _call_name(call):
    args = named_arguments(call['target'])
    devices = list(dict.fromkeys(v for k, v in args.items() if re.fullmatch(r'_?axis|cy(?:_\d+)?', k)))
    if call.get('instance') and call['instance'] not in devices:
        devices.append(call['instance'])
    position = call.get('position') or args.get('_position') or args.get('position')
    detail = '、'.join(devices)
    if position:
        detail += ('，' if detail else '') + '目标 ' + position
    return call['instruction'] + ('（' + detail + '）' if detail else '')


def _subject(heading):
    return re.sub(r'^(?:等待|等候|wait(?:ing)?\s+(?:for\s+)?)', '', heading, flags=re.I).strip()


def _condition_clause(profile):
    return profile['display'] if profile['guard_differs'] else ''


def branch_reading(profile, base, prior=None, *, inferred=False, repeated_note=False):
    """A selection named by the programmer takes precedence over a generic qualifier."""
    if not profile or not base:
        return None
    heading = action_text(base, '=' + str(profile['step'])).strip()
    if '\n' in heading:
        title = heading.splitlines()[0].strip()
        if not DECISION.search(title) and _subject(title) == title:
            return None
        heading = title
    if not heading or len(heading) > 85:
        return None
    condition = _condition_clause(profile)
    partial = profile.get('partial_display')
    qualifier = ('必要条件含' if partial else '附加放行条件为') + condition
    if prior and prior['mode'] == 'exit':
        if repeated_note and condition:
            label = prior['options'][0]['label']
            return {**prior, 'mode':'branch', 'kind':'guard', 'source_mode':'exit',
                    'text':f'选择“{label}”分支（{qualifier}）'}
        return None
    commands = profile['commands']
    proof_kind = ''
    topic = _subject(heading)
    if topic != heading and topic.endswith('完成') and len(topic) > 2:
        topic = topic[:-2]
    if profile['command_differs'] and commands and all(c['relation'] != 'unknown' for c in commands):
        retained = [c for c in commands if c['relation'] == 'enabled']
        bypassed = [c for c in commands if c['relation'] == 'bypassed']
        conditional = [c for c in commands if c['relation'] == 'conditional']
        def label(c):
            return heading if not inferred and profile['single_call'] and topic == heading and not DECISION.search(heading) else _call_name(c)
        phrases = []
        if retained:
            phrases.append('、'.join(dict.fromkeys(label(c) for c in retained)))
        if bypassed:
            phrases.append('旁路' + '、'.join(dict.fromkeys(label(c) for c in bypassed)))
        if conditional:
            phrases.append('按使能条件执行' + '、'.join(dict.fromkeys(label(c) for c in conditional)))
        text = '，'.join(phrases)
        if profile['completion'] and retained:
            text += '，' + profile['completion'] + ' 成立后放行'
        elif condition:
            text = text + '（' + qualifier + '）' if partial else condition + '时，' + text
        proof_kind = 'command'
    elif any(c['relation'] == 'unknown' for c in commands):
        if not condition:
            return None
        text = heading + '步骤按出口条件放行（' + qualifier + '）'
        proof_kind = 'guard'
    elif profile['timer_differs'] or profile.get('timer_qualifier'):
        text = topic + '通过定时分支放行'
        presets = list(dict.fromkeys(t['preset'] for t in profile['timers']))
        if 0 < len(presets) <= 3 and all(re.fullmatch(r'(?:TIME|T)#[0-9a-z_.]+', v, flags=re.I) for v in presets):
            text += '（预置 ' + '、'.join(presets) + '）'
        if trigger := profile.get('timer_qualifier'):
            text += '，定时条件含 ' + trigger
        proof_kind = 'timer'
    elif condition and profile.get('has_timer_alternative'):
        text = topic + '按放行条件判断（' + (qualifier if partial else condition) + '）'
        proof_kind = 'release'
    elif condition and (not prior or repeated_note) and (profile.get('shared_title') or repeated_note or inferred):
        if condition in heading:
            return None
        text = heading + '（' + qualifier + '）'
        proof_kind = 'guard'
    if proof_kind:
        if inferred and proof_kind == 'command' and heading not in text and not bypassed:
            text = heading + '，' + text
        return dict(mode='branch', kind=proof_kind, text=text)


def common_reading(facts, base, start):
    """Read only a meaning shared by the possible first writes, or name their choice."""
    if not facts or not base:
        return None
    notes = [f.get('dispatch_annotation', {}) for f in facts]
    named = [n for n in notes if n.get('source_mode', n.get('mode')) == 'exit']
    labels = {n['options'][0]['label'] for n in named}
    if len(labels) == 1 and len(named) == len(notes):
        return '选择“' + next(iter(labels)) + '”分支'
    if len(named) == len(notes):
        return action_text(base, start).splitlines()[0] + '（' + '、'.join(dict.fromkeys(n['options'][0]['label'] for n in notes)) + '）'
    profiles = [f.get('branch_semantic') for f in facts]
    if not all(profiles):
        return None
    heading = action_text(base, start).splitlines()[0]
    relations = {tuple((c['instruction'], c['target'], c['relation']) for c in p['commands']) for p in profiles}
    if len(relations) > 1 and any(p['command_differs'] for p in profiles):
        return heading + '按条件执行或旁路' if any(c['relation'] == 'bypassed' for p in profiles for c in p['commands']) else heading + '按工况分流'
    if any(p['timer_differs'] for p in profiles) and any(not p['timers'] for p in profiles):
        return heading + '（含定时放行分支）'
    if all(n.get('mode') == 'branch' for n in notes) and len({n['text'] for n in notes}) == 1 and len(relations) == 1:
        if len({(p['guard'], p['completion']) for p in profiles}) == 1:
            return notes[0]['text']
    return None
