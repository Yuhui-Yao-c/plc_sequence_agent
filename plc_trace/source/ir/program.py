"""Program facts with declaration identity, call scope and physical I/O provenance."""
from collections import defaultdict
from dataclasses import asdict, dataclass

from plc_trace.capture.plcopen_tasks import is_task_declaration, task_declaration


@dataclass(frozen=True)
class CallSite:
    instance: str
    kind: str
    program: str
    scope: str
    line: int
    enable: str
    indices: tuple = ()


def first_line(node):
    # libxml2 can report the end of a multiline text node past line 65535.
    # Do not move before the parent element when the start line is available.
    line = node.sourceline or 0
    parent = node.getparent()
    if line > 65535 and parent is not None:
        start = line - (node.text or '').count('\n')
        if start >= (parent.sourceline or 0):
            return start
    return line


class Program:
    def __init__(self):
        self.tasks = defaultdict(list)
        self.mappings = defaultdict(list)
        self.issues = set()
        self.calls = set()
        self.definitions = {}

    def load(self, root):
        for number, task in enumerate(root.iter('{*}task')):
            if not is_task_declaration(task):
                continue
            record = task_declaration(task)
            for order, unit in enumerate(record['pou_instances']):
                program = (unit['type_name'] or unit['name']).strip().casefold()
                if not program:
                    continue
                self.tasks[program].append(dict(task=record['name'], task_id=number, scope=record['scope'],
                    period_ms=record['period_ms'],
                    priority=record['priority'], order=order, source_line=task.sourceline))
        for mapping in root.iter('{*}Mapping'):
            parent = mapping.getparent()
            attributes = parent.find('{*}Attributes')
            direction = attributes.get('channel', '').casefold() if attributes is not None else ''
            if direction not in ('input','output'):
                continue
            for item in mapping.findall('{*}Element'):
                name = (item.text or '').strip()
                if not name:
                    continue
                key = name.casefold()
                self.mappings[key].append((direction, item.sourceline))
                if '.' in key:
                    self.mappings[key.partition('.')[2]].append((direction, item.sourceline))

    def schedule(self, program):
        return self.tasks.get(program.rpartition('::')[2].casefold(), [])

    def order_between(self, first, second):
        """Earliest visibility of a new value, assuming both sites execute.

        A cyclic task supplies order between its root calls. A period or a
        priority alone says nothing about the relative phase of two tasks.
        Only operations lowered in one ST fragment supply sub-call order.
        """
        left, right = (self.schedule(s.get('program') or '') for s in (first, second))
        relation, boundaries = 'unregistered', None
        if len(left) > 1 or len(right) > 1:
            relation = 'ambiguous_schedule'
        elif left and right:
            a, b = left[0], right[0]
            if a['task_id'] != b['task_id']:
                relation = 'independent_tasks'
            elif a['period_ms'] is None:
                relation = 'non_cyclic_or_unknown'
            elif a['order'] != b['order']:
                boundaries = int(a['order'] > b['order'])
                relation = 'task_order'
            elif (first.get('fragment') is not None and first['fragment'] == second.get('fragment')
                  and 'ordinal' in first and 'ordinal' in second and first['ordinal'] != second['ordinal']):
                relation = 'st_order'
                if first['ordinal'] < second['ordinal']:
                    boundaries = 0
                elif first['scope'] == first['program']:
                    # A callable action may run more than once per task.
                    boundaries = 1
            else:
                relation = 'intra_program_unknown'
        return dict(relation=relation, min_task_boundaries=boundaries,
                    producer=left, consumer=right)

    def physical_pair(self, output, feedback):
        lines = []
        for path, direction in ((output, 'output'), (feedback, 'input')):
            evidence = self.mappings.get(path.casefold(), ())
            if len(evidence) != 1 or evidence[0][0] != direction:
                return ()
            lines.append(evidence[0][1])
        return tuple(lines)

    def issue(self, scope, line, reason):
        self.issues.add((scope, line, reason))

    def diagnostic(self):
        sites = sorted(self.calls, key=lambda c: (c.program, c.scope, c.line, c.instance, c.kind, c.enable, c.indices))
        return dict(definitions=self.definitions, calls=len(sites), call_sites=[asdict(c) for c in sites],
                    issues=[dict(scope=s, line=n, reason=r) for s,n,r in sorted(self.issues)])
