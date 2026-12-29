"""Server wiring of settle.wait_for_settle: messages, profiles, frame reuse, paste hook."""
from __future__ import annotations

import pytest
from PIL import Image, ImageDraw

import desktop_control.server as server
from desktop_control import settle as S
from tests.conftest import FAKE_H, FAKE_W


def scripted(fake, script):
    """fake.grab returns frames by the fake settle clock: script = [(from_ms, boxes)], drawn on a
    dark desktop (real-pixel boxes)."""
    t_start = fake.clock.now()

    def grab(left, top, width, height):
        fake.calls.append(("grab", left, top, width, height))
        ms = (fake.clock.now() - t_start) * 1000
        boxes = script[0][1]
        for at, b in script:
            if ms >= at:
                boxes = b
        img = Image.new("RGB", (FAKE_W, FAKE_H), (40, 40, 40))
        d = ImageDraw.Draw(img)
        for box in boxes:
            d.rectangle(box, fill=(230, 230, 230))
        return img.crop((left, top, left + width, top + height))
    fake.grab = grab


def test_static_screen_says_did_not_change(fake):
    out = server.click(10, 10)
    assert "no visible change within" in out
    assert "still changing" not in out and "changed area" not in out


def test_change_reports_area_in_screenshot_coordinates(fake):
    scripted(fake, [(0, []), (30, [(1000, 600, 1199, 799)])])
    out = server.click(10, 10)
    assert "no visible change" not in out and "still changing" not in out
    area = out.split("changed area ")[1]
    (x0, y0), (x1, y1) = [tuple(int(v) for v in p.strip("()").split(",")) for p in area.split("-")]
    # real 1000..1199 x 600..799 at k=0.5 -> 500..600 x 300..400, give or take one grid cell
    # (8 small pixels = 176 real = 88 screenshot pixels on this 2732 px desktop)
    assert 410 <= x0 <= 500 and 210 <= y0 <= 300 and 600 <= x1 <= 690 and 400 <= y1 <= 490


def test_animation_is_reported(fake):
    scripted(fake, [(t, [(t * 2, 100, t * 2 + 400, 500)]) for t in range(0, 3000, 20)])
    out = server.key("Tab")
    assert "(screen still changing: animation or loading)" in out


def test_look_reuses_the_settle_frame(fake, monkeypatch):
    scripted(fake, [(0, []), (30, [(0, 0, 500, 500)])])
    seen = {}
    real_render = server.render

    def spy(*a, **kw):
        seen["img"] = kw.get("img")
        return real_render(*a, **kw)
    monkeypatch.setattr(server, "render", spy)
    out = server.click(10, 10, look=True)
    # render got the last settle frame, so it grabbed nothing of its own
    assert isinstance(out, list) and seen["img"] is not None and seen["img"] is server._state["frame"]


def test_profiles_per_tool(fake, monkeypatch):
    used = []
    real = S.wait_for_settle

    def spy(grab, before, profile, **kw):
        used.append(profile)
        return real(grab, before, profile, **kw)
    monkeypatch.setattr(server.S, "wait_for_settle", spy)
    server.click(1, 1)
    server.key("Tab")
    server.type_text("x")
    server.scroll(5, 5)
    server.focus_window("Терминал")
    server.drag(1, 1, 5, 5)
    server.ui_find()
    server.ui_click(1)
    assert used == [S.PROFILES[k] for k in ("click", "key", "type_text", "scroll", "focus_window", "drag", "ui_click")]


def test_batch_profiles_are_short_and_focus_keeps_full(fake, monkeypatch):
    used = []
    real = S.wait_for_settle

    def spy(grab, before, profile, **kw):
        used.append(profile)
        return real(grab, before, profile, **kw)
    monkeypatch.setattr(server.S, "wait_for_settle", spy)
    server.batch([{"tool": "focus_window", "window": "Терминал"}, {"tool": "click", "x": 1, "y": 1},
                  {"tool": "key", "combo": "Tab"}], look=False)
    assert used[0] == S.PROFILES["focus_window"]
    assert used[1].skip_first and used[1].max_ms == 250 and used[1].quiet_ms == 50
    assert not used[2].skip_first and used[2].max_ms == 250


