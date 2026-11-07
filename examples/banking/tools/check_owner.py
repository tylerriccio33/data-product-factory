#!/usr/bin/env python3
"""An external CI tool plugged in as a gate. It could be written in anything.

Protocol: receive product JSON on stdin, print {"findings": [...]} on stdout.
"""

import json
import sys
from pathlib import Path

ALLOWED_DOMAIN = "@examplebank.test"

payload = json.load(sys.stdin)
product_file = Path(payload["product_dir"]) / "product.yaml"
owner_lines = [
    line.split(":", 1)[1].strip()
    for line in product_file.read_text().splitlines()
    if line.startswith("owner:")
]
findings = []
if not owner_lines or not owner_lines[0].endswith(ALLOWED_DOMAIN):
    findings.append(
        {
            "rule": "BANK003",
            "message": f"The owner must be a {ALLOWED_DOMAIN} team address",
            "file": str(product_file),
        }
    )
print(json.dumps({"findings": findings}))
