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


# ---------------- AT-SPI: focus and ref ----------------

WIN = {"id": "1", "title": "Form", "pid": 42, "x": 0, "y": 0, "w": 800, "h": 600}
ITEM = {"path": "0/3/1", "role": "entry", "name": "Поиск", "ref": "/org/a11y/atspi/accessible/77"}


def helper(monkeypatch, b, reply):
    calls = []
    def fake(w, *args, stdin=None):
        calls.append(args + ((("stdin", stdin),) if stdin else ()))
        return dict(reply)
    monkeypatch.setattr(b, "_atspi", fake)
    return calls


def test_a11y_focus_calls_helper_focus_mode_with_ref(monkeypatch):
    b = make(monkeypatch, "kde")
    calls = helper(monkeypatch, b, {"ok": True})
    assert b.a11y_focus(WIN, ITEM) == {"ok": True}
    assert calls == [("focus", "0/3/1", "entry", "Поиск", "/org/a11y/atspi/accessible/77")]


def test_a11y_focus_failure_and_stale(monkeypatch):
    b = make(monkeypatch, "kde")
    helper(monkeypatch, b, {"ok": False})
    r = b.a11y_focus(WIN, ITEM)
    assert r["ok"] is False and r["error"]
    helper(monkeypatch, b, {"error": "stale"})
    assert b.a11y_focus(WIN, ITEM) == {"error": "stale"}


def test_a11y_focus_without_ref_and_never_on_password(monkeypatch):
    b = make(monkeypatch, "kde")
    calls = helper(monkeypatch, b, {"ok": True})
    b.a11y_focus(WIN, {k: v for k, v in ITEM.items() if k != "ref"})
    assert calls == [("focus", "0/3/1", "entry", "Поиск", "")]
    assert b.a11y_focus(WIN, dict(ITEM, role="password text")) == {"error": "password"}


def test_act_and_set_pass_ref_last(monkeypatch):
    b = make(monkeypatch, "kde")
    calls = helper(monkeypatch, b, {"ok": True})
    b.a11y_act(WIN, ITEM)
    b.a11y_set_text(WIN, ITEM, "текст")
    assert calls == [("act", "0/3/1", "entry", "Поиск", "/org/a11y/atspi/accessible/77"),
                     ("set", "0/3/1", "entry", "Поиск", "/org/a11y/atspi/accessible/77",
                      ("stdin", {"text": "текст"}))]  # text on stdin, never argv (spec 4.5)


def test_tree_keeps_ref_from_helper(monkeypatch):
    b = make(monkeypatch, "kde")
    helper(monkeypatch, b, {"window": "Form", "total": 1, "items": [
        {"path": "0/1", "role": "push button", "name": "OK", "states": [], "x": 10, "y": 10, "w": 50, "h": 20,
         "ref": "/org/a11y/atspi/accessible/5"}]})
    assert b.a11y_tree(WIN)["items"][0]["ref"] == "/org/a11y/atspi/accessible/5"
