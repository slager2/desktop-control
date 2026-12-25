"""dotool as the mouse on Wayland (KDE first). Everything is mocked: no process really starts."""
from __future__ import annotations

import io
import subprocess

import pytest
from test_wayland import make, no_real_processes  # noqa: F401  (autouse fixture)

from desktop_control.backends import wayland as wl
from desktop_control.backends.base import BackendError

ROOT = [{"left": 0, "top": 0, "width": 1920, "height": 1080}] * 2


def kde(monkeypatch, tools=("dotool",)):
    b = make(monkeypatch, "kde")
    b._mon_cache = (float("inf"), ROOT)
    monkeypatch.setattr(b, "_has", lambda tool: tool in tools)
    monkeypatch.setattr(wl.time, "sleep", lambda s: None)
    return b


def record(monkeypatch, b):
    sent: list[str] = []
    monkeypatch.setattr(b, "_dotool", lambda *lines: sent.extend(lines))
    return sent


# ---------------- coordinates ----------------

def test_mouseto_fractions_of_the_virtual_desktop():
    assert wl.dotool_mouseto(829, 180, ROOT[0]) == "mouseto 0.431771 0.166667"
    assert wl.dotool_mouseto(0, 0, ROOT[0]) == "mouseto 0.000000 0.000000"
    # a layout whose origin is left of / above 0,0
    root = {"left": -1920, "top": -200, "width": 3840, "height": 1280}
    assert wl.dotool_mouseto(0, 0, root) == "mouseto 0.500000 0.156250"


def test_mouseto_clamps_itself_since_dotool_clamps_y_to_zero():
    # dotool 1.6 sets y = min(0, ...) when any value is outside 0..1: never send one
    assert wl.dotool_mouseto(5000, -50, ROOT[0]) == "mouseto 1.000000 0.000000"
    assert wl.dotool_mouseto(-1, 2000, ROOT[0]) == "mouseto 0.000000 1.000000"


# ---------------- move ----------------

def test_kde_move_uses_dotool_mouseto(monkeypatch):
    b = kde(monkeypatch)
    sent = record(monkeypatch, b)
    monkeypatch.setattr(b, "_ydo_checked", lambda *a: pytest.fail("ydotool used on KDE"))
    b.move(829, 180)
    assert sent == ["mouseto 0.431771 0.166667"]
    assert b.cursor() == (829, 180)


def test_kde_without_dotool_refuses_instead_of_ydotool_absolute(monkeypatch):
    b = kde(monkeypatch, tools=("ydotool",))
    monkeypatch.setattr(b, "_ydo_checked", lambda *a: pytest.fail("ydotool --absolute lands at 0,0 on KDE"))
    with pytest.raises(BackendError, match="dotool") as e:
        b.move(10, 10)
    assert "input" in str(e.value) and "uinput" in str(e.value)
    with pytest.raises(BackendError, match="dotool"):
        b.click(10, 10)


def test_gnome_uses_dotool_when_present(monkeypatch):
    b = make(monkeypatch, "gnome")
    b._mon_cache = (float("inf"), ROOT)
    monkeypatch.setattr(b, "_has", lambda tool: tool == "dotool")
    sent = record(monkeypatch, b)
    b.move(960, 540)
    assert sent == ["mouseto 0.500000 0.500000"]


def test_gnome_without_dotool_keeps_ydotool(monkeypatch):
    b = make(monkeypatch, "gnome")
    calls = []
    monkeypatch.setattr(b, "_has", lambda tool: tool == "ydotool")
    monkeypatch.setattr(b, "_ydo_is_legacy", lambda: False)
    monkeypatch.setattr(b, "_ydo_checked", lambda *a: calls.append(a))
    b.move(5, 6)
    assert calls == [("mousemove", "--absolute", "-x", "5", "-y", "6")]


# ---------------- transport ----------------

class FakeProc:
    def __init__(self, err=b""):
        self.stdin = io.BytesIO()
        self.stdin.close = lambda: None
        self.stderr = io.BytesIO(err)
        self.rc = None

    def poll(self):
        return self.rc


def test_transport_prefers_dotoolc_when_the_pipe_exists(monkeypatch):
    b = kde(monkeypatch, tools=("dotool", "dotoolc"))
    monkeypatch.setattr(b, "_dotoold_pipe", lambda: "/tmp/dotool-pipe")
    runs = []
    monkeypatch.setattr(b, "_run", lambda *cmd, **k: runs.append((cmd, k.get("stdin"))) or b"")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("own dotool started"))
    b._dotool("mouseto 0.5 0.5", "click left")
    assert runs == [(("dotoolc",), b"mouseto 0.5 0.5\nclick left\n")]


def test_transport_own_long_lived_dotool_with_initial_delay(monkeypatch):
    b = kde(monkeypatch)
    monkeypatch.setattr(b, "_dotoold_pipe", lambda: None)
    procs, sleeps = [], []
    monkeypatch.setattr(wl.time, "sleep", lambda s: sleeps.append(s))

    def popen(cmd, **k):
        assert cmd == ["dotool"] and k["stdin"] == subprocess.PIPE and "shell" not in k
        procs.append(FakeProc())
        return procs[-1]
    monkeypatch.setattr(subprocess, "Popen", popen)
    b._dotool("buttondown left")
    b._dotool("buttonup left")  # same process: a held button survives between calls (drag)
    assert len(procs) == 1
    assert procs[0].stdin.getvalue() == b"buttondown left\nbuttonup left\n"
    assert sleeps and sleeps[0] >= 0.2  # device registration delay, once


def test_transport_restarts_a_dead_dotool_and_reports_startup_failure(monkeypatch):
    b = kde(monkeypatch)
    monkeypatch.setattr(b, "_dotoold_pipe", lambda: None)
    dead = FakeProc(err=b"dotool: open /dev/uinput: permission denied\n")
    dead.rc = 1
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: dead)
    with pytest.raises(BackendError, match="uinput"):
        b._dotool("click left")


def test_transport_rejects_newlines_inside_a_command(monkeypatch):
    b = kde(monkeypatch)
    with pytest.raises(BackendError):
        b._dotool("click left\nkey ctrl+w")
