"""Region screenshots and the cheap_frames flag on Wayland. All mocked."""
from __future__ import annotations

import io

import pytest
from PIL import Image
from test_wayland import make, no_real_processes  # noqa: F401  (autouse fixture)

from desktop_control.backends import wayland as wl
from desktop_control.backends.base import BackendError

ROOT = [{"left": 0, "top": 0, "width": 3840, "height": 2160}] * 2


def _png(w, h) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (9, 8, 7)).save(buf, "PNG")
    return buf.getvalue()


def _shots(monkeypatch, compositor, tools):
    b = make(monkeypatch, compositor)
    b._mon_cache = (float("inf"), ROOT)
    monkeypatch.setattr(b, "_has", lambda tool: tool in tools)
    calls = []

    def run(*cmd, **k):
        calls.append(cmd)
        if cmd[0] == "grim":
            if "-g" in cmd:
                w, h = cmd[cmd.index("-g") + 1].split()[1].split("x")
                return _png(int(w), int(h))
            return _png(3840, 2160)
        raise BackendError(f"{cmd[0]}: missing")
    monkeypatch.setattr(b, "_run", run)
    return b, calls


def test_region_grab_asks_grim_for_the_region_only(monkeypatch):
    b, calls = _shots(monkeypatch, "sway", {"grim"})
    img = b.grab(100, 200, 640, 480)
    assert img.size == (640, 480)
    assert calls == [("grim", "-t", "png", "-g", "100,200 640x480", "-")]  # no full shot, no crop
    b.grab(0, 0, 10, 10)
    assert calls[-1] == ("grim", "-t", "png", "-g", "0,0 10x10", "-") and len(calls) == 2


def test_region_grab_hidpi_output_is_scaled_to_logical(monkeypatch):
    b, calls = _shots(monkeypatch, "hyprland", {"grim"})

    def run(*cmd, **k):
        calls.append(cmd)
        return _png(1280, 960)  # scale 2: grim returns physical pixels
    monkeypatch.setattr(b, "_run", run)
    assert b.grab(10, 10, 640, 480).size == (640, 480)


def test_gnome_does_not_try_grim_first_for_a_region(monkeypatch):
    b, calls = _shots(monkeypatch, "gnome", {"grim"})
    monkeypatch.setattr(b, "_shot_once", lambda m: Image.new("RGB", (3840, 2160)) if m == "portal"
                        else pytest.fail(f"{m} tried before the portal"))
    assert b.grab(0, 0, 100, 100).size == (100, 100)
    assert calls == [] and b._shot_method == "portal"


def test_region_grim_used_once_grim_proved_itself_on_gnome(monkeypatch):
    b, calls = _shots(monkeypatch, "gnome", {"grim"})
    b._shot_method = "grim"
    b.grab(5, 5, 50, 50)
    assert calls == [("grim", "-t", "png", "-g", "5,5 50x50", "-")]


@pytest.mark.parametrize("compositor,tools,cheap", [
    ("sway", {"grim"}, True),
    ("hyprland", {"grim"}, True),
    ("river", {"grim"}, True),
    ("kde", {"spectacle", "grim"}, False),
    ("gnome", {"gdbus", "grim"}, False),
    ("gnome", set(), False),  # portal
    ("river", set(), False),  # no grim: portal
])
def test_cheap_frames_by_compositor_and_method(monkeypatch, compositor, tools, cheap):
    b, _ = _shots(monkeypatch, compositor, tools)
    assert b.cheap_frames is cheap


def test_cheap_frames_follows_the_method_that_worked(monkeypatch):
    b, _ = _shots(monkeypatch, "sway", {"grim"})
    b._shot_method = "portal"  # grim broke, the portal took over
    assert b.cheap_frames is False
    b._shot_method = "grim"
    assert b.cheap_frames is True


def test_cheap_frames_on_other_backends():
    from desktop_control.backends import macos, windows
    assert windows.WindowsBackend.cheap_frames is True
    assert macos.MacBackend.cheap_frames is True
    assert wl.WaylandBackend.doctor_covers_screenshot is True


def test_kde_terminal_check_asks_only_for_the_active_window(monkeypatch):
    b, _ = _shots(monkeypatch, "kde", {"kdotool"})
    calls = []

    def run(*cmd, **k):
        calls.append(cmd)
        return {"getactivewindow": b"{w1}\n", "getwindowclassname": b"org.kde.konsole\n"}[cmd[1]]
    monkeypatch.setattr(b, "_run", run)
    assert b.terminal_paste_combo() == "ctrl+shift+v"
    assert calls == [("kdotool", "getactivewindow"), ("kdotool", "getwindowclassname", "{w1}")]


def test_window_titles_are_sanitized(monkeypatch):
    b, _ = _shots(monkeypatch, "sway", {"grim"})
    monkeypatch.setattr(b, "_windows", lambda: [{"id": 1, "title": "a\nb\x1b[31m", "app": "x\ny", "active": True}])
    w = b.windows()[0]
    assert "\n" not in w["title"] + w["app"] and "\x1b" not in w["title"]
