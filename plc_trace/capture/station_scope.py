"""Exact declaration, instance and control evidence for station-level capture review."""
import re

from plc_trace.analysis.boundary_logic import symbol
from plc_trace.source.variable_terms import declaration


def family(name):
    """Reading groups only. Group membership never selects another address."""
    return re.sub(r'\d+', '#', name.casefold())


def at_path(definition, parts, index):
    if definition is None:
        return []
    site, elements = definition
    prefix = '.'.join(parts[:index+1])
    field = parts[index].split('[', 1)[0]
    suffix = '.'.join(parts[index:])[len(field):].casefold()
    result = [{**site, 'kind': 'declaration', 'path': prefix}]
    if suffix:
        # Sysmac writes a member of a scalar instance as "Field[i]", and an
        # array instance as "[j].Field[i]". Preserve the addressed element.
        result.extend({**item, 'kind': 'element', 'path': '.'.join(parts)}
                      for key in dict.fromkeys((suffix, suffix.removeprefix('.'))) for item in elements.get(key, ()))
    return result


def required_cursors(expr):
    """Exact positive integer comparisons required on every executable arm."""
    if expr.kind == 'eq':
        return {expr.args[0].casefold()}
    if expr.kind in {'and', 'or'}:
        arms = [required_cursors(item) for item in expr.args]
        return set.union(*arms) if expr.kind == 'and' else set.intersection(*arms)
    return set()


def writer_context(site):
    calls = tuple((c['scope'], c['instance'], c['source_line'], c.get('node'), c.get('offset'))
                  for c in site.get('binding', ()))
    return site['scope'], calls


def same_station_array(row, decision, peer, reference):
    # A fixed slot of the same declared station array, within the same real host
    # program. A similar member of another instance or array cannot attest it.
    def storage(candidate):
        m = re.fullmatch(r'(.+\[)(-?\d+(?:,-?\d+)*)\]', candidate['identity'])
        if not m:
            return None
        # For a multidimensional array the preceding coordinates identify the unit.
        return m[1], tuple(m[2].split(',')[:-1])

    def source(candidate, choice):
        scope = choice['owner_scope']
        declarations = tuple(d['line'] for d in candidate['declarations'] if d['kind'] == 'declaration')
        programs = {t.get('program') for t in candidate['transitions']
                    if t['scope'] == scope and t['id'] in choice['basis']}
        return declarations, programs

    if not peer or storage(row) is None or storage(row) != storage(peer):
        return False
    decl, programs = source(row, decision)
    other, hosts = source(peer, reference)
    return bool(decl and all(decl) and decl == other and len(programs) == 1 and all(programs) and programs == hosts)


def dependent_writes(selected):
    """Identify parents with independent writes in the same concrete writer context."""
    independent = set()
    for key, row in selected.items():
        for site in row['transitions']:
            if selected.keys().isdisjoint(site.get('co_cursors', ())):
                independent.add((key, writer_context(site)))
    parents = {}
    for key, row in selected.items():
        peers = set()
        for site in row['transitions']:
            gates = {p for p in site.get('co_cursors', ()) if (p, writer_context(site)) in independent}
            if not gates:
                break
            peers.update(gates)
        else:
            parents[key] = sorted(peers)
    return parents
