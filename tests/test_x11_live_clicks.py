"""Live X11 check: repeated clicks at one point (DESKTOP_LIVE=1, an X display nobody is using).

`xdotool mousemove --sync` waits for the pointer to move; when it is already there it hangs for
~15 s. Three clicks in a row at the same point must each finish fast and give three presses.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time

import pytest

pytestmark = [pytest.mark.live,
              pytest.mark.skipif(not sys.platform.startswith("linux") or not shutil.which("xdotool"),
                                 reason="X11 with xdotool only")]

COUNTER = r'''
import json, sys, tkinter as tk
root = tk.Tk()
root.title("dc-click-counter")
root.geometry("300x200+150+150")
c = tk.Frame(root, width=300, height=200, bg="white")
c.pack(fill="both", expand=True)
def press(e):
    print("PRESS", flush=True)
c.bind("<ButtonPress-1>", press)
def report():
    root.update_idletasks()
    print(json.dumps({"x": c.winfo_rootx(), "y": c.winfo_rooty(), "w": c.winfo_width(), "h": c.winfo_height()}), flush=True)
root.after(400, report)
root.after(30000, root.destroy)
root.attributes("-topmost", True)
root.mainloop()
'''


def _tk_python() -> str | None:
    for py in (sys.executable, "/usr/bin/python3"):
        if subprocess.run([py, "-c", "import tkinter"], capture_output=True, timeout=20).returncode == 0:
            return py
    return None


def test_three_clicks_at_one_point_are_fast_and_all_arrive(tmp_path):
    from desktop_control.backends.x11 import X11Backend

    py = _tk_python()
    if py is None:
        pytest.skip("no tkinter")
    script = tmp_path / "counter.py"
    script.write_text(COUNTER)
    p = subprocess.Popen([py, str(script)], stdout=subprocess.PIPE, text=True)
    try:
        geo = json.loads(p.stdout.readline())
        time.sleep(0.5)
        b = X11Backend()
        x, y = geo["x"] + geo["w"] // 2, geo["y"] + geo["h"] // 2
        b.move(x, y)  # the pointer is already at the click point for every click below
        for _ in range(3):
            t0 = time.monotonic()
            b.click(x, y)
            assert time.monotonic() - t0 < 2.0
            time.sleep(0.4)  # not a double click
        time.sleep(0.5)
    finally:
        p.terminate()
    out, _ = p.communicate(timeout=5)
    assert out.count("PRESS") == 3
