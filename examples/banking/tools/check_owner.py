#!/usr/bin/env python3
"""An external CI tool plugged in as a gate. It could be written in anything.

Protocol: the product directory as an argument; exit 0 to pass, or print the problem and exit 1.
"""

import sys
from pathlib import Path

ALLOWED_DOMAIN = "@examplebank.test"

product_file = Path(sys.argv[1]) / "product.yaml"
owner_lines = [
    line.split(":", 1)[1].strip()
    for line in product_file.read_text().splitlines()
    if line.startswith("owner:")
]
if not owner_lines or not owner_lines[0].endswith(ALLOWED_DOMAIN):
    print(f"{product_file}: the owner must be a {ALLOWED_DOMAIN} team address")
    sys.exit(1)
