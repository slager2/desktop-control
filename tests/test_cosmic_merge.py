"""Where the COSMIC parts meet: the picture of a monitor that is gone, and whose windows need an app id."""
import pytest
from PIL import Image

from desktop_control.backends import wayland
from desktop_control.backends.base import BackendError


@pytest.fixture
def be(monkeypatch):
    b = wayland.WaylandBackend.__new__(wayland.WaylandBackend)
    b._shot_method = "portal"
    b._mon_cache = None
    monkeypatch.setattr(b, "_full_shot", lambda skip=None: Image.new("RGB", (100, 100), "white"), raising=False)
    return b


def _screens(monkeypatch, b, *mons):
    monkeypatch.setattr(b, "monitors", lambda: wayland.bbox(
        [{"left": x, "top": y, "width": w, "height": h} for x, y, w, h in mons]), raising=False)


def test_fallback_shot_of_a_removed_monitor_is_an_error(be, monkeypatch):
    _screens(monkeypatch, be, (0, 0, 100, 100))
    with pytest.raises(BackendError, match="outside"):
        be.grab(100, 0, 50, 50)


def test_fallback_shot_of_a_gap_between_monitors_is_an_error(be, monkeypatch):
    _screens(monkeypatch, be, (0, 0, 50, 50), (50, 50, 50, 50))
    with pytest.raises(BackendError, match="outside"):
        be.grab(60, 0, 20, 20)


def test_fallback_shot_that_touches_a_monitor_still_works(be, monkeypatch):
    _screens(monkeypatch, be, (0, 0, 100, 100))
    img = be.grab(90, 90, 20, 20)
    assert img.size == (20, 20) and img.getpixel((0, 0)) == (255, 255, 255)


@pytest.mark.parametrize("compositor, sent", [("cosmic", True), ("kde", False), ("sway", False), ("hyprland", False)])
def test_only_cosmic_windows_are_looked_up_by_app_id(monkeypatch, compositor, sent):
    b = wayland.WaylandBackend.__new__(wayland.WaylandBackend)
    monkeypatch.setattr(b, "compositor", compositor, raising=False)
    seen = {}
    monkeypatch.setattr(wayland, "atspi_call", lambda argv, stdin, env, timeout: seen.update(env) or {})
    b._atspi({"x": 0, "y": 0, "w": 9, "h": 9, "pid": 0, "title": "t", "app": "org.good.Files"}, "tree")
    assert ("ATSPI_APP_ID" in seen) is sent
