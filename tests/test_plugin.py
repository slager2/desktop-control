"""The Claude Code plugin: its manifests point at files that exist, and a server that is not set up says so at once."""
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = json.loads((ROOT / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))


def test_manifests_agree_and_name_real_files():
    entry, = json.loads((ROOT / ".claude-plugin/marketplace.json").read_text(encoding="utf-8"))["plugins"]
    assert entry["name"] == PLUGIN["name"] and entry["source"] == "./"
    assert PLUGIN["version"]  # users get an update with a release, not with every commit; test_release.py compares it
    assert all((ROOT / d / "SKILL.md").is_file() for d in PLUGIN["skills"])
    server = PLUGIN["mcpServers"]["desktop"]
    assert (ROOT / server["args"][0].removeprefix("${CLAUDE_PLUGIN_ROOT}/")).is_file()


def test_setup_skill_calls_the_script_and_is_only_for_the_human():
    text = (ROOT / "skills/setup/SKILL.md").read_text(encoding="utf-8")
    assert "disable-model-invocation: true" in text
    script, mode = re.search(r'\$\{CLAUDE_PLUGIN_ROOT\}/(\S+)" (\w+) "\$\{CLAUDE_PLUGIN_DATA\}"', text).groups()
    assert (ROOT / script).is_file() and mode == "setup"


@pytest.mark.skipif(os.name == "nt", reason="bash")
def test_server_without_setup_fails_at_once_and_says_what_to_do(tmp_path):
    p = subprocess.run(["bash", str(ROOT / "scripts/plugin.sh"), "serve", str(tmp_path / "data")], capture_output=True,
                       text=True, timeout=10, stdin=subprocess.DEVNULL)
    assert p.returncode == 1 and "/desktop-control:setup" in p.stderr and p.stdout == ""
    assert not (tmp_path / "data").exists()
