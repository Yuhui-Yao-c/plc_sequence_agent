"""Regression tests for the PLC Trace workflow."""

import json
from pathlib import Path


def reported_workbook(root):
    status = json.loads((root / '过程' / 'workflow_status.json').read_bytes())
    return Path(status['workstation_xlsx']['out'])
