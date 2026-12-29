"""Defects found by an outside review of 0.3.0, one test or more for each."""
import asyncio
import signal
import threading
import time

import pytest

from desktop_control import atspi, server
from desktop_control import settle as S
from desktop_control.backends import windows as win
from desktop_control.backends import x11
from desktop_control.backends.base import Backend, BackendError
from desktop_control.backends.wayland import WaylandBackend
from desktop_control.backends.x11 import X11Backend

# ---------------- the screen answers late ----------------

@pytest.mark.parametrize("kind", ["key", "drag"])
def test_a_file_manager_gets_time_to_answer(kind):
    """Nemo shows a new folder 210-236 ms after ctrl+shift+n on an idle machine."""
    p = S.PROFILES[kind]
    assert p.first_ms >= 400 and p.max_ms > p.first_ms
    assert S.in_batch(p, kind).max_ms == S.BATCH_MAX_MS


def test_no_change_is_said_without_a_verdict(fake):
    out = server.key("ctrl+shift+n")
    assert "no visible change within" in out and "may still be working" in out and "before repeating" in out


# ---------------- screenshot: the cheap comparison first ----------------

def test_the_same_screen_is_not_read_again_for_marks(fake, monkeypatch):
    server.screenshot(marks=True)
    monkeypatch.setattr(server, "load_marks", lambda *a, **k: pytest.fail("nothing changed: no tree, no OCR"))
    assert "numbers are still valid" in server.screenshot(marks=True, skip_if_unchanged=True)


def test_marks_are_read_again_after_an_action_or_a_window_switch(fake):
    server.screenshot(marks=True)
    server._state["tree"] = None
    assert "numbers" in server.screenshot(marks=True, skip_if_unchanged=True) and server._state["tree"]
    for w in fake.wins:
        w["active"] = not w["active"]
    fake.calls.clear()
    server.screenshot(marks=True, skip_if_unchanged=True)
    assert any(c[0] == "a11y_tree" for c in fake.calls)
