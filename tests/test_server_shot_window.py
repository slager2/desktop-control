"""screenshot(window=...) and screenshot(skip_if_unchanged=True)."""
from __future__ import annotations

import io

import pytest
from PIL import Image

import desktop_control.server as server
from desktop_control.backends import BackendError
from desktop_control.backends.x11 import X11Backend


def size(img):
    return Image.open(io.BytesIO(img.data)).size


def two_monitors(fake):
    fake.mons = [{"left": 0, "top": 0, "width": 2732, "height": 768}, {"left": 0, "top": 0, "width": 1366, "height": 768},
                 {"left": 1366, "top": 0, "width": 1366, "height": 768}]


# ---------------- window ----------------

@pytest.mark.parametrize("window", ["active", "0x1", "firefox"])
def test_window_is_cropped_in_full_screenshot_coordinates(fake, window):
    info, img = server.screenshot(window=window)
    assert size(img) == (683, 384)  # 1366x768 real pixels at the same scale 0.5, not enlarged
    assert 'window "Mozilla Firefox"' in info and "(0,0)-(683,384)" in info and "coordinates as on the full screenshot" in info
    server.click(600, 300)
    assert ("click", 1200, 600, "left", 1, []) in fake.calls


def test_looking_never_brings_the_window_forward(fake):
    info, _ = server.screenshot(window="Терминал")
    assert not any(c[0] == "focus" for c in fake.calls) and 'active window: "Mozilla Firefox"' in info


def test_window_with_a_region_is_an_error(fake):
    for kw in ({"x0": 0, "y0": 0, "x1": 10, "y1": 10}, {"x0": 0}):
        with pytest.raises(BackendError, match="window or x0"):
            server.screenshot(window="active", **kw)
    assert fake.calls == []


def test_minimized_window_is_an_error_and_unknown_is_said(fake):
    fake.wins[1]["hidden"] = True
    with pytest.raises(BackendError, match="minimized"):
        server.screenshot(window="Терминал")
    fake.wins[1]["hidden"] = None
    assert "not known whether" in server.screenshot(window="Терминал")[0]


def test_covered_or_unknown_order_is_said(fake):
    assert "window order is not known" in server.screenshot(window="Терминал")[0]
    fake.covering = lambda w: ["Калькулятор"]
    assert 'covered by "Калькулятор"' in server.screenshot(window="Терминал")[0]
    fake.covering = lambda w: []
    info = server.screenshot(window="Терминал")[0]
    assert "covered" not in info and "order" not in info


def test_the_monitor_of_the_window_is_shown(fake):
    two_monitors(fake)
    info, img = server.screenshot(window="Терминал")
    assert "monitor 2 of 2" in info and size(img) == (1366, 768)
    with pytest.raises(BackendError, match="not on monitor 1"):
        server.screenshot(window="Терминал", monitor=1)


def test_a_failed_window_shot_keeps_the_coordinates(fake):
    two_monitors(fake)
    server.screenshot(monitor=1)
    with pytest.raises(BackendError):
        server.screenshot(window="Терминал", monitor=1)
    with pytest.raises(BackendError):
        server.screenshot(window="нет такого")
    assert server.view()["monitor"] == 1


def test_marks_number_that_window(fake):
    info, _ = server.screenshot(window="Терминал", marks=True)
    assert '"Терминал": found' in info and 'active window: "Mozilla Firefox"' in info
    server.ui_click(1)
    assert ("a11y_act", "0x2", "0/1") in fake.calls


# ---------------- skip_if_unchanged ----------------

def test_skip_returns_text_only_when_the_exact_frame_is_the_same(fake):
    assert len(server.screenshot(skip_if_unchanged=True)) == 2  # nothing to compare with
    assert len(server.screenshot()) == 2  # off by default
    out = server.screenshot(skip_if_unchanged=True)
    assert isinstance(out, str) and "not changed" in out
    img = fake.grab(0, 0, 2732, 1536).copy()
    img.putpixel((2731, 1535), (41, 40, 40))  # one pixel, one step
    fake._frames[(2732, 1536)] = img
    assert len(server.screenshot(skip_if_unchanged=True)) == 2
    assert isinstance(server.screenshot(skip_if_unchanged=True), str)


