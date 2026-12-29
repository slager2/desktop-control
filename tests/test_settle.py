"""wait_for_settle (desktop_control/settle.py) with fake frames and a fake clock: no display."""
from __future__ import annotations

import pytest
from PIL import Image, ImageDraw

from desktop_control import settle as S

W, H = 1200, 680  # 10x the small frame: one small pixel = 10x10 real pixels


class Clock:
    def __init__(self):
        self.t = 0.0
        self.slept: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.t += s


def frame(*boxes, base=40, color=230) -> Image.Image:
    img = Image.new("RGB", (W, H), (base, base, base))
    d = ImageDraw.Draw(img)
    for b in boxes:
        d.rectangle(b, fill=(color, color, color))
    return img


class Script:
    """Frame source: returns frames by fake time; `script` is [(from_ms, frame)], last one sticks."""

    def __init__(self, clock: Clock, script):
        self.clock, self.script, self.calls = clock, script, 0

    def __call__(self):
        self.calls += 1
        ms = self.clock.t * 1000
        cur = self.script[0][1]
        for at, f in self.script:
            if ms >= at:
                cur = f
        return cur


def run(script, profile, before=None, noise=None, clock=None):
    clock = clock or Clock()
    src = Script(clock, script)
    before = before if before is not None else script[0][1]
    r = S.wait_for_settle(src, before, profile, noise_frame=noise, clock=clock.now, sleep=clock.sleep)
    return r, clock, src


P = S.Profile(first_ms=180, quiet_ms=70, max_ms=600)


def test_static_screen_reports_no_change_after_first_change_window():
    still = frame()
    r, clock, src = run([(0, still)], P)
    assert r.changed is False and r.settled is True and r.bbox is None
    assert 180 <= r.elapsed_ms <= 210
    assert all(0.015 <= s <= 0.03 for s in clock.slept)  # polls every ~20-25 ms
    assert r.frame is still


def test_change_then_quiet_settles_early_with_bbox():
    a, b = frame(), frame((300, 200, 499, 299))
    r, clock, _ = run([(0, a), (40, b)], P)
    assert r.changed and r.settled
    assert 40 + 70 <= r.elapsed_ms <= 40 + 70 + 30  # first change ~40 ms, then 70 ms of silence
    x0, y0, x1, y1 = r.bbox
    assert x0 <= 300 and y0 <= 200 and x1 >= 499 and y1 >= 299
    assert x1 - x0 < 400 and y1 - y0 < 300  # only the changed cells, not the screen
    assert r.frame is b


def test_animation_never_settles_and_is_capped():
    frames = [(t, frame((t, 100, t + 300, 400))) for t in range(0, 2000, 20)]
    r, _, _ = run(frames, P)
    assert r.changed and r.settled is False
    assert 600 <= r.elapsed_ms <= 630


def test_quiet_compares_with_previous_frame_not_before_frame():
    """The new state differs from the before-frame forever; it is still quiet once it stops moving."""
    a = frame()
    r, _, _ = run([(0, a), (20, frame((0, 0, 600, 600))), (60, frame((0, 0, 700, 600)))], P)
    assert r.settled and r.elapsed_ms < 200


def test_small_change_is_noticed_by_sensitive_threshold():
    a, b = frame(), frame((500, 300, 519, 339))  # a 20x40 px button highlight on 1200x680
    r, _, _ = run([(0, a), (30, b)], P)
    assert r.changed


def test_one_or_two_noisy_cells_do_not_block_quiet():
    """A blinking caret in one cell after the change: phase 2 ignores it."""
    a = frame()
    script = [(0, a)]
    for t in range(20, 2000, 40):
        script.append((t, frame((100, 100, 800, 500), (1000, 600, 1003, 630))))
        script.append((t + 20, frame((100, 100, 800, 500))))
    r, _, _ = run(script, P)
    assert r.changed and r.settled and r.elapsed_ms < 200


def test_background_noise_mask_ignores_cells_changing_before_the_action():
    """A video area that changes all the time is masked: the action's own change settles."""
    def video(t, extra=()):
        c = 50 + (t * 7) % 150
        img = frame(*extra)
        ImageDraw.Draw(img).rectangle((0, 0, 400, 300), fill=(c, c, c))
        return img
    script = [(t, video(t, [(700, 400, 900, 500)] if t >= 40 else [])) for t in range(0, 2000, 20)]
    before, noise = video(-20), video(-40)
    r, _, _ = run(script, P, before=before, noise=noise)
    assert r.changed and r.settled and r.elapsed_ms < 250
    x0, y0, x1, y1 = r.bbox
    assert x0 >= 600 and y0 >= 300  # the video cells are not part of the changed area


def test_video_only_counts_as_no_change():
    def video(t):
        c = 50 + (t * 7) % 150
        img = frame()
        ImageDraw.Draw(img).rectangle((0, 0, 400, 300), fill=(c, c, c))
        return img
    script = [(t, video(t)) for t in range(0, 2000, 20)]
    r, _, _ = run(script, P, before=video(-20), noise=video(-40))
    assert r.changed is False


