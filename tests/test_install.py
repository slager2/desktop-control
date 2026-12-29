"""install.sh and plugin.sh with stub commands: which screen gets registered, and what a server without anything is told.
scripts/clean_install.sh runs the real ones in a clean container."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="bash, Linux")
GET = """desktop:
  Scope: User config (available in all your projects)
  Status: ✔ Connected
  Type: stdio
  Command: /x/python
  Args: -m desktop_control.server
  Environment:
    DESKTOP_SCREEN=hidden
    DESKTOP_DENY_APPS=keepassxc,my app

To remove this server, run: claude mcp remove desktop -s user"""


@pytest.fixture
def box(tmp_path):
    """A copy of the scripts and a PATH with stubs only; box.run(script, *args) -> (process, what claude was called with)."""
    repo, bin_ = tmp_path / "repo", tmp_path / "bin"
    for d in ("scripts", "desktop_control", "skill", ".venv/bin"):
        (repo / d).mkdir(parents=True)
    bin_.mkdir()
    for f in ("install.sh", "scripts/venv.sh", "scripts/plugin.sh", "desktop_control/deps.py", "pyproject.toml"):
        shutil.copy(ROOT / f, repo / f)
    for name in ("dirname", "mkdir", "ln", "cat", "rm", "id", "cksum", "uname"):
        os.symlink(shutil.which(name), bin_ / name)

    class Box:
        calls = tmp_path / "claude-calls"
        registered = tmp_path / "registered"

        def stub(self, path, body="exit 0"):
            path = path if isinstance(path, Path) else bin_ / path
            path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
            path.chmod(0o755)

        def run(self, script, *args, **env):
            p = subprocess.run([shutil.which("bash"), str(repo / script), *map(str, args)], capture_output=True, text=True, timeout=30,
                               env={"PATH": str(bin_), "HOME": str(tmp_path), **env})
            calls = self.calls.read_text().splitlines() if self.calls.exists() else []
            return p, [c for c in calls if c.startswith("mcp add")]
    b = Box()
    b.repo, b.tmp = repo, tmp_path
    b.stub("claude", f'[ "$2" != get ] || exec cat {b.registered}\nfor a; do printf "%s " "$a"; done >> {b.calls}; echo >> {b.calls}')
    b.stub("python3")
    b.stub(repo / ".venv/bin/python")
    return b


@pytest.mark.parametrize("args,env", [(["--screen", "hidden"], "-e DESKTOP_SCREEN=hidden "), (["--screen=window"], "-e DESKTOP_SCREEN=window "),
                                      (["--screen", "mine"], ""), ([], "")])
def test_the_chosen_screen_is_registered(box, args, env):
    p, (added,) = box.run("install.sh", *args)
    assert p.returncode == 0, p.stderr
    assert added == f"mcp add desktop -s user {env}-- {box.repo}/.venv/bin/python -m desktop_control.server "


@pytest.mark.parametrize("args", [["--screen"], ["--screen", "hiden"], ["--sreen", "hidden"]])
def test_a_wrong_argument_changes_nothing(box, args):
    p, added = box.run("install.sh", *args)
    assert p.returncode == 2 and "hidden" in p.stderr and not added


@pytest.mark.parametrize("args,screen", [([], "-e DESKTOP_SCREEN=hidden "), (["--screen", "window"], "-e DESKTOP_SCREEN=window "),
                                         (["--screen", "mine"], "")])
def test_an_update_keeps_the_settings_of_before(box, args, screen):
    """It used to register the server anew without them: a hidden screen became the human's, closed apps opened."""
    box.registered.write_text(GET)
    _, (added,) = box.run("install.sh", *args)
    assert f"-s user -e DESKTOP_DENY_APPS=keepassxc,my app {screen}-- " in added


@pytest.mark.parametrize("script,args", [("install.sh", ()), ("scripts/plugin.sh", ("setup", "DATA"))])
def test_without_python_the_command_is_named(box, script, args):
    (box.tmp / "bin/python3").unlink()
    box.stub("apt")
    p, added = box.run(script, *args)
    assert p.returncode == 1 and "apt install -y python3 python3-venv" in p.stderr and not added


def test_a_half_made_venv_is_made_again(box):
    """Debian without python3-venv leaves a venv without pip; the next run used to stop at "No module named pip"."""
    log = box.tmp / "python-calls"
    box.stub("python3", f'echo "$@" >> {log}')
    box.stub(box.repo / ".venv/bin/python", 'case "$*" in "-m pip --version") exit 1;; esac')
    p, _ = box.run("install.sh")
    assert "-m venv --clear --system-site-packages .venv" in log.read_text(), p.stderr
    box.stub("python3", 'case "$*" in *ensurepip*) exit 1;; esac')
    p, _ = box.run("install.sh")
    assert p.returncode == 1 and "then this again" in p.stderr


def test_the_plugin_remembers_the_screen(box):
    data = box.tmp / "data"
    (data / "venv/bin").mkdir(parents=True)
    box.stub(data / "venv/bin/python", 'echo "screen=$DESKTOP_SCREEN"')
    assert "screen=hidden" in box.run("scripts/plugin.sh", "setup", data, "--screen", "hidden")[0].stdout
    assert "screen=hidden" in box.run("scripts/plugin.sh", "serve", data)[0].stdout
    assert "screen=window" in box.run("scripts/plugin.sh", "serve", data, DESKTOP_SCREEN="window")[0].stdout
    assert "screen=hidden" in box.run("scripts/plugin.sh", "setup", data)[0].stdout  # an update asks nothing again
    assert "screen=\n" in box.run("scripts/plugin.sh", "setup", data, "--screen", "mine")[0].stdout
    assert box.run("scripts/plugin.sh", "setup", data, "--screen", "both")[0].returncode == 2
