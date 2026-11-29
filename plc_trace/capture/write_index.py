"""A source-only cache. Recording events and delivery decisions are never cached here."""
import hashlib
import json
from pathlib import Path

from plc_trace.analysis.wait_steps import WaitIndex
from plc_trace.capture.step_discovery import discover_source_writes
from plc_trace.runtime.workflow import fingerprint, pipeline_fingerprint
from plc_trace.source.source_format import detect_source_format

INDEX_FILE = 'source_branch_index.json'


def write_index(source, run, reuse=None):
    source = Path(source)
    stamp = {'schema': 5, 'source': fingerprint(source), 'pipeline': pipeline_fingerprint()}
    def digest(records):
        data = json.dumps(records, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        return hashlib.sha256(data.encode('utf-8')).hexdigest()
    if reuse:
        cached = json.loads(Path(reuse).read_text(encoding='utf-8'))
        if cached.get('identity') != stamp or cached.get('sha256') != digest(cached.get('records')):
            raise ValueError('源码写点索引与本次源码、解析程序或内容校验不一致')
    else:
        writes, unknown, entries = [], [], []
        discovery = discover_source_writes(source, detect_source_format(source),
                                           lambda *args: writes.append(args), lambda *args: unknown.append(args),
                                           lambda *args: entries.append(args))
        from plc_trace.trace.trace_to_pairs import REAL_TYPES
        real_steps = []
        for key, candidate in discovery.candidates.items():
            if candidate.declared in REAL_TYPES:
                row = candidate.record()
                if row['eligibility'] == 'scope_required' and row['sequence_witness']:
                    real_steps.append(key)
        channels={row[0].casefold() for row in writes}
        records = {'writes': writes, 'unresolved': unknown, 'real_step_channels': sorted(real_steps),
                   'entries':[row for row in entries if row[0].casefold() in channels]}
        del discovery
        waits = WaitIndex(source)
        records['phase_plans'] = {}
        records['phase_aliases'] = {name: sorted(values) for name, values in waits.trace_aliases().items()}
        records['step_kinds'] = waits.delivery_kinds(records['phase_plans'])
        cached = {'identity': stamp, 'sha256': digest(records), 'records': records}
    target = Path(run) / INDEX_FILE
    temporary = target.with_suffix('.tmp')
    temporary.write_text(json.dumps(cached, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
    temporary.replace(target)
    return cached['records']
