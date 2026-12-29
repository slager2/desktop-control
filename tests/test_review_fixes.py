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
