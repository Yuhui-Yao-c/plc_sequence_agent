"""Versioned call-site contracts. A matching ABI does not certify a hidden implementation."""
from collections import defaultdict
import json
import re

from plc_trace.paths import RESOURCE_ROOT


def registry():
    data = json.loads((RESOURCE_ROOT / 'device_contracts.json').read_text(encoding='utf-8'))
    if data['schema'] != 'plc-device-interfaces/v1':
        raise ValueError('Unsupported device contract schema')
    return data['contracts']


class LibraryContracts:
    def __init__(self):
        self.by_type = defaultdict(list)
        self.libraries = defaultdict(list)
        self.audit = []

    def load(self, root, types):
        for spec in registry():
            kind = spec['type'].casefold()
            if kind not in types.block_types:  # local implementations always take precedence
                self.by_type[kind].append(spec)
                qualified = spec['namespace'].casefold() + '.' + kind
                if qualified not in types.block_types:
                    self.by_type[qualified].append(spec)
        for node in root.findall('.//{*}Libraries/{*}Library'):
            identity = node.get('PlaceHolderRediretion') or node.get('Name', '')
            match = re.fullmatch(r'\s*([^,]+),\s*(\d+(?:\.\d+)*)\s*\(([^()]+)\)\s*', identity)
            # Keep unresolved/duplicate namespace registrations as blockers.
            key = node.get('Namespace', '').casefold()
            signature = tuple(s.strip().casefold() for s in match.groups()) if match else ()
            self.libraries[key].append((signature, node.sourceline))

    def match(self, kind, instance, scope, line, args, directions, declared):
        """Fail closed even when the family-name compatibility adapter could guess a match."""
        profiles = self.by_type[kind.casefold()]
        observed = dict(instance=instance, type=kind, scope=scope, call_line=line,
                        ports=dict(sorted(directions.items())))
        self.audit.append(observed)
        matches = []
        for spec in profiles:
            identity = tuple(spec[k].casefold() for k in ('library','version','vendor'))
            libraries = self.libraries.get(spec['namespace'].casefold(), ())
            if len(libraries) == 1 and libraries[0][0] == identity:
                matches.append((spec, libraries[0][1]))
        if not declared or len(matches) != 1:
            observed['status'] = 'unresolved_library_identity'
            return None
        spec, source = matches[0]
        observed.update(contract=spec['id'], library_line=source, basis=spec['basis'])
        signature = {p.casefold(): mode for group,mode in (('inputs',':='),('outputs','=>'))
                     for p in spec[group]}
        src, dst = (spec[k].casefold() for k in ('command_port','status_port'))
        members = [c['member'].casefold() for c in spec['commands']]
        if (not members or len(set(members)) != len(members) or any(not n.isidentifier() for n in members)
                or any(c['feedback'] and not c['feedback'].isidentifier() for c in spec['commands'])
                or len(signature) != len(spec['inputs'])+len(spec['outputs']) or signature != directions
                or signature.get(src) != ':=' or signature.get(dst) != '=>'):
            observed['status'] = 'library_signature_mismatch'
            return None
        for port, allowed in spec.get('requires', {}).items():
            value = args.get(port.casefold(), '').strip()
            observed.setdefault('required_inputs', {})[port] = value
            if not value or value.casefold() not in {v.casefold() for v in allowed}:
                observed['status'] = 'library_mode_unverified'
                return None
        observed['status'] = 'matched_interface_only'
        observed['commands'] = spec['commands']
        return spec, src, dst, dict(method='versioned_interface', contract=spec['id'],
                                    source_lines=[source, line], implementation_visible=False)
