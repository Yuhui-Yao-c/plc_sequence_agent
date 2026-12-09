"""Lower the supported IEC structured-control subset to ordered, guarded operations.

The same syntax tree is walked symbolically for a block definition and with
bounded induction variables for a concrete caller. No source expression is
executed. Unknown control flow never turns into an unconditional call.
"""
from dataclasses import dataclass
import re

from plc_trace.analysis.boundary_logic import Expr, FALSE, IDENT, TRUE, combine, negate, symbol
from plc_trace.analysis.successor_graph import STParser, WireError
from plc_trace.capture.extract_step_variables import _executable_text
from plc_trace.source.source_expressions import call_arguments, source_condition, state_write_value


@dataclass(frozen=True)
class Operation:
    line: int
    offset: int
    target: str
    value: str
    guard: Expr
    arguments: tuple | None = None
    loops: tuple = ()

    def ports(self):
        """Keep the direction of each explicitly assigned formal."""
        params = {}
        for arg in self.arguments or ():
            if not arg.strip():
                continue
            m = re.fullmatch(r'\s*(\w+)\s*(:=|=>)\s*(.*?)\s*', arg, re.S)
            if not m or m[1].casefold() in params:
                return None
            params[m[1].casefold()] = (m[2], m[3])
        return params


@dataclass(frozen=True)
class Block:
    kind: str
    offset: int
    header: str
    body: tuple = ()


class Structured(STParser):
    """Reuse the project's comment masking, token spans and numeric CASE labels."""
    def __init__(self, code):
        clean = ''.join(_executable_text(code, keep_positions=True))
        super().__init__(clean, strict=False, retain_source=True)

    def raw_until(self, end):
        start = self.i
        self.until(end)
        return self.source[self.spans[start][0]:self.spans[self.i-1][0]].strip()

    def tree(self, stop=(), cases=False, depth=0):
        if depth > 64:
            raise WireError('control_depth')
        items = []
        while self.i < len(self.ts) and not self.is_(*stop):
            if cases and self.case_label():
                break
            offset = self.spans[self.i][0]
            op = self.ts[self.i].upper()
            if op == ';':
                self.pop()
                continue
            if op in ('IF', 'CASE'):
                self.pop()
                arms = []
                selector = self.raw_until('OF') if op == 'CASE' else ''
                end = 'END_' + op
                while not self.is_(end, 'ELSE'):
                    if selector:
                        label = self.case_label()
                        if not label:
                            raise WireError('unknown_case_label')
                        self.i, values = label
                        test = ' OR '.join(f'{selector}={n}' for n in values)
                    else:
                        if arms:
                            self.pop('ELSIF')
                        test = self.raw_until('THEN')
                    arm = self.tree(('ELSE', 'ELSIF', end), bool(selector), depth+1)
                    arms.append((test, arm))
                if self.is_('ELSE'):
                    self.pop()
                    arms.append(('', self.tree((end,), depth=depth+1)))
                self.pop(end)
                items.append(Block('branch', offset, selector, tuple(arms)))
            elif op == 'FOR':
                self.pop()
                header = self.raw_until('DO')
                inner = self.tree(('END_FOR',), depth=depth+1)
                self.pop('END_FOR')
                items.append(Block('loop', offset, header, inner))
            elif op in ('EXIT', 'CONTINUE', 'RETURN'):
                self.pop()
                items.append(Block(op, offset, ''))
            elif op in ('WHILE','REPEAT','GOTO','JMP','ELSE','ELSIF','END_IF','END_CASE','END_FOR'):
                raise WireError('unsupported_control_' + op)
            else:
                statement = self.raw_until(';')
                if re.search(r'\b(?:IF|ELSE|THEN|END_IF|CASE|END_CASE|FOR|END_FOR|EXIT|RETURN|CONTINUE)\b',
                             statement, re.I):
                    raise WireError('missing_statement_boundary')
                items.append(Block('statement', offset, statement))
        return tuple(items)


_LOOP = re.compile(r'(.+?)\s*:=\s*(.*?)\s+TO\s+(.*?)(?:\s+BY\s+(.+))?', re.I | re.S)
_INDEX = re.compile(r'\[([^\[\]]+)\]')
_WORD = re.compile(r'(?<![\w.])([^\W\d]\w*)\b')
_INT = (-2**31, 2**31-1)


