"""settle.shift: how far the content of a scrolled pane moved between two frames."""
from __future__ import annotations

import random

import pytest
from PIL import Image, ImageDraw

from desktop_control import settle as S

W, H = 800, 600


def page(height=5000, seed=1, width=W):
    rnd, img = random.Random(seed), Image.new("RGB", (width, height), "white")
    d = ImageDraw.Draw(img)
    for y in range(10, height - 20, 24):
        x = 10
        while x < width - 60:
            n = rnd.randrange(10, 60)
            d.rectangle((x, y + rnd.randrange(4), x + n, y + 12), fill=(rnd.randrange(120),) * 3)
            x += n + rnd.randrange(5, 30)
    return img


PAGE = page()


def at(y, img=PAGE):
    return img.crop((0, y, W, y + H))


@pytest.mark.parametrize("d", [1, 53, 120, 400, 520])
def test_measures_the_way(d):
    way, common = S.shift(at(300), at(300 + d))
    assert way == d and H - d - 40 <= common <= H - d


def test_not_moved_and_jumped_too_far():
    assert S.shift(at(300), at(300))[0] == 0
    assert S.shift(at(300), at(300 + 900)) is None


def test_the_other_way_is_not_taken_for_this_one():
    assert S.shift(at(300), at(200)) is None


def test_scrollbar_header_and_a_moving_picture_do_not_spoil_it():
    def shot(y, n):
        img = at(y).copy()
        d = ImageDraw.Draw(img)
        d.rectangle((785, 0, 800, H), fill="silver")
        d.rectangle((786, y // 10, 799, y // 10 + 70), fill="gray")
        d.rectangle((0, 0, W, 50), fill="navy")
        d.rectangle((100, 200, 300, 300), fill=(n * 90, 40, 40))
        return img
    assert S.shift(shot(300, 1), shot(420, 2))[0] == 120


def test_equal_rows_tell_nothing():
    img = Image.new("RGB", (W, 2000), "white")
    for y in range(0, 2000, 20):
        ImageDraw.Draw(img).rectangle((10, y, 300, y + 8), fill="black")
    assert S.shift(at(100, img), at(160, img)) is None


def test_sideways():
    wide = PAGE.crop((0, 0, W, 4000)).transpose(Image.Transpose.TRANSPOSE)
    a, b = wide.crop((100, 0, 100 + W, H)), wide.crop((250, 0, 250 + W, H))
    assert S.shift(a, b, sideways=True)[0] == 150
