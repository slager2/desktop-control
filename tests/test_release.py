"""One version everywhere, and a changelog entry for it: the release job takes its text from there."""
import json
import re
import subprocess
import sys
from pathlib import Path

from desktop_control import __version__

ROOT = Path(__file__).resolve().parent.parent
NOTES = ROOT / "scripts/release_notes.py"


def notes(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(NOTES), *args], capture_output=True, text=True, encoding="utf-8")


def test_the_package_takes_its_version_from_the_code():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'dynamic = ["version"]' in text and 'path = "desktop_control/__init__.py"' in text
    assert not re.search(r'^version = "', text, re.M)


def test_the_plugin_has_the_same_version():
    assert json.loads((ROOT / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))["version"] == __version__


def test_notes_are_the_section_of_this_version_only():
    p = notes(f"v{__version__}")
    assert p.returncode == 0, p.stderr
    assert p.stdout.strip() and "\n## " not in "\n" + p.stdout


def test_a_tag_of_another_version_is_refused():
    p = notes("v99.0.0")
    assert p.returncode != 0 and __version__ in p.stderr and not p.stdout