def test_other_parameters_are_another_picture(fake):
    server.screenshot()
    for kw in ({"grid": True}, {"x0": 0, "y0": 0, "x1": 50, "y1": 50}, {"window": "active"}, {"marks": True}, {}):
        assert len(server.screenshot(skip_if_unchanged=True, **kw)) == 2, kw
        assert isinstance(server.screenshot(skip_if_unchanged=True, **kw), str), kw


def test_another_monitor_is_another_picture(fake):
    two_monitors(fake)
    server.screenshot(monitor=1)
    assert len(server.screenshot(monitor=2, skip_if_unchanged=True)) == 2
    assert isinstance(server.screenshot(monitor=2, skip_if_unchanged=True), str)
    assert server.view()["monitor"] == 2


def test_marks_stay_usable_and_a_changed_list_is_a_new_picture(fake):
    server.screenshot(marks=True)
    server._state["tree"] = None  # as after an action
    assert isinstance(server.screenshot(marks=True, skip_if_unchanged=True), str)
    server.ui_click(1)
    fake.items.pop()  # the tree changed, no pixel did
    assert len(server.screenshot(marks=True, skip_if_unchanged=True)) == 2


# ---------------- X11 stacking ----------------

class XL:
    alive = True
    ROOT = 1

    def __init__(self, stack, wins, desktop=0):
        self.root, self.stack, self.wins, self.desktop = self.ROOT, stack, wins, desktop

    def prop_ints(self, w, name):
        if w == self.root:
            return {"_NET_CLIENT_LIST_STACKING": self.stack, "_NET_CURRENT_DESKTOP": [self.desktop]}[name]
        d = self.wins[w]
        return {"_NET_WM_DESKTOP": [d.get("desk", 0)], "_GTK_FRAME_EXTENTS": d.get("shadow")}[name]

    def prop_atoms(self, w, name):
        return self.wins[w].get({"_NET_WM_WINDOW_TYPE": "types", "_NET_WM_STATE": "state"}[name], [])

    def prop_text(self, w, name):
        return self.wins[w].get("title", "")

    def geometry(self, w):
        return self.wins[w].get("geo")


def x11(stack, wins, **kw):
    b = X11Backend.__new__(X11Backend)
    b._xl = XL(stack, wins, **kw)
    return b


ME = {"id": "0x0000000a", "title": "me", "x": 100, "y": 100, "w": 200, "h": 100}


def test_x11_covering():
    base = {10: {"title": "me", "geo": (100, 100, 200, 100)}}
    over = {"title": "over", "geo": (250, 150, 300, 300)}
    assert x11([10, 11], {**base, 11: over}).covering(ME) == ["over"]
    assert x11([11, 10], {**base, 11: over}).covering(ME) == []  # below
    for harmless in ({**over, "state": ["_NET_WM_STATE_HIDDEN"]}, {**over, "desk": 1}, {**over, "geo": (300, 100, 50, 50)},
                     {**over, "geo": None}, {"title": "shadow only", "geo": (290, 100, 100, 100), "shadow": [20, 20, 20, 20]}):
        assert x11([10, 11], {**base, 11: harmless}).covering(ME) == [], harmless
    assert x11([10, 11], {**base, 11: {**over, "desk": 0xFFFFFFFF}}).covering(ME) == ["over"]  # on all desktops
    assert x11(None, base).covering(ME) is None and x11([11], {11: over}).covering(ME) is None


def test_x11_window_on_another_desktop_is_an_error():
    with pytest.raises(BackendError, match="another desktop"):
        x11([10], {10: {"desk": 1, "geo": (100, 100, 200, 100)}}).covering(ME)
