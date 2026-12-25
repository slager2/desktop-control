"""sway fixes from the headless-sway review (wtype 0.4). All mocked."""
from __future__ import annotations

import pytest
from test_wayland import make, no_real_processes  # noqa: F401  (autouse fixture)

from desktop_control.backends import wayland as wl
from desktop_control.backends.base import BackendError


def sway(monkeypatch, tools=("wtype",)):
    b = make(monkeypatch, "sway")
    b._mon_cache = (float("inf"), [{"left": 0, "top": 0, "width": 1920, "height": 1080}] * 2)
    monkeypatch.setattr(b, "_has", lambda tool: tool in tools)
    monkeypatch.setattr(wl.time, "sleep", lambda s: None)
    runs = []
    monkeypatch.setattr(b, "_run", lambda *cmd, **k: runs.append(cmd) or b"")
    return b, runs


# ---------------- GTK3 drops a lone wtype key: end with VoidSymbol ----------------

@pytest.mark.parametrize("combo", ["Return", "BackSpace", "ctrl+a"])
def test_wtype_keys_end_with_voidsymbol(monkeypatch, combo):
    b, runs = sway(monkeypatch)
    b.keys([combo])
    assert runs == [("wtype", *wl.wtype_args(combo), "-k", "VoidSymbol")]


def test_wtype_text_call_ending_in_a_key_gets_voidsymbol(monkeypatch):
    b, runs = sway(monkeypatch)
    monkeypatch.setattr(b, "terminal_paste_combo", lambda: None)
    b.type_text("ab\n")
    assert runs == [("wtype", "--", "ab"), ("wtype", "-M", "shift", "-k", "Return", "-m", "shift", "-k", "VoidSymbol")]


# ---------------- terminals: no Shift+Enter, one trailing newline = Return ----------------

def test_wtype_in_terminal_sends_line_then_return(monkeypatch):
    b, runs = sway(monkeypatch)
    monkeypatch.setattr(b, "terminal_paste_combo", lambda: "ctrl+shift+v")  # foot is focused
    b.type_text("echo ONE\n")
    assert runs == [("wtype", "--", "echo ONE"), ("wtype", "-k", "Return", "-k", "VoidSymbol")]


def test_wtype_in_terminal_refuses_multiline_before_typing(monkeypatch):
    b, runs = sway(monkeypatch)
    monkeypatch.setattr(b, "terminal_paste_combo", lambda: "ctrl+shift+v")
    with pytest.raises(BackendError, match="перевод строки"):
        b.type_text("ls\nrm -rf x")
    assert runs == []


# ---------------- non-ASCII: wtype mangles it in Chrome, paste it instead ----------------

def paste_spy(monkeypatch, b):
    pasted = []
    monkeypatch.setattr(b, "_paste_plan", lambda plan, combo: pasted.append((plan, combo)))
    return pasted


def test_non_ascii_text_pasted_through_clipboard(monkeypatch):
    b, runs = sway(monkeypatch, tools=("wtype", "wl-copy", "wl-paste"))
    monkeypatch.setattr(b, "terminal_paste_combo", lambda: None)
    pasted = paste_spy(monkeypatch, b)
    b.type_text("Привет 👋\nмир")
    assert pasted == [([("text", "Привет 👋"), ("newline", ""), ("text", "мир")], "ctrl+v")]
    assert not any(c[0] == "wtype" and "--" in c for c in runs)


def test_non_ascii_in_terminal_pasted_with_terminal_combo(monkeypatch):
    b, runs = sway(monkeypatch, tools=("wtype", "wl-copy", "wl-paste"))
    monkeypatch.setattr(b, "terminal_paste_combo", lambda: "ctrl+shift+v")
    pasted = paste_spy(monkeypatch, b)
    b.type_text("echo привет\n")
    assert pasted == [([("text", "echo привет"), ("return", "")], "ctrl+shift+v")]