def test_batch_click_takes_no_before_frame(fake):
    server.screenshot()
    fake.calls.clear()
    out = server.batch([{"tool": "click", "x": 1, "y": 1}], look=False)
    assert isinstance(out, str) and "no visible change" not in out
    # static screen, skip_first: a few polls for 50 ms of quiet, nothing like the 600 ms cap
    assert 1 <= len([c for c in fake.calls if c[0] == "grab"]) <= 6


def test_paste_settle_hook_is_installed_and_bounded(fake):
    assert callable(fake.paste_settle)
    t0 = fake.clock.now()
    fake.wait_after_paste(0.6)
    # static screen: the app may not have read the clipboard yet, so the whole cap is used
    assert 0.59 <= fake.clock.now() - t0 <= 0.65
    scripted(fake, [(t, [(t, 0, t + 300, 300)]) for t in range(0, 5000, 20)])
    server.before("type_text")
    t0 = fake.clock.now()
    fake.wait_after_paste(0.3)
    assert fake.clock.now() - t0 <= 0.33  # the cap is the max


def test_paste_settle_hook_installed_on_detect(monkeypatch):
    from tests.conftest import FakeBackend
    b = FakeBackend()
    monkeypatch.setattr(server, "detect", lambda: b)
    server.set_backend(None)
    try:
        assert server.backend() is b and callable(b.paste_settle)
    finally:
        server.set_backend(None)


def test_grab_failure_falls_back_to_a_sleep(fake, monkeypatch):
    def broken(*a):
        raise RuntimeError("no screen")
    fake.grab = broken
    out = server.click(1, 1)
    assert out.startswith("clicked") and "no visible change" not in out


def test_render_never_draws_on_the_settle_frame(fake):
    fake.mons = [{"left": 0, "top": 0, "width": 800, "height": 600}] * 2  # k = 1: no resize copy
    server.screenshot()
    f = Image.new("RGB", (800, 600), (40, 40, 40))
    fake.pos = (100, 100)
    server.render(marks=[{"x": 10, "y": 10, "w": 50, "h": 20, "name": "a", "role": "push button"}], img=f)
    assert f.getextrema() == ((40, 40), (40, 40), (40, 40))


def test_slow_frames_are_never_polled(fake, monkeypatch):
    """cheap_frames False (GNOME portal, spectacle): no captures around an action, a fixed sleep."""
    slept = []
    monkeypatch.setattr(server.time, "sleep", slept.append)
    fake.cheap_frames = False
    out = server.click(10, 10)
    assert sum(slept) == pytest.approx(server.SLOW_FRAMES_SETTLE)  # in slices, so that a stop can end it
    server.key("Tab")
    assert not [c for c in fake.calls if c[0] == "grab"]
    assert "screen change not checked" in out and "no visible change" not in out


def test_slow_frames_look_takes_exactly_one_screenshot(fake):
    fake.cheap_frames = False
    server.click(10, 10, look=True)
    assert len([c for c in fake.calls if c[0] == "grab"]) == 1
    fake.calls.clear()
    server.batch([{"tool": "click", "x": 10, "y": 10}, {"tool": "key", "combo": "Tab"}])
    assert len([c for c in fake.calls if c[0] == "grab"]) == 1


def test_slow_frames_paste_waits_the_full_cap(fake, monkeypatch):
    slept = []
    monkeypatch.setattr(server.time, "sleep", slept.append)
    fake.cheap_frames = False
    fake.wait_after_paste(0.6)
    assert slept == [0.6] and not [c for c in fake.calls if c[0] == "grab"]


def test_paste_settle_waits_for_a_slow_app(fake):
    """The paste shows up after 250 ms (Electron): the clipboard must not be restored before."""
    scripted(fake, [(0, []), (250, [(1000, 600, 1199, 799)])])
    t0 = fake.clock.now()
    fake.wait_after_paste(0.6)
    assert 0.29 <= fake.clock.now() - t0 <= 0.45


def test_keyboard_target_is_focused_before_the_before_frame(fake):
    for act in (lambda: server.type_text("hi", window="Терминал"), lambda: server.key("Tab", window="Терминал")):
        fake.wins[0]["active"], fake.wins[1]["active"] = True, False
        fake.calls.clear()
        act()
        names = [c[0] for c in fake.calls]
        assert names.index("focus") < names.index("grab")
