"""sway fixes from the headless-sway review (wtype 0.4). All mocked."""
from __future__ import annotations

import pytest
from test_wayland import make, no_real_processes  # noqa: F401  (autouse fixture)

from desktop_control.backends import wayland as wl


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
