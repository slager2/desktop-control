"""Server fixes from the Linux reliability spec (stages 1-4): no false success, explicit errors.
Fake backend only, no display."""
from __future__ import annotations

from test_server_fake import calls, text_of  # noqa: F401

import desktop_control.server as server

# ---------- 1.1 ui_set_text(enter=True) presses Return only into a confirmed focus ----------


def test_ui_set_text_enter_needs_confirmed_element_focus(fake):
    fake.focus_ok = False
    server.ui_find(role="entry")
    out = server.ui_set_text(1, "запрос", enter=True)
    assert calls(fake, "a11y_set_text") and calls(fake, "a11y_focus")
    assert not calls(fake, "keys")
    assert "Enter НЕ нажат" in out and "+ Enter" not in out


def test_ui_set_text_enter_focus_unsupported_skips_return(fake, monkeypatch):
    def unsupported(w, it):
        raise server.BackendError("fake: фокус элемента не поддерживается")

    monkeypatch.setattr(fake, "a11y_focus", unsupported)
    server.ui_find(role="entry")
    out = server.ui_set_text(1, "запрос", enter=True)
    assert not calls(fake, "keys") and "Enter НЕ нажат" in out


def test_ui_set_text_enter_after_confirmed_focus(fake):
    server.ui_find(role="entry")
    out = server.ui_set_text(1, "запрос", enter=True)
    names = [c[0] for c in fake.calls]
    assert names.index("a11y_set_text") < names.index("a11y_focus") < names.index("keys")
    assert calls(fake, "keys")[-1] == ("keys", ["Return"]) and "+ Enter" in out
