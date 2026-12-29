#!/usr/bin/env python3
"""Print the CHANGELOG.md section for a tag (v0.3.0); an error if the tag is not the version of the code."""
import re
import sys
from pathlib import Path

root = Path(__file__).resolve().parent.parent
version = re.search(r'__version__ = "(.+?)"', (root / "desktop_control/__init__.py").read_text(encoding="utf-8"))[1]
tag = sys.argv[1] if len(sys.argv) == 2 else ""
if tag != f"v{version}":
    sys.exit(f"the tag is {tag!r}, but the code is version {version}")
section = re.search(rf"^## {re.escape(version)}\b.*?\n(.*?)(?=^## |\Z)", (root / "CHANGELOG.md").read_text(encoding="utf-8"), re.M | re.S)
if not section or not section[1].strip():
    sys.exit(f"CHANGELOG.md has nothing about {version}")
sys.stdout.reconfigure(encoding="utf-8")
print(section[1].strip())
