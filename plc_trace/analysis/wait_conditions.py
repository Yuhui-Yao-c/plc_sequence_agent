"""Boolean structure shared by source analysis and synchronous Trace replay."""
from decimal import Decimal
import re
from operator import eq, ne, gt, lt, ge, le

from plc_trace.analysis.boundary_logic import Expr, TRUE, FALSE, combine, negate
from plc_trace.source.source_expressions import DECIMAL, combine_wiring, required_atoms

COMPARE = {'eq': eq, 'ne': ne, 'veq': eq, 'vne': ne, 'gt': gt, 'lt': lt, 'ge': ge, 'le': le}
COMPOSITE = {'and', 'or', 'xor', 'not'}


def bool_test(atom):
    if atom.kind == 'signal':
        return atom.args[0], True
    if atom.kind == 'not' and atom.args[0].kind == 'signal':
        return atom.args[0].args[0], False
    return None


def asserted(site):
    """A source write that assigns a definite Boolean level when its guard holds."""
    kind = site['kind'].casefold()
    if kind in ('coil_set', 'coil_reset'):
        return kind == 'coil_set'
    value = str(site.get('value', '')).strip().upper()
    if value in ('TRUE', 'FALSE', 'BOOL#TRUE', 'BOOL#FALSE'):
        return value.endswith('TRUE')
    return None


def variable_rhs(expr):
    return expr.kind in ('veq', 'vne') and not re.fullmatch(DECIMAL, str(expr.args[1]))


def operands(expr):
    """Enumerate actual variables only. An opaque control output is not a PLC tag."""
    if expr.kind in COMPOSITE:
        for child in expr.args:
            yield from operands(child)
    elif expr.kind == 'signal':
        if not expr.args[0].startswith('__source_predicate_'):
            yield expr.args[0]
    elif expr.kind in COMPARE:
        yield expr.args[0]
        if variable_rhs(expr):
            yield expr.args[1]


def bind(expr, resolve):
    if expr.kind in COMPOSITE:
        return Expr(expr.kind, tuple(bind(child, resolve) for child in expr.args))
    if expr.kind == 'signal':
        if not list(operands(expr)):
            return Expr('opaque_cmp', expr.args)
        return Expr('signal', (resolve(expr.args[0]),))
    if expr.kind in COMPARE:
        left, right = expr.args
        return Expr(expr.kind, (resolve(left), resolve(right) if variable_rhs(expr) else right))
    return expr


def factor(expr):
    """Factor common AND terms out of parallel power paths, with no DNF expansion."""
    if expr.kind not in ('and', 'or'):
        return expr
    return combine_wiring(expr.kind, *(factor(x) for x in expr.args))


def without(expr, keys):
    """Remove only proven conjuncts, retaining alternative paths intact."""
    if expr.key() in keys:
        return TRUE
    if expr.kind == 'and':
        return combine('and', *(without(term, keys) for term in expr.args))
    return expr


def required(expr):
    return required_atoms(expr, {'signal', 'not', *COMPARE})


def leaves(expr):
    if expr.kind in ('and', 'or', 'xor'):
        for child in expr.args:
            yield from leaves(child)
    elif expr not in (TRUE, FALSE):
        yield expr


def replace_atoms(expr, values):
    if expr.key() in values:
        return TRUE if values[expr.key()] else FALSE
    if expr.kind in ('and', 'or'):
        return combine(expr.kind, *(replace_atoms(a, values) for a in expr.args))
    if expr.kind == 'not':
        return negate(replace_atoms(expr.args[0], values))
    return expr


def wire_tree(expr):
    if expr.kind in COMPOSITE:
        return {'op': expr.kind, 'inputs': [wire_tree(x) for x in expr.args]}
    return {'op': expr.kind, 'args': list(expr.args)}


def truth(expr, samples):
    """IEC Boolean / integer predicates evaluated with unknown propagation."""
    kind, args = expr.kind, expr.args
    if kind == 'const':
        return args[0]
    if kind == 'signal':
        raw = samples.get(args[0])
        return bool(raw) if raw in (0, 1) else None
    if kind in COMPARE:
        left = samples.get(args[0])
        right = samples.get(args[1]) if variable_rhs(expr) else args[1]
        if left is None or right is None:
            return None
        if isinstance(right, str):
            return COMPARE[kind](Decimal(str(left)) if not isinstance(left, bool) else int(left), Decimal(right))
        return COMPARE[kind](left, right)
    if kind not in COMPOSITE:
        return None
    values = [truth(child, samples) for child in args]
    if kind == 'and' and False in values:
        return False
    if kind == 'or' and True in values:
        return True
    if None in values:
        return None
    if kind == 'not':
        return not values[0]
    if kind == 'xor':
        return bool(sum(values) % 2)
    return kind == 'and'