def _specialize(raw, env):
    if not env:
        return raw
    def resolve(match):
        value = env.get(match[1].casefold())
        if value is None or raw[:match.start()].rstrip().endswith('.'):
            return match[0]
        # Formals have their own namespace, even when named like an induction variable.
        if raw[match.end():].lstrip().startswith((':=', '=>')):
            return match[0]
        return str(value)
    raw = _WORD.sub(resolve, raw)
    def fold(match):
        value = state_write_value(match[1], '', 0, _INT)
        return '[' + str(value) + ']' if value is not None else match[0]
    return _INDEX.sub(fold, raw)


def _condition(raw, env):
    value = _specialize(raw, env).strip()
    compare = re.fullmatch(r'\(?\s*([+-]?\d+)\s*(<>|<=|>=|=|<|>)\s*([+-]?\d+)\s*\)?', value)
    if compare:
        a, b = int(compare[1]), int(compare[3])
        result = {'=':a==b, '<>':a!=b, '<':a<b, '<=':a<=b, '>':a>b, '>=':a>=b}
        return TRUE if result[compare[2]] else FALSE
    return source_condition(value)


class Lowering:
    def __init__(self, *, symbolic=False, budget=8192):
        self.symbolic = symbolic
        self.budget = budget
        self.issues = []
        self.operations = []

    def read(self, code, first_line, outer=TRUE):
        try:
            parser = Structured(code)
            self.source, self.line = parser.source, first_line
            tree = parser.tree()
            self._walk(tree, outer, {}, ())
        except (WireError, ValueError, RecursionError, IndexError) as error:
            self.issues.append((first_line, str(error) or 'invalid_structure'))
            self.operations.clear()
        return self.operations

    def _walk(self, tree, guard, env, loops):
        for item in tree:
            self.budget -= 1
            if self.budget < 0:
                raise WireError('operation_budget')
            if guard == FALSE:
                return
            pos = item.offset
            line = self.line + self.source.count('\n', 0, pos)
            if item.kind == 'branch':
                remaining = TRUE
                for test, arm in item.body:
                    cond = _condition(test, env) if test else TRUE
                    active = combine('and', guard, remaining, cond)
                    remaining = combine('and', remaining, negate(cond))
                    if active == FALSE:
                        continue
                    jump = self._walk(arm, active, env, loops)
                    if jump:
                        if active != guard:
                            self.issues.append((line, 'conditional_' + jump.lower()))
                            return 'RETURN' if jump == 'RETURN' else 'EXIT'
                        return jump
            elif item.kind == 'loop':
                match = _LOOP.fullmatch(item.header)
                if not match:
                    raise WireError('invalid_loop')
                counter = symbol(match[1]).casefold()
                limits = tuple(state_write_value(_specialize(v or '1', env), '', 0, _INT)
                               for v in match.groups()[1:])
                lo, hi, stride = limits
                if stride == 0 or counter in env:
                    raise WireError('invalid_induction')
                if None not in limits and (hi-lo)*stride < 0:
                    continue
                if self.symbolic:
                    jump = self._walk(item.body, guard, env, (*loops,(counter,lo,hi,stride)))
                    if jump == 'RETURN':
                        return jump
                    continue
                if None in limits or not counter.isidentifier():
                    self.issues.append((line, 'unknown_loop_range'))
                    # A skipped loop may contain RETURN or mutate the actuals.
                    return 'RETURN'
                iterations = range(lo, hi+(1 if stride>0 else -1), stride)
                if len(iterations) > min(1024, self.budget):
                    raise WireError('loop_budget')
                for value in iterations:
                    jump = self._walk(item.body, guard, {**env, counter:value},
                                      (*loops,(counter, value)))
                    if jump == 'EXIT':
                        break
                    if jump == 'RETURN':
                        return jump
            elif item.kind != 'statement':
                return item.kind
            else:
                raw = _specialize(item.header, env)
                call = re.match(rf'({IDENT})\s*\(', raw)
                if call and raw.endswith(')'):
                    args = tuple(call_arguments(raw, call.end()))
                    op = Operation(line, pos, symbol(call[1]), '', guard, args, loops)
                else:
                    target, sep, value = raw.partition(':=')
                    if not sep or not re.fullmatch(IDENT, target.strip()):
                        self.issues.append((line, 'unsupported_statement'))
                        continue
                    if any(symbol(target).casefold() == loop[0] for loop in loops):
                        raise WireError('induction_modified')
                    op = Operation(line, pos, symbol(target), value.strip(), guard, None, loops)
                self.operations.append(op)
