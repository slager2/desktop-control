"""DESKTOP_READ_ONLY=1 / --read-only: only the tools that look. The mode is fixed at import, so every test
that needs it loads a second copy of the server."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import desktop_control.server as server
from desktop_control.backends.base import BackendError
from tests.conftest import FakeBackend

ROOT = Path(__file__).resolve().parent.parent
LOOKING = {"screenshot", "zoom", "find_text", "cursor_position", "list_windows", "ui_find", "read_text", "wait_for", "wait", "doctor"}
SAMPLE = {"x0": 1, "y0": 1, "x1": 50, "y1": 50}
INPUT = {"move", "click", "button", "scroll", "keys", "type_text", "focus", "launch", "a11y_act", "a11y_set_text",
         "a11y_focus", "release_all"}


def load(monkeypatch, env=None, argv=()):
    if env is None:
        monkeypatch.delenv("DESKTOP_READ_ONLY", raising=False)
    else:
        monkeypatch.setenv("DESKTOP_READ_ONLY", env)
    monkeypatch.setattr(sys, "argv", ["desktop-control", *argv])
    spec = importlib.util.spec_from_file_location("desktop_control.server_copy", server.__file__)
    m = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, m)
    spec.loader.exec_module(m)
    return m


def names(m) -> set[str]:
    return {t.name for t in m.mcp._tool_manager.list_tools()}


@pytest.fixture
def ro(monkeypatch):
    m = load(monkeypatch, "1")
    monkeypatch.setattr(time, "sleep", lambda s: None)
    b = FakeBackend()
    m.set_backend(b)
    m.fake = b
    return m


@pytest.mark.parametrize("env, argv", [("1", ()), ("true", ()), (" ON ", ()), (None, ("--read-only",)), ("0", ("--read-only",)),
                                       ("maybe", ())])  # a value nobody knows: the safe side
def test_only_the_looking_tools_exist(monkeypatch, env, argv):
    m = load(monkeypatch, env, argv)
    assert names(m) == LOOKING
    assert all(t.annotations.readOnlyHint for t in m.mcp._tool_manager.list_tools())


@pytest.mark.parametrize("env", [None, "", "0", "false", "no", "off"])
def test_without_the_setting_nothing_changes(monkeypatch, env):
    m = load(monkeypatch, env)
    assert names(m) == names(server) and len(names(m)) == 25
    assert m.mcp.instructions == server.mcp.instructions


def test_the_model_is_told(ro):
    assert "read-only" in ro.mcp.instructions.lower()
    assert "read only" in ro.doctor().lower()


def test_the_human_at_the_mouse_is_no_reason_to_pause(ro):
    ro._state["t_act"] = ro._state["t_call"] = time.monotonic() - 10
    ro._state["last_pos"] = (0, 0)
    ro.fake.idle = 10
    assert ro.wait(1) == "waited 1 s"
    assert ro.wait_for("Сохранить").startswith("found")
    ro.wait_for("Сохранить", timeout=0.5, gone=True)
    ro.fake.idle = None
    assert ro.wait(1) == "waited 1 s"
    assert ro._state["paused"] is False


def test_no_looking_tool_sends_input(ro):
    for name in sorted(LOOKING - {"find_text"}):
        need = {"zoom": SAMPLE, "wait_for": {"role": "push button"}}.get(name, {})
        getattr(ro, name)(**need)
    ro.release_input()  # cancelled requests and the exit do this
    assert not [c for c in ro.fake.calls if c[0] in INPUT]


def test_doctor_does_not_probe_the_mouse(ro, monkeypatch):
    monkeypatch.setenv("DESKTOP_DOCTOR_PROBE", "1")
    seen = []
    monkeypatch.setattr(ro.fake, "doctor", lambda: seen.append(ro.fake.may_probe()) or [])
    ro.doctor()
    assert seen == [False]


def test_the_stop_works_here_too(ro, monkeypatch):
    from desktop_control import stop
    monkeypatch.setattr(stop, "blocked", lambda: stop.MESSAGE)
    with pytest.raises(BackendError, match="Stopped by the human"):
        ro.wait(1)


def test_the_flag_on_the_command_line():
    for module in ("desktop_control.cli", "desktop_control.server"):
        p = subprocess.run([sys.executable, "-m", module, "--read-only"], cwd=ROOT, input="", capture_output=True, text=True,
                           timeout=60, env={**os.environ, "PYTHONPATH": str(ROOT)})
        assert p.returncode == 0, p.stderr  # started, and ended with its input
        p = subprocess.run([sys.executable, "-m", module, "--readonly"], cwd=ROOT, input="", capture_output=True, text=True,
                           timeout=60, env={**os.environ, "PYTHONPATH": str(ROOT)})
        assert p.returncode == 2 and "--readonly" in p.stderr  # a typo must not start a server that can act
