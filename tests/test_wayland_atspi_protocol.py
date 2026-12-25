"""Wayland must call atspi.py with the final helper protocol: the text for `set` goes on stdin
(never argv, where `ps` shows it) and stdin is always provided (the helper may read it)."""
import json
import subprocess

from desktop_control.backends import wayland


def _backend(monkeypatch):
    b = wayland.WaylandBackend.__new__(wayland.WaylandBackend)
    b.compositor = "kde"
    return b


def test_set_text_goes_on_stdin_not_argv(monkeypatch):
    calls = []

    def fake_run(argv, **kw):
        calls.append((argv, kw.get("input")))
        return subprocess.CompletedProcess(argv, 0, b'{"ok": true, "value": "secret plan", "match": true}', b"")

    monkeypatch.setattr(wayland.subprocess, "run", fake_run)
    b = _backend(monkeypatch)
    w = {"x": 0, "y": 0, "w": 100, "h": 100, "pid": 1, "title": "t"}
    item = {"path": "0.1", "role": "entry", "name": "Город", "ref": "/org/a11y/atspi/accessible/7"}
    r = b.a11y_set_text(w, item, "secret plan")
    assert r["match"] is True
    argv, stdin = calls[0]
    assert "secret plan" not in " ".join(argv)
    assert argv[argv.index("set") + 3:] == ["0.1", "entry", "Город", "/org/a11y/atspi/accessible/7"]
    assert json.loads(stdin) == {"text": "secret plan"}


def test_every_helper_call_provides_stdin(monkeypatch):
    seen = []

    def fake_run(argv, **kw):
        seen.append(kw.get("input"))
        return subprocess.CompletedProcess(argv, 0, b'{"ok": true, "window": "t", "items": [], "total": 0}', b"")

    monkeypatch.setattr(wayland.subprocess, "run", fake_run)
    b = _backend(monkeypatch)
    w = {"x": 0, "y": 0, "w": 100, "h": 100, "pid": 1, "title": "t"}
    item = {"path": "0.1", "role": "push button", "name": "OK", "ref": "/r"}
    b.a11y_tree(w)
    b.a11y_act(w, item)
    b.a11y_focus(w, item)
    b.a11y_text(w)
    assert all(s is not None for s in seen) and len(seen) == 4
