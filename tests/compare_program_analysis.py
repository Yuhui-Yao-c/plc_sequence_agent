"""Compare two program_analysis.json files for the same source write identities.

Without an explicit rename this check requires identical write IDs. When
renames move offsets, only a unique matching source site can pair the writes.
A --rename argument documents a separately verified one-to-one change of
identifier in the second input.
"""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import re

from plc_trace.source.source_expressions import source_condition


def inverse_map(renames):
    inverse = {}
    for item in renames:
        old, _, new = item.casefold().partition('=')
        if (not old.isidentifier() or not new.isidentifier() or new in inverse
                or old in inverse.values() or old in inverse or new in inverse.values()):
            raise ValueError(f'改名须为无冲突的标识符对 {item!r}')
        inverse[new] = old
    return inverse


def signature(row, inverse, *, realign=False):
    def symbol(text):
        return re.sub(r'\b[^\W\d]\w*\b', lambda m: inverse.get(m[0], m[0]), (text or '').casefold())

    def predicate(text):
        raw = symbol(text)
        return source_condition(raw).key() if raw else raw

    def commands():
        for c in row['commands']:
            yield (symbol(c['instance']), symbol(c['target']), symbol(c['feedback']),
                   predicate(c['enable']), c['source_line'], c['required_at_write'], c['when_incomplete'],
                   tuple((p['method'], p.get('contract'), tuple(map(symbol,p.get('terminal_paths',())))) for p in c['proof']),
                   evidence(c.get('dispatch_order', [])))

    def evidence(value):
        # Compare the new paths by their actual endpoints and guards. A declared
        # identifier change can shift the offsets and hashes of the same branch.
        if isinstance(value, list):
            return tuple(evidence(item) for item in value)
        if isinstance(value, dict):
            return tuple((k,tuple(sorted((symbol(name), level) for name, level in v.items()))
                          if k == 'witness' and isinstance(v, dict) else
                          predicate(v) if k in ('guard','remaining','selector') and isinstance(v,str)
                          else evidence(v)) for k,v in sorted(value.items())
                         if not realign or k not in ('offset','wired_exits','exit','observation'))
        if isinstance(value,str):
            if realign and re.fullmatch(r'BR[0-9a-f]+',value):
                return 'branch'
            return symbol(value)
        return value

    def activation(cases):
        if not cases or 'witnesses' not in cases:
            return evidence(cases)
        # A rename can move an input before another in lexical order. Compare
        # actual valuations after normalization, preserving command indices.
        witnesses = [dict(w, values=sorted((symbol(name), value) for name, value in w['values'].items()))
                     for w in cases['witnesses']]
        return evidence(dict(cases, witnesses=witnesses))

    def competition(relation):
        if not relation:
            return None
        # Hashes change when a statement moves. Keep which rival is enabled
        # by linking case references to their actual outlet, not just a count.
        refs = {r['id']:i for i,r in enumerate(relation['rivals'])}
        canonical = dict(relation, inspect=sorted(map(symbol, relation['inspect'])))
        if 'cases' in relation:
            canonical['cases'] = [
                dict(coenabled=[refs[k] for k in case['coenabled']],
                     values=sorted((symbol(name), value) for name,value in case['values'].items()))
                for case in relation['cases']]
        return evidence(canonical)

    return dict(
        schedule=evidence(row.get('tasks', [])),
        timed_inputs=evidence(row.get('timed_inputs', [])),
        retained=evidence(row.get('retained_signals', [])),
        competing=evidence(row.get('competing_stores', [])),
        command_flow=Counter(evidence(f) for f in row.get('command_flow', ())),
        cursor_writes=competition(row.get('write_competition')),
        inferred_members=Counter(evidence(p) for c in row['commands'] for p in c['proof']
                                 if p['method'] == 'inferred_member'),
        checks=evidence(row.get('release_checks', [])),
        outlet=(symbol(row['channel']), row['start'], row['end'], predicate(row['guard']), row['complete']),
        duty=(row['classification'], row['duty']['kind'], row['duty']['level'], row['duty']['flow_default']),
        resolution=(row['duty'].get('state'), tuple(row['duty'].get('candidates', ())),
                    row['duty'].get('rule'), evidence(row.get('duty_evidence'))),
        commands=Counter(commands()),
        completions=Counter((symbol(c['instance']), symbol(c['request']), symbol(c['feedback']), c['method'])
                            for c in row['completion_contracts']),
        candidates=Counter((symbol(c['instance']), symbol(c['request']), symbol(c['possible_reply']))
                           for c in row['port_candidates']),
        phases=[(p['kind'],symbol(p['start']),symbol(p['end'])) for p in row['phases']],
        cases=activation(row['activation_cases']),
    )


def compare(before, after, renames=()):
    supported = {'plc-program-analysis/v1', 'plc-program-analysis/v2'}
    if before['schema'] not in supported or after['schema'] not in supported:
        raise ValueError('程序证据版本不匹配')
    inverse = inverse_map(renames)
    left, right = before['exits'], after['exits']
    changes = {}
    counts = Counter()
    pairs = {key:key for key in left.keys() & right.keys()}
    aligned = {}
    if inverse:
        def at_site(records, unmatched, mapping):
            result = defaultdict(list)
            for key in unmatched:
                row = records[key]
                loc = row['source']
                site = tuple(loc.get(k) for k in ('program','scope','node','network','source_line','st_line'))
                # Rebinding a function block or moving a statement requires review.
                if not loc.get('binding') and loc.get('source_line'):
                    result[site,signature(row, mapping)['outlet']].append(key)
            return result
        old = at_site(left, left.keys()-right.keys(), {})
        new = at_site(right, right.keys()-left.keys(), inverse)
        aligned = {old[k][0]: new[k][0] for k in old.keys() & new.keys() if len(old[k]) == len(new[k]) == 1}
        pairs.update(aligned)
    for key in sorted(pairs):
        a = signature(left[key], {}, realign=bool(inverse))
        b = signature(right[pairs[key]], inverse, realign=bool(inverse))
        changed = [name for name in a if a[name] != b[name]]
        if changed:
            counts.update(changed)
            changes[key] = changed
    added, removed = sorted(right.keys()-set(pairs.values())), sorted(left.keys()-pairs.keys())
    return dict(before=len(left), after=len(right), equivalent=not (added or removed or changes),
                added=added, removed=removed, counts=dict(counts), changed=changes,
                realigned=dict(sorted(aligned.items())))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('before', type=Path)
    parser.add_argument('after', type=Path)
    parser.add_argument('--rename', action='append', default=[], metavar='OLD=NEW')
    args = parser.parse_args()
    report = compare(json.loads(args.before.read_bytes()), json.loads(args.after.read_bytes()), args.rename)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report['equivalent'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
