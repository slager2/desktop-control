"""Live: the agent's cursor over a real window, on X11 with a compositor and on sway (DESKTOP_LIVE=1).

A white GTK 3 window fills the screen and counts its own clicks. The cursor must be there for a human
(a raw picture shows it) and never in a picture the agent takes.
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time

import pytest

import desktop_control.server as server
from desktop_control.agent_cursor import AgentCursor

SWAY = bool(os.environ.get("SWAYSOCK"))
pytestmark = [pytest.mark.live, *([pytest.mark.wayland] if SWAY else []),
              pytest.mark.skipif(sys.platform != "linux" or not shutil.which("/usr/bin/python3")
                                 or not (SWAY or os.environ.get("DISPLAY")), reason="Linux with GTK 3 only")]
COLOR = "#ff00c8"

WINDOW = r'''
import sys, gi
gi.require_version("Gdk", "3.0"); gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk
w = Gtk.Window(title="dc-cursor-test")
a = Gtk.DrawingArea()
a.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK)
white = sys.argv[1] == "white"
def draw(_, cr):
    cr.set_source_rgb(*([1] * 3 if white else [0] * 3)); cr.paint()
a.connect("draw", draw)
a.connect("button-press-event", lambda _, e: print("press", flush=True))
a.connect("button-release-event", lambda _, e: print("release", flush=True))
w.add(a); w.fullscreen(); w.show_all()
GLib.timeout_add(700, lambda: print("ready", flush=True) and False)
GLib.timeout_add_seconds(60, Gtk.main_quit)
Gtk.main()
'''


@pytest.fixture(params=["white", "black"])
def window(request, monkeypatch):
    c = AgentCursor({"DESKTOP_CURSOR": "1", "DESKTOP_CURSOR_COLOR": COLOR, "DESKTOP_CURSOR_LABEL": "Клод"})
    monkeypatch.setattr(server, "CURSOR", c)
    p = subprocess.Popen(["/usr/bin/python3", "-c", WINDOW, request.param], stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline().strip() == "ready"
        server.set_backend(None)
        server.move_mouse(300, 300)
        end = time.monotonic() + 5
        while not c.ready:
            if c.error:
                pytest.skip(c.error)
            assert time.monotonic() < end, "the helper did not start"
            time.sleep(0.05)
        yield c, p
    finally:
        c.kill()
        p.kill()
        p.wait()
        server.set_backend(None)


def pink(img) -> int:
    """Pixels of the cursor's color (nothing else on the screen is pink)."""
    return sum(n for n, (r, g, b) in img.convert("RGB").getcolors(1 << 24) if r > 150 and b > 110 and g < 110)


def raw(c):
    m = server.backend().monitors()[0]
    return c.raw_grab(m["left"], m["top"], m["width"], m["height"])


def test_seen_by_a_human_and_in_no_picture_of_the_agent(window):
    c, p = window
    for i in range(12):
        server.click(200 + 20 * i, 200)
        assert pink(server.grab_view()) == 0, f"picture {i}"
    time.sleep(0.8)
    assert pink(raw(c)) > 100  # without the hiding it would be in the picture


def test_clicks_go_through_and_a_dead_helper_does_not_stop_a_drag(window):
    c, p = window
    for _ in range(3):
        server.click(300, 300)
        time.sleep(0.5)  # not a triple click
    assert [p.stdout.readline().strip() for _ in range(6)] == ["press", "release"] * 3
    be, real, moves = server.backend(), server.backend().move, []

    def move(x, y):
        moves.append(x)
        if len(moves) == 6:
            os.kill(c.proc.pid, signal.SIGKILL)
        real(x, y)
    be.move = move
    server.drag(200, 200, 500, 200)
    assert [p.stdout.readline().strip() for _ in range(2)] == ["press", "release"] and len(moves) == 13


def test_the_cursor_is_no_news_for_the_other_tools(window):
    server.screenshot(skip_if_unchanged=True)
    out = [server.click(400, 300) for _ in range(3)]
    assert not [o for o in out if "window" in o.casefold()], out
    server.screenshot()
    time.sleep(0.6)  # the cursor is back on the screen and its badge moves
    assert "has not changed" in str(server.screenshot(skip_if_unchanged=True))
    shot = server.screenshot(window="dc-cursor-test")
    assert "covered by" not in str(shot)