def test_ascii_stays_on_wtype(monkeypatch):
    b, runs = sway(monkeypatch, tools=("wtype", "wl-copy", "wl-paste"))
    monkeypatch.setattr(b, "terminal_paste_combo", lambda: None)
    monkeypatch.setattr(b, "_paste_plan", lambda *a: pytest.fail("ASCII pasted"))
    b.type_text("hello")
    assert runs == [("wtype", "--", "hello")]


def test_non_ascii_without_wl_clipboard_falls_back_to_wtype(monkeypatch):
    b, runs = sway(monkeypatch, tools=("wtype",))
    monkeypatch.setattr(b, "terminal_paste_combo", lambda: None)
    b.type_text("ж")
    assert runs == [("wtype", "--", "ж")]


# ---------------- monitors left of / above 0,0 ----------------

def test_sway_cursor_set_is_relative_to_the_layout_origin(monkeypatch):
    b, runs = sway(monkeypatch)
    b._mon_cache = (float("inf"), wl.bbox([{"left": -1920, "top": -200, "width": 1920, "height": 1080},
                                           {"left": 0, "top": 0, "width": 2560, "height": 1440}]))
    b.move(0, 0)
    b.move(-1900, -150)
    assert runs == [("swaymsg", "seat", "-", "cursor", "set", "1920", "200"),
                    ("swaymsg", "seat", "-", "cursor", "set", "20", "50")]
    assert not any(a.startswith("-") and a != "-" for c in runs for a in c)  # swaymsg reads "-5" as an option
    assert b.cursor() == (-1900, -150)  # the backend still speaks absolute layout coordinates


# ---------------- ctrl+click without ydotool: hold the modifier with a background wtype ----------------

class Holder:
    def __init__(self, log):
        self.log, self.rc = log, None

    def poll(self):
        return self.rc

    def terminate(self):
        self.log.append("terminate")
        self.rc = -15

    def wait(self, timeout=None):
        self.log.append("wait")
        return self.rc

    def kill(self):
        self.log.append("kill")


def test_sway_ctrl_click_holds_modifier_with_background_wtype(monkeypatch):
    b, runs = sway(monkeypatch)
    log = []

    def popen(cmd, **k):
        log.append(tuple(cmd))
        assert "shell" not in k
        return Holder(log)
    monkeypatch.setattr(wl.subprocess, "Popen", popen)
    monkeypatch.setattr(b, "_ydo_checked", lambda *a: pytest.fail("ydotool required for ctrl+click"))
    monkeypatch.setattr(b, "_run", lambda *cmd, **k: (runs.append(cmd), log.append(cmd[4:6]))[0] and b"")
    b.click(50, 60, modifiers=["ctrl", "shift"])
    hold = next(e for e in log if e[:1] == ("wtype",))
    assert hold[:5] == ("wtype", "-M", "ctrl", "-M", "shift") and "-s" in hold
    assert hold[-4:] == ("-m", "shift", "-m", "ctrl")
    assert ("press", "button1") in log and ("release", "button1") in log
    assert log.index(("release", "button1")) < log.index("terminate")  # released only after the click


def test_sway_wtype_holder_released_even_when_click_fails(monkeypatch):
    b, runs = sway(monkeypatch)
    log = []
    monkeypatch.setattr(wl.subprocess, "Popen", lambda cmd, **k: Holder(log))

    def run(*cmd, **k):
        if "press" in cmd:
            raise BackendError("swaymsg died")
        return b""
    monkeypatch.setattr(b, "_run", run)
    with pytest.raises(BackendError):
        b.click(5, 5, modifiers=["ctrl"])
    assert "terminate" in log


def test_sway_wtype_holder_that_dies_at_once_is_an_error(monkeypatch):
    b, runs = sway(monkeypatch)
    dead = Holder([])
    dead.rc = 1
    monkeypatch.setattr(wl.subprocess, "Popen", lambda cmd, **k: dead)
    with pytest.raises(BackendError, match="wtype"):
        b.click(5, 5, modifiers=["ctrl"])
    assert not any("press" in c for c in runs)


def test_release_all_stops_a_wtype_holder(monkeypatch):
    b, runs = sway(monkeypatch)
    log = []
    b._wtype_holder = Holder(log)
    b.release_all()
    assert "terminate" in log and b._wtype_holder is None
