"""Meta-test: every REQ in docs/requirements.md must list a coverage
reference (REQ coverage enforcement — do not disable)."""

import re
from pathlib import Path

REQS = Path(__file__).resolve().parent.parent / 'docs' / 'requirements.md'


def test_every_req_has_coverage():
    text = REQS.read_text(encoding='utf-8')
    rows = re.findall(r'^\| (REQ-\d+) \|', text, re.MULTILINE)
    assert rows, 'no REQ entries found in docs/requirements.md'
    covered = {}
    section = None
    for line in text.splitlines():
        if line.startswith('## '):
            section = line
        m = re.match(r'^\| (REQ-\d+) \|[^|]+\|[^|]+\|([^|]*)\|([^|]*)\|', line)
        if not m:
            continue
        req, status, cov = m.group(1), m.group(2).strip(), m.group(3).strip()
        if section and 'Format' in section:
            continue  # example row in the format block
        covered[req] = (status, cov)
    for req, (status, cov) in covered.items():
        assert status, f'{req}: status empty'
        assert cov, f'{req}: "Abgedeckt durch" empty — add TEST-### or VERIF-*'