def test_skip_first_goes_straight_to_quiet():
    still = frame()
    prof = S.Profile(first_ms=180, quiet_ms=50, max_ms=250, skip_first=True)
    r, _, _ = run([(0, still)], prof)
    assert r.settled and 50 <= r.elapsed_ms <= 80 and r.changed is False


def test_max_caps_even_a_late_first_change():
    a = frame()
    prof = S.Profile(first_ms=180, quiet_ms=70, max_ms=200)
    r, _, _ = run([(0, a), (170, frame((0, 0, 500, 500)))], prof)
    assert r.changed and not r.settled and r.elapsed_ms <= 230


def test_frames_of_another_size_count_as_changed():
    r, _, _ = run([(0, frame()), (20, Image.new("RGB", (600, 340)))], P, before=frame())
    assert r.changed


def test_profiles_table():
    assert S.PROFILES["click"] == S.Profile(180, 70, 600)
    assert S.PROFILES["key"] == S.Profile(400, 50, 800)
    assert S.PROFILES["type_text"] == S.Profile(100, 50, 250)
    assert S.PROFILES["scroll"] == S.Profile(120, 75, 550)
    assert S.PROFILES["focus_window"] == S.Profile(250, 80, 800)
    assert S.PROFILES["drag"] == S.Profile(400, 400, 2000)
    b = S.in_batch(S.PROFILES["click"], "click")
    assert b.quiet_ms == 50 and b.max_ms == 250 and b.skip_first
    k = S.in_batch(S.PROFILES["key"], "key")
    assert k.quiet_ms == 50 and k.max_ms == 250 and not k.skip_first


def test_small_frame_is_grayscale_and_tiny():
    s = S.small(Image.new("RGB", (2732, 1536)))
    assert s.mode == "L" and s.width <= 560 and s.height <= 310


def test_a_digit_of_a_label_changing_is_noticed():
    """Measured on Xephyr: a GTK label "count 1" -> "count 2" changes ~55 pixels in an 8x11 box on a
    1920x1080 screen. A 120x68 frame averages that below any threshold; ours must not."""
    import os

    from PIL import ImageFont
    path = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    f = ImageFont.truetype(path, 13) if os.path.exists(path) else ImageFont.load_default()

    def label(t):
        img = Image.new("RGB", (1920, 1080), (246, 245, 244))
        ImageDraw.Draw(img).text((420, 228), t, fill=(46, 52, 54), font=f)
        return img
    a, b = label("count 1"), label("count 2")
    clock = Clock()
    src = Script(clock, [(0, a), (30, b)])
    r = S.wait_for_settle(src, a, P, clock=clock.now, sleep=clock.sleep)
    assert r.changed and r.bbox is not None
    x0, y0, x1, y1 = r.bbox
    assert x1 - x0 <= 128 and y1 - y0 <= 96  # a few 32 px cells around the digit


@pytest.mark.parametrize("size", [11, 12, 13, 14])
@pytest.mark.parametrize("x", [420, 421, 422, 423])
def test_every_label_digit_step_is_noticed(size, x):
    import os

    from PIL import ImageFont
    path = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    if not os.path.exists(path):
        pytest.skip("DejaVuSans not installed")
    f = ImageFont.truetype(path, size)

    def label(t):
        img = Image.new("RGB", (1920, 1080), (246, 245, 244))
        ImageDraw.Draw(img).text((x, 228), t, fill=(46, 52, 54), font=f)
        return S.small(img)
    for i in range(10):
        assert S._Diff(label(f"count {i}"), label(f"count {i + 1}"), None).changed(), (size, x, i)


def _desk(caret=False, text="", x=400, y=230):
    img = Image.new("RGB", (1920, 1080), (255, 255, 255))
    d = ImageDraw.Draw(img)
    if caret:
        d.line((x, y, x, y + 16), fill=(0, 0, 0))
    for i, _ in enumerate(text):
        d.rectangle((x + 2 + i * 9, y + 4, x + 7 + i * 9, y + 14), fill=(30, 30, 30))
    return img


@pytest.mark.parametrize("x", [400, 403, 415, 416])
def test_a_blinking_caret_does_not_mask_the_letters_typed_next_to_it(x):
    before, noise = _desk(True, x=x), _desk(False, x=x)
    assert S.noise_mask(S.small(before), S.small(noise)) is None
    clock = [0.0]
    r = S.wait_for_settle(lambda: _desk(True, "ab", x=x), before, S.PROFILES["type_text"], noise_frame=noise,
                          clock=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s))
    assert r.changed


def test_a_spinner_is_still_masked():
    a, b = _desk(), _desk()
    ImageDraw.Draw(a).ellipse((400, 230, 430, 260), fill=(0, 0, 0))
    assert S.noise_mask(S.small(a), S.small(b)) is not None
