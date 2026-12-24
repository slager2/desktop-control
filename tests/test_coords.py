"""Coordinate mapping between screenshot pixels and real screen pixels.

The server must expose these pure functions in `desktop_control.server` (no display, no globals):

    def make_view(monitor_rect: dict, shot_width: int) -> dict:
        '''monitor_rect: {"left", "top", "width", "height"} in real pixels (one entry of
        Backend.monitors()). Returns {"left", "top", "w", "h", "k"} where w/h are the real size and
        k = min(1.0, shot_width / width) is the screenshot scale (never upscales). Extra keys
        such as "monitor" are allowed.'''

    def to_real(view: dict, x: float, y: float) -> tuple[int, int]:
        '''screenshot -> real: (round(left + x / k), round(top + y / k))'''

    def to_shot(view: dict, x: float, y: float) -> tuple[int, int]:
        '''real -> screenshot: (round((x - left) * k), round((y - top) * k))'''

Both return plain ints. The stateful helpers that use the current view (and the global
SHOT_WIDTH, also exposed as `desktop_control.server.SHOT_WIDTH`) are built on top of these.
"""
import pytest

from desktop_control.server import make_view, to_real, to_shot


def test_view_fields_and_scale():
    v = make_view({"left": 0, "top": 0, "width": 2732, "height": 1536}, 1366)
    assert (v["left"], v["top"], v["w"], v["h"]) == (0, 0, 2732, 1536)
    assert v["k"] == pytest.approx(0.5)


def test_never_upscales():
    v = make_view({"left": 0, "top": 0, "width": 1280, "height": 800}, 1366)  # 1.02 MP: under every cap
    assert v["k"] == 1.0
    assert to_real(v, 640, 512) == (640, 512)
    assert to_shot(v, 640, 512) == (640, 512)


def test_scaled_mapping():
    v = make_view({"left": 0, "top": 0, "width": 3840, "height": 2160}, 1280)  # k = 1/3
    assert to_real(v, 0, 0) == (0, 0)
    assert to_real(v, 1280, 720) == (3840, 2160)
    assert to_real(v, 100, 50) == (300, 150)
    assert to_shot(v, 300, 150) == (100, 50)
    assert to_shot(v, 3839, 2159) == (1280, 720)


def test_second_monitor_offset():
    # right-hand monitor of a 1920 + 2560 layout, also shifted down
    v = make_view({"left": 1920, "top": 120, "width": 2560, "height": 1440}, 1280)  # k = 0.5
    assert to_real(v, 0, 0) == (1920, 120)
    assert to_real(v, 10, 20) == (1940, 160)
    assert to_shot(v, 1940, 160) == (10, 20)


def test_negative_origin():
    # a monitor left of / above the primary one has negative coordinates
    v = make_view({"left": -1920, "top": -200, "width": 1920, "height": 1080}, 1366)
    assert to_real(v, 0, 0) == (-1920, -200)
    sx, sy = to_shot(v, -960, 340)
    assert to_real(v, sx, sy) == pytest.approx((-960, 340), abs=2)


def test_returns_ints():
    v = make_view({"left": 0, "top": 0, "width": 2733, "height": 1537}, 1366)
    for p in (to_real(v, 123.4, 56.7), to_shot(v, 1001.5, 77.2)):
        assert all(type(c) is int for c in p)


@pytest.mark.parametrize("width, shot", [(1920, 1366), (2560, 1366), (3840, 1366), (5120, 1600), (1366, 1366)])
def test_round_trip_within_one_screenshot_pixel(width, shot):
    v = make_view({"left": 0, "top": 0, "width": width, "height": width * 9 // 16}, shot)
    for sx in (0, 1, 333, 777, round(width * v["k"]) - 1):
        rx, ry = to_real(v, sx, sx // 2)
        bx, by = to_shot(v, rx, ry)
        assert abs(bx - sx) <= 1 and abs(by - sx // 2) <= 1
