"""Live smoke tests against the real desktop. Run only with DESKTOP_LIVE=1: they move the mouse
and type. Meant for CI runners (Xvfb on Linux, the interactive desktop on Windows) or a machine
nobody is using.

Uses the auto-detected backend: server.set_backend(None) and desktop_control.backends.detect().
"""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from PIL import Image as PILImage

import desktop_control.server as server

pytestmark = pytest.mark.live
HERE = Path(__file__).parent
TEXT = "Привет 123"


@pytest.fixture(autouse=True)
def real_backend():
    server.set_backend(None)
    yield


def _images(result):
    from mcp.server.fastmcp import Image

    parts = result if isinstance(result, (list, tuple)) else [result]
    return [PILImage.open(io.BytesIO(p.data)) for p in parts if isinstance(p, Image)]


def _tk_python() -> str | None:
    for py in (sys.executable, "/usr/bin/python3", shutil.which("python3"), shutil.which("python")):
        if py and subprocess.run([py, "-c", "import tkinter; tkinter.Tk().destroy()"],
                                 capture_output=True, timeout=20).returncode == 0:
            return py
    return None


def _wait_window(title: str, timeout: float = 10) -> None:
    from desktop_control.backends import BackendError, detect

    b = detect()
    end = time.monotonic() + timeout
    err = None
    while time.monotonic() < end:
        try:  # wmctrl & co. fail while the window manager is still starting
            if any(title in w["title"] for w in b.windows()):
                return
        except BackendError as e:
            err = e
        time.sleep(0.3)
    pytest.fail(f"window {title!r} did not appear" + (f" (last error: {err})" if err else ""))


def test_doctor_runs():
    out = server.doctor()
    assert isinstance(out, str) and out.strip()
    print(out)


def test_screenshot_ratio():
    imgs = _images(server.screenshot())
    assert len(imgs) == 1
    v = server.view()
    w, h = imgs[0].size
    assert w == round(v["w"] * v["k"])
    assert w / h == pytest.approx(v["w"] / v["h"], rel=0.01)


def test_list_windows():
    from desktop_control.backends import detect

    wins = detect().windows()
    assert isinstance(wins, list)
    for w in wins:
        assert {"id", "title", "x", "y", "w", "h"} <= set(w)
    assert isinstance(server.list_windows(), str)


@pytest.mark.parametrize("x, y", [(100, 100), (400, 300)])
def test_move_mouse_and_read_back(x, y):
    server.screenshot()  # fix the view
    server.move_mouse(x, y)
    time.sleep(0.2)
    cx, cy = (int(v) for v in server.cursor_position().replace(" ", "").split(",")[:2])
    assert abs(cx - x) <= 2 and abs(cy - y) <= 2


@pytest.fixture
def tk_entry():
    py = _tk_python()
    if py is None:
        pytest.skip("no python with tkinter")
    title = "dc-test-entry"
    p = subprocess.Popen([py, str(HERE / "tk_entry.py"), title], stdout=subprocess.PIPE,
                         text=True, encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    try:
        geo = json.loads(p.stdout.readline())
        _wait_window(title)
        yield p, title, geo
    finally:
        if p.poll() is None:
            p.kill()


# On macOS window titles are empty without the Screen Recording grant (CI runners never have it),
# so _wait_window and focus_window cannot find the Tk window by title.
@pytest.mark.skipif(sys.platform == "darwin", reason="macOS: window titles are empty without Screen Recording permission")
def test_click_and_type_into_tk_entry(tk_entry):
    p, title, geo = tk_entry
    server.focus_window(title)
    server.screenshot()
    sx, sy = server.to_shot(server.view(), geo["x"] + geo["w"] // 2, geo["y"] + geo["h"] // 2)
    server.click(sx, sy)
    server.type_text(TEXT, enter=True)
    out, _ = p.communicate(timeout=15)
    assert f"VALUE:{TEXT}" in out


@pytest.mark.skipif(not sys.platform.startswith("linux") or not shutil.which("zenity"), reason="Linux + zenity only")
def test_ui_set_text_into_zenity():
    title = "dc-test-zenity"
    p = subprocess.Popen(["zenity", "--entry", "--title", title, "--text", "Введите текст"],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
    try:
        _wait_window(title)
        time.sleep(1.0)  # let the AT-SPI tree populate
        index = None
        for role in ("text", "entry"):
            try:
                out = server.ui_find(role=role, window=title)
            except Exception as e:
                pytest.skip(f"no accessibility tree for zenity: {e}")
            for line in out.splitlines()[1:]:
                head, _, rest = line.partition(". ")
                if head.isdigit() and ("text" in rest or "entry" in rest) and "password" not in rest:
                    index = int(head)
                    break
            if index:
                break
        if index is None:
            pytest.skip("zenity entry not exposed over AT-SPI")
        msg = server.ui_set_text(index, TEXT)
        assert "ВНИМАНИЕ" not in msg
        server.focus_window(title)
        server.key("Return")
        out, _ = p.communicate(timeout=15)
        assert out.strip() == TEXT
    finally:
        if p.poll() is None:
            p.kill()
