"""Live X11 check (DESKTOP_LIVE=1, a display nobody is using): windows() read through Xlib gives
exactly the rows the wmctrl/xprop/xwininfo path gives, for plain and client-side-decorated windows."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = [pytest.mark.live,
              pytest.mark.skipif(not sys.platform.startswith("linux") or not shutil.which("wmctrl"),
                                 reason="X11 with wmctrl only")]
ROOT = Path(__file__).resolve().parents[1]


def test_xlib_windows_match_subprocess_windows():
    from desktop_control.backends.x11 import X11Backend
    b = X11Backend()
    if b._x() is None:
        pytest.skip("Xlib not available")
    if subprocess.run(["/usr/bin/python3", "-c", "import gi; gi.require_version('Gtk', '3.0')"],
                      capture_output=True, timeout=20).returncode:
        pytest.skip("no GTK 3")
    procs = []
    try:
        for csd, title in (("0", "dc-win-plain \u2028 «ё»"), ("1", "dc-win-csd")):
            p = subprocess.Popen(["/usr/bin/python3", str(ROOT / "tests" / "gtk_testwin.py"), "3", "focus", title],
                                 stdout=subprocess.PIPE, text=True, env={**os.environ, "DC_CSD": csd})
            procs.append(p)
            assert p.stdout.readline().strip() == "ready"
        time.sleep(0.8)
        fast, slow = b._windows_xlib(b._x()), b._windows_subprocess()
        assert sum(w["title"].startswith("dc-win") for w in fast) == 2
        assert fast == slow
    finally:
        for p in procs:
            p.terminate()
