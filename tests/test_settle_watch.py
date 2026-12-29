"""settle.ChangeWatch and settle.QuietWatch: what counts as a change and as quiet. Frames 1366x768 every 0.1 s."""
from __future__ import annotations

import pytest
from PIL import Image, ImageDraw

from desktop_control import settle as S

SIZE = (1366, 768)


def frame(*boxes, size=SIZE):
    img = Image.new("RGB", size, (250, 250, 250))
    for b in boxes:
        ImageDraw.Draw(img).rectangle(b, fill=(20, 20, 20))
    return img


def caret(t, x=300, on=0.8, off=0.4):
    return [(x, 200, x + 1, 218)] if t % (on + off) < on else []


def clock(t, x=1200):
    """hh:mm:ss: the last digit is another one every second."""
    n = int(t) % 10
    return [(x + 9 * i, 10, x + 9 * i + 5, 22) for i in range(6)] + [(x + 60, 10, x + 62 + n % 5, 13 + n)]


def spinner(t, x=600, y=400, step=0.1):
    i = int(t / step + 1e-6) % 8
    dx, dy = [(0, -12), (9, -9), (12, 0), (9, 9), (0, 12), (-9, 9), (-12, 0), (-9, -9)][i]
    return [(x + dx - 3, y + dy - 3, x + dx + 3, y + dy + 3)]


def run(watch, scene, seconds=5.0, size=SIZE):
    """(when watch said so or None, the watch)"""
    w = watch(frame(*scene(0), size=size))
    for i in range(1, round(seconds * 10) + 1):
        if w.feed(frame(*scene(i / 10), size=size), i / 10):
            return i / 10, w
    return None, w


def test_a_still_screen_does_not_change_and_is_quiet():
    assert run(S.ChangeWatch, lambda t: [])[0] is None
    assert run(S.QuietWatch, lambda t: [])[0] == pytest.approx(S.QUIET_S)


@pytest.mark.parametrize("noise", [caret, clock, spinner, lambda t: caret(t) + clock(t) + spinner(t),
                                   lambda t: spinner(t, step=0.3)])
def test_caret_clock_and_spinner_are_no_change_but_are_named(noise):
    at, w = run(S.ChangeWatch, noise)
    assert at is None and w.ignored()


def test_a_dialog_is_a_change_at_once_also_next_to_the_noise():
    def scene(t):
        return caret(t) + clock(t) + spinner(t) + ([(400, 250, 900, 550)] if t >= 2 else [])
    at, w = run(S.ChangeWatch, scene)
    assert at == pytest.approx(2.0)
    x0, y0, x1, y1 = w.box
    assert x0 <= 400 and y0 <= 250 and x1 >= 900 and y1 >= 550


def test_a_small_lasting_change_is_told_once_it_is_clear_that_it_is_no_noise():
    at, w = run(S.ChangeWatch, lambda t: clock(t) + ([(100, 600, 107, 611)] if t >= 1 else []))
    assert 1.0 < at <= 1.0 + S.CONFIRM_S + 0.11
    x0, y0, x1, y1 = w.box
    assert x0 <= 100 and y0 <= 600 and x1 >= 107 and y1 >= 611 and x1 < 1000  # the clock is not in it


def test_the_end_of_a_spinner_is_a_change_the_end_of_a_caret_is_not():
    at, _ = run(S.ChangeWatch, lambda t: spinner(t) if t < 2 else [])
    assert 2.0 < at <= 2.0 + S.STOPPED_S + 0.11
    assert run(S.ChangeWatch, lambda t: caret(t) if t < 2 else [])[0] is None


def test_a_slow_fade_is_a_change():
    def feed(w, i):
        v = max(100, 250 - i)
        img = frame()
        ImageDraw.Draw(img).rectangle((200, 200, 800, 600), fill=(v, v, v))
        return w.feed(img, i / 10)
    w = S.ChangeWatch(frame())
    assert any(feed(w, i) for i in range(1, 40))


def test_a_small_region_measures_noise_in_pixels_not_in_cells():
    size = (300, 200)
    assert run(S.ChangeWatch, lambda t: spinner(t, 100, 100), size=size)[0] is None


def test_quiet_with_a_caret_blinking_or_stopped():
    assert run(S.QuietWatch, caret)[0] <= 2.0
    assert run(S.QuietWatch, lambda t: caret(t) if t < 0.5 else [])[0] <= 2.0


@pytest.mark.parametrize("noise", [clock, spinner, lambda t: spinner(t, step=0.3),
                                   lambda t: caret(t) + spinner(t)])
def test_a_clock_with_seconds_and_a_spinner_are_not_quiet(noise):
    at, w = run(S.QuietWatch, noise)
    assert at is None and w.moving(5.0)


def test_quiet_after_loading():
    at, _ = run(S.QuietWatch, lambda t: spinner(t) if t < 2 else [(100, 100, 900, 500)])
    assert 2.9 <= at <= 3.2


def test_a_progress_bar_that_grows_by_thin_slices_is_not_quiet():
    """Every step looks like a caret: a thin bar 18 px high."""
    assert run(S.QuietWatch, lambda t: [(200, 300, 201 + round(t * 20), 318)])[0] is None


def test_a_faint_movement_is_not_quiet():
    def feed(w, i):
        img = frame()
        img.putpixel((500 + i, 300), (247, 247, 247))
        return w.feed(img, i / 10)
    w = S.QuietWatch(frame())
    assert not any([feed(w, i) for i in range(1, 40)])


def test_a_log_that_grows_by_small_lines_is_a_change():
    at, _ = run(S.ChangeWatch, lambda t: [(100, 100 + 14 * k, 180, 109 + 14 * k) for k in range(int(t * 5))], seconds=8)
    assert at is not None
