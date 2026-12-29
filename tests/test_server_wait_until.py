"""wait_for(until=...): the screen changes, goes quiet, a window opens or closes. Without text or role."""
from __future__ import annotations

import threading

import pytest
from PIL import Image, ImageDraw

import desktop_control.server as server
from tests.conftest import FAKE_H, FAKE_W

DIALOG = {"id": "0x9", "title": "Save changes?", "app": "kate", "pid": 11, "x": 100, "y": 100, "w": 400, "h": 200,
          "active": False, "hidden": False, "desk": 0}


@pytest.fixture
def timed(fake, monkeypatch):
    """Sleeps move the fake clock; fake.scene(t) gives the boxes on the screen t seconds from now."""
    monkeypatch.setattr(server.time, "sleep", fake.clock.sleep)
    t0, fake.scene = fake.clock.now(), lambda t: []
    fake.now = lambda: fake.clock.now() - t0

    def grab(left, top, width, height):
        img = Image.new("RGB", (FAKE_W, FAKE_H), (40, 40, 40))
        for b in fake.scene(fake.now()):
            ImageDraw.Draw(img).rectangle(b, fill=(230, 230, 230))
        return img.crop((left, top, left + width, top + height))
    fake.grab = grab
    return fake


def spinner(t):
    i = int(t * 10) % 4
    return [(2000 + 20 * (i % 2), 1000 + 20 * (i // 2), 2012 + 20 * (i % 2), 1012 + 20 * (i // 2))]


def test_changed(timed):
    timed.scene = lambda t: [(400, 400, 1400, 1000)] if t >= 2 else []
    out = server.wait_for(until="changed")
    assert out.startswith("changed after 2.") and "(200,200)" in out and timed.now() < 2.5


def test_not_changed_is_a_plain_no(timed):
    out = server.wait_for(until="changed", timeout=3)
    assert out.startswith("no change within 3 s") and 3 <= timed.now() < 3.3


def test_noise_is_named_in_the_no(timed):
    timed.scene = spinner
    out = server.wait_for(until="changed", timeout=3)
    assert out.startswith("no change within 3 s") and "keeps moving" in out and "(10" in out  # 2000/2


def test_a_change_before_the_wait_is_mentioned(timed):
    server.screenshot()
    timed.scene = lambda t: [(400, 400, 1400, 1000)]
    out = server.wait_for(until="changed", timeout=1)
    assert out.startswith("no change within 1 s") and "before this wait" in out


def test_quiet(timed):
    timed.scene = lambda t: spinner(t) if t < 2 else []
    out = server.wait_for(until="quiet")
    assert out.startswith("quiet after") and 2.9 < timed.now() < 3.3


def test_not_quiet_says_where_it_moves(timed):
    timed.scene = spinner
    out = server.wait_for(until="quiet", timeout=4)
    assert out.startswith("not quiet within 4 s") and "(1000,500)" in out
    assert server.wait_for(until="quiet", timeout=0.5).startswith("not quiet within 0.5 s")


def test_region_and_window_limit_the_watch(timed):
    timed.scene = spinner
    assert server.wait_for(until="quiet", x0=0, y0=0, x1=300, y1=300).startswith("quiet")
    assert server.wait_for(until="quiet", window="Firefox").startswith("quiet")  # the spinner is outside of it
    timed.scene = lambda t: [(1400, 100, 2500, 700)] if t > 12 else []
    assert server.wait_for(until="changed", window="Firefox", timeout=20).startswith("no change")


def test_window_opens(timed):
    real = timed.windows

    def windows():
        return real() + ([dict(DIALOG)] if timed.now() >= 1 else [])
    timed.windows = windows
    out = server.wait_for(until="window", window="save changes")
    assert out.startswith('window "Save changes?" is open after 1.') and "0x9" in out
    assert "already open" in server.wait_for(until="window", window="save changes")
    assert server.wait_for(until="window", window="Нет", timeout=1).startswith('no window "Нет" within 1 s')


def test_window_closes(timed):
    real = timed.windows

    def windows():
        return real() + ([dict(DIALOG)] if timed.now() < 1 else [])
    timed.windows = windows
    assert server.wait_for(until="window", window="save changes", gone=True).startswith('window "Save changes?" closed after 1.')
    out = server.wait_for(until="window", window="save changes", gone=True)
    assert "was not there" in out and "closed after" not in out
    assert server.wait_for(until="window", window="Firefox", gone=True, timeout=1).startswith(
        'window "Mozilla Firefox" is still open after 1 s')


def test_a_window_list_that_fails_is_no_success(timed):
    def broken():
        raise server.BackendError("no list")
    timed.windows = broken
    assert "NOT confirmed" in server.wait_for(until="window", window="x", timeout=1)
    with pytest.raises(server.BackendError, match="no list"):
        server.wait_for(until="window", window="x", timeout=1, gone=True)


@pytest.mark.parametrize("args,why", [
    ({"until": "stable"}, "changed, quiet or window"),
    ({"until": "changed", "text": "x"}, "text or role"),
    ({"until": "quiet", "role": "entry"}, "text or role"),
    ({"until": "changed", "gone": True}, "gone"),
    ({"until": "window"}, "window"),
    ({"until": "window", "window": "x", "x0": 1, "y0": 1, "x1": 5, "y1": 5}, "x0"),
    ({"until": "changed", "window": "Firefox", "x0": 1, "y0": 1, "x1": 5, "y1": 5}, "not both"),
    ({"until": "changed", "x0": 1}, "x0,y0,x1,y1"),
    ({"until": "changed", "timeout": 31}, "timeout"),
])
def test_validation_also_before_a_batch(timed, args, why):
    with pytest.raises(server.BackendError, match=why):
        server.wait_for(**args)
    timed.calls.clear()
    with pytest.raises(server.BackendError, match=why):
        server.batch([{"tool": "key", "combo": "Tab"}, {"tool": "wait_for", **args}])
    assert not [c for c in timed.calls if c[0] == "keys"]


def test_costly_frames_are_an_error(timed):
    timed.cheap_frames = False
    for until in ("changed", "quiet"):
        with pytest.raises(server.BackendError, match="not possible on this system"):
            server.wait_for(until=until)


def test_batch(timed):
    timed.scene = lambda t: [(400, 400, 1400, 1000)] if t >= 2 else []
    steps = [{"tool": "wait_for", "until": "changed"}, {"tool": "wait_for", "until": "quiet"}, {"tool": "key", "combo": "Tab"}]
    out = server.batch(steps, look=False)
    assert "1. wait_for: changed after" in out and "2. wait_for: quiet after" in out and "3. pressed Tab" in out
    out = server.batch([{"tool": "wait_for", "until": "changed", "timeout": 1}, {"tool": "key", "combo": "Tab"}], look=False)
    assert "ERROR in wait_for: no change within 1 s" in out and "pressed" not in out


def test_batch_waits_count_together(timed):
    out = server.batch([{"tool": "wait_for", "until": "quiet", "timeout": 30}] + [{"tool": "wait", "seconds": 10}] * 5
                       + [{"tool": "wait_for", "until": "changed", "timeout": 30}], look=False)
    assert "are used up" in out and timed.now() <= 61


def test_takeover_and_cancel_end_the_wait(timed, monkeypatch):
    server.wait_for(until="quiet")
    timed.idle = 0
    server._state["t_act"] -= 5
    with pytest.raises(server.BackendError, match="Paused"):
        server.wait_for(until="changed")
    server.set_backend(timed)
    flag = threading.Event()
    flag.set()
    monkeypatch.setattr(server, "_cancel", flag)
    for args in ({"until": "changed"}, {"until": "quiet"}, {"until": "window", "window": "x"}):
        with pytest.raises(server.Cancelled):
            server.wait_for(**args)


def test_old_numbers_expire(timed):
    server.ui_find()
    timed.scene = lambda t: [(400, 400, 1400, 1000)] if t >= 1 else []
    server.wait_for(until="changed")
    with pytest.raises(server.BackendError, match="stale"):
        server.ui_click(1)
