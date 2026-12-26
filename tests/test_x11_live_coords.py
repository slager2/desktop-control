"""Live X11 check of element coordinates on our own GTK 3 / GTK 4 windows, with server-side and
client-side decorations (DESKTOP_LIVE=1; AT-SPI reads only, no input). The first widget of the
test window ("Вставить", full width) must start exactly at the window content origin computed
from xwininfo minus _GTK_FRAME_EXTENTS, plus the header bar height with CSD."""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SYS_PY = os.environ.get("DESKTOP_SYSTEM_PYTHON", "/usr/bin/python3")
pytestmark = [pytest.mark.live,
              pytest.mark.skipif(not os.environ.get("DISPLAY") or not shutil.which("xwininfo"), reason="X11 only")]


def _gtk_ok(ver: str) -> bool:
    code = f"import gi; gi.require_version('Gtk', '{ver}.0'); from gi.repository import Gtk"
    return subprocess.run([SYS_PY, "-c", code], capture_output=True, timeout=20).returncode == 0


@pytest.mark.parametrize("csd", [False, True])
@pytest.mark.parametrize("gtk", ["3", "4"])
def test_first_widget_at_content_origin(gtk, csd):
    from desktop_control.backends.x11 import X11Backend
    if not _gtk_ok(gtk):
        pytest.skip(f"no GTK {gtk}")
    title = f"dc-coords-{gtk}-{int(csd)}"
    env = {**os.environ, "DC_CSD": "1" if csd else "0"}
    p = subprocess.Popen([SYS_PY, str(ROOT / "tests" / "gtk_testwin.py"), gtk, "rows", title],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env)
    try:
        assert p.stdout.readline().strip() == "ready"
        time.sleep(0.5)
        b = X11Backend()
        win = next(w for w in b.windows() if w["title"] == title)
        left, right, top, bottom = b._frame_extents(win["id"])
        if csd and not any((left, right, top, bottom)):
            pytest.skip("no _GTK_FRAME_EXTENTS: GTK draws the CSD shadow only with a compositor and a window "
                        "manager that supports the property (metacity does, openbox does not)")
        cx, cy, cw = win["x"] + left, win["y"] + top, win["w"] - left - right
        ins = b.a11y_tree(win, "Вставить", "push button")["items"][0]
        assert ins["x"] == cx and ins["w"] == cw
        if csd:
            assert 25 <= ins["y"] - cy <= 70  # below the header bar
        else:
            assert ins["y"] == cy
        dels = b.a11y_tree(win, "Удалить", "push button")["items"]
        assert len(dels) == 3 and all(cx <= d["x"] and d["x"] + d["w"] <= cx + cw for d in dels)
        assert dels[0]["y"] < dels[1]["y"] < dels[2]["y"]
    finally:
        p.kill()
        p.wait()
