"""Wayland side of the extended backend contract: release_all, a11y_focus, ref, flags. All mocked."""
from __future__ import annotations

import pytest
from test_wayland import make, no_real_processes  # noqa: F401  (autouse fixture)

from desktop_control.backends.base import BackendError


class Alive:
    def poll(self):
        return None


def test_release_all_through_running_dotool(monkeypatch):
    b = make(monkeypatch, "kde")
    monkeypatch.setattr(b, "_has", lambda tool: tool == "dotool")
    b._dotool_proc = Alive()
    sent = []
    monkeypatch.setattr(b, "_dotool", lambda *lines: sent.extend(lines))
    b.release_all()
    assert sent[:3] == ["buttonup left", "buttonup right", "buttonup middle"]
    assert sent[3] == "keyup k:125 k:56 k:42 k:29"


def test_release_all_never_starts_a_dotool_just_to_release(monkeypatch):
    b = make(monkeypatch, "kde")
    monkeypatch.setattr(b, "_has", lambda tool: tool == "dotool")
    monkeypatch.setattr(b, "_dotoold_pipe", lambda: None)
    monkeypatch.setattr(b, "_dotool", lambda *lines: pytest.fail("would start dotool with a 0.5 s delay"))
    b.release_all()


def test_release_all_via_dotoold(monkeypatch):
    b = make(monkeypatch, "kde")
    monkeypatch.setattr(b, "_has", lambda tool: tool in ("dotool", "dotoolc"))
    monkeypatch.setattr(b, "_dotoold_pipe", lambda: "/tmp/dotool-pipe")
    sent = []
    monkeypatch.setattr(b, "_dotool", lambda *lines: sent.extend(lines))
    b.release_all()
    assert "buttonup left" in sent


def test_release_all_ydotool_and_sway_and_never_raises(monkeypatch):
    b = make(monkeypatch, "sway")
    monkeypatch.setattr(b, "_has", lambda tool: tool == "ydotool")
    monkeypatch.setattr(b, "_ydo_is_legacy", lambda: False)
    ydo, runs = [], []

    def ydo_checked(*a):
        ydo.append(a)
        raise BackendError("ydotoold not running")

    def run(*cmd, **k):
        runs.append(cmd)
        raise BackendError("swaymsg gone")
    monkeypatch.setattr(b, "_ydo_checked", ydo_checked)
    monkeypatch.setattr(b, "_run", run)
    b.release_all()  # every tool fails: still no exception
    assert ("click", "0x80") in ydo and ("key", "125:0", "56:0", "42:0", "29:0") in ydo
    assert ("swaymsg", "seat", "-", "cursor", "release", "button1") in runs


def test_release_all_survives_anything(monkeypatch):
    b = make(monkeypatch, "kde")
    monkeypatch.setattr(b, "_has", lambda tool: (_ for _ in ()).throw(RuntimeError("weird")))
    b.release_all()
