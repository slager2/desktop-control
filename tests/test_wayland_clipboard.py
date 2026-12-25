"""Clipboard save/restore around paste typing. All mocked."""
from __future__ import annotations

import pytest
from test_wayland import _paste_backend, make, no_real_processes  # noqa: F401  (autouse fixture)

from desktop_control.backends.base import BackendError


def test_clipboard_restored_even_when_paste_fails(monkeypatch):
    b, log, clip = _paste_backend(monkeypatch, None)
    n = {"keys": 0}

    def keys(combos):
        n["keys"] += 1
        log.append(("keys", *combos))
        if n["keys"] == 2:
            raise BackendError("ydotool: ydotoold died")
    monkeypatch.setattr(b, "keys", keys)
    with pytest.raises(BackendError, match="ydotoold"):
        b.type_text("secret\nmore")
    assert clip["data"] == b"old"  # the agent's text never stays in the clipboard


def test_clipboard_cleared_when_nothing_was_saved_and_paste_fails(monkeypatch):
    b, log, clip = _paste_backend(monkeypatch, None)
    monkeypatch.setattr(b, "_clip_get", lambda sel: None)
    cleared = []
    real_run = b._run
    monkeypatch.setattr(b, "_run", lambda *cmd, **k: cleared.append(cmd) or real_run(*cmd, **k))
    monkeypatch.setattr(b, "keys", lambda combos: (_ for _ in ()).throw(BackendError("boom")))
    with pytest.raises(BackendError):
        b.type_text("token")
    assert ("wl-copy", "--clear") in cleared


@pytest.mark.parametrize("types,want", [
    ("text/html\ntext/plain;charset=utf-8\ntext/plain\n", "text/plain;charset=utf-8"),
    ("text/html\nTEXT\ntext/plain\n", "text/plain"),
    ("image/png\ntext/html\n", "image/png"),
    ("text/html\n", "text/html"),
])
def test_clip_get_prefers_text_over_html(monkeypatch, types, want):
    b = make(monkeypatch, "kde")
    asked = []

    def run(*cmd, **k):
        if "--list-types" in cmd:
            return types.encode()
        asked.append(cmd[cmd.index("--type") + 1])
        return b"data"
    monkeypatch.setattr(b, "_run", run)
    assert b._clip_get([]) == (want, b"data")
    assert asked == [want]
