"""Wayland doctor: tri-state rows, no unprobed mouse tick, separate dotool/dotoold/kdotool/uinput
rows, optional live probe. All mocked."""
from __future__ import annotations

import pytest
from test_wayland import _fail_run, _stub_doctor_env, make, no_real_processes  # noqa: F401

from desktop_control.backends import wayland as wl
from desktop_control.backends.base import BackendError

KSCREEN = (b'{"outputs":[{"enabled":true,"connected":true,"currentModeId":"1","pos":{"x":0,"y":0},"scale":1,'
           b'"rotation":1,"modes":[{"id":"1","size":{"width":1920,"height":1080}}]}]}')


def kde_doctor(monkeypatch, tools, pointer="X=500\nY=400\n", uinput=True, pipe=None):
    b = make(monkeypatch, "kde")

    def run(*cmd, **k):
        if cmd[0] == "kscreen-doctor":
            return KSCREEN
        if cmd[:2] == ("kdotool", "getmouselocation"):
            if pointer is None:
                raise BackendError("kdotool: KWin script failed")
            return pointer.encode()
        raise BackendError(f"{cmd[0]}: missing")
    _stub_doctor_env(monkeypatch, b, set(tools), run)
    monkeypatch.setattr(wl.os, "access", lambda path, mode: uinput if path == "/dev/uinput" else True)
    monkeypatch.setattr(b, "_dotoold_pipe", lambda: pipe)
    return b


def rows_of(b):
    rows = b.doctor()
    assert all(ok in (True, False, None) for _, ok, _ in rows)
    return {name: (ok, note) for name, ok, note in rows}


def test_kde_full_setup_mouse_not_ticked_without_probe(monkeypatch):
    monkeypatch.delenv("DESKTOP_DOCTOR_PROBE", raising=False)
    b = kde_doctor(monkeypatch, {"kscreen-doctor", "spectacle", "dotool", "dotoolc", "kdotool"}, pipe="/tmp/dotool-pipe")
    r = rows_of(b)
    assert r["mouse"][0] is None and "DESKTOP_DOCTOR_PROBE=1" in r["mouse"][1]
    assert r["dotool"][0] is True
    assert r["dotoold"][0] is True and "/tmp/dotool-pipe" in r["dotoold"][1]
    assert r["kdotool"][0] is True
    assert r["/dev/uinput"][0] is True
    assert r["cursor position"][0] is True and "kdotool" in r["cursor position"][1]
    ok, note = r["human detector"]
    assert ok is True and "keyboard" in note and "not noticed" in note
    assert "mouse probe" not in r


def test_kde_without_dotool_is_a_red_mouse_with_install_steps(monkeypatch):
    b = kde_doctor(monkeypatch, {"kscreen-doctor", "spectacle", "ydotool", "kdotool"}, uinput=False)
    r = rows_of(b)
    assert r["mouse"][0] is False and "dotool" in r["mouse"][1]
    assert r["dotool"][0] is False and "input" in r["dotool"][1]
    assert r["/dev/uinput"][0] is False
    assert r["dotoold"][0] is None  # nothing to say without dotool


def test_kde_dotoold_not_running_is_fine_but_said(monkeypatch):
    b = kde_doctor(monkeypatch, {"dotool", "kdotool"})
    ok, note = rows_of(b)["dotoold"]
    assert ok is None and "0.5" in note


def test_kde_kdotool_broken_means_no_real_cursor(monkeypatch):
    b = kde_doctor(monkeypatch, {"dotool", "kdotool"}, pointer=None)
    r = rows_of(b)
    assert r["kdotool"][0] is False
    assert r["cursor position"][0] is False
    assert r["human detector"][0] is False


def test_probe_moves_10px_and_back_and_reads_it(monkeypatch):
    monkeypatch.setenv("DESKTOP_DOCTOR_PROBE", "1")
    b = kde_doctor(monkeypatch, {"kscreen-doctor", "dotool", "kdotool"})
    pos = {"p": (500, 400)}
    sent = []

    def send(*lines):
        sent.extend(lines)
        fx, fy = (float(v) for v in lines[0].split()[1:])
        pos["p"] = (round(fx * 1920), round(fy * 1080))
    monkeypatch.setattr(b, "_dotool", send)
    monkeypatch.setattr(b, "_real_cursor", lambda: pos["p"])
    monkeypatch.setattr(wl.time, "sleep", lambda s: None)
    r = rows_of(b)
    assert r["mouse probe"][0] is True
    assert r["mouse"][0] is True  # probed: now a tick is honest
    assert len(sent) == 2 and pos["p"] == (500, 400)


def test_probe_reports_a_miss(monkeypatch):
    monkeypatch.setenv("DESKTOP_DOCTOR_PROBE", "1")
    b = kde_doctor(monkeypatch, {"kscreen-doctor", "dotool", "kdotool"})
    monkeypatch.setattr(b, "_dotool", lambda *lines: None)
    monkeypatch.setattr(b, "_real_cursor", lambda: (0, 0))  # the ydotool symptom
    monkeypatch.setattr(wl.time, "sleep", lambda s: None)
    r = rows_of(b)
    assert r["mouse probe"][0] is False and "cursor" in r["mouse probe"][1]
    assert r["mouse"][0] is False


@pytest.mark.parametrize("compositor,row", [("sway", "mouse"), ("hyprland", "mouse movement"), ("gnome", "mouse")])
def test_mouse_never_ticked_unprobed_anywhere(monkeypatch, compositor, row):
    monkeypatch.delenv("DESKTOP_DOCTOR_PROBE", raising=False)
    b = make(monkeypatch, compositor)
    _stub_doctor_env(monkeypatch, b, {"dotool", "ydotool", "hyprctl", "swaymsg"}, _fail_run)
    monkeypatch.setattr(b, "_dotoold_pipe", lambda: None)
    assert rows_of(b)[row][0] is not True


def test_doctor_covers_takeover():
    assert wl.WaylandBackend.doctor_covers_takeover is True
