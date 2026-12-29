"""look="changed" and screenshot(changed=True): only the part that differs from what the model last saw, and the
full picture whenever that is not certain. fake screen: 2732x1536, screenshot 1366x768 (k = 0.5)."""
from __future__ import annotations

import asyncio
import io
import re

import pytest
from PIL import Image, ImageDraw

import desktop_control.server as server
from tests.conftest import FAKE_H, FAKE_W

BOX = (1000, 600, 1199, 699)  # real pixels; 500..600 x 300..350 in the screenshot
FAR = (2600, 1400, 2640, 1430)
DIALOG = {"id": "0x9", "title": "Save?", "app": "kate", "pid": 11, "x": 100, "y": 100, "w": 400, "h": 200,
          "active": False, "hidden": False, "desk": 0}


@pytest.fixture
def screen(fake):
    """fake.boxes: what is drawn; fake.on_click: boxes that the next click brings."""
    fake.boxes, fake.on_click = [], []

    def grab(left, top, width, height):
        img = Image.new("RGB", (FAKE_W, FAKE_H), (40, 40, 40))
        for b in fake.boxes:
            ImageDraw.Draw(img).rectangle(b, fill=(230, 230, 230))
        return img.crop((left, top, left + width, top + height))

    def click(x, y, *a, **k):
        fake.pos = (x, y)
        fake.boxes = fake.boxes + fake.on_click
        fake.on_click = []
    fake.grab, fake.click = grab, click
    return fake


def size(out):
    return Image.open(io.BytesIO(out[1].data)).size


def crop_of(out):
    m = re.search(r"only the changed part \((\d+),(\d+)\)-\((\d+),(\d+)\)", out[0])
    assert m, out[0]
    return tuple(map(int, m.groups()))


def holds(crop, box):
    return crop[0] <= box[0] and crop[1] <= box[1] and crop[2] >= box[2] and crop[3] >= box[3]


def test_only_the_changed_part_in_full_screenshot_coordinates(screen):
    server.screenshot()
    screen.on_click = [BOX]
    out = server.click(10, 10, look="changed")
    crop = crop_of(out)
    assert holds(crop, (500, 300, 600, 350))
    assert size(out) == (crop[2] - crop[0], crop[3] - crop[1]) and size(out)[0] < 400
    server.click(550, 320)
    assert screen.pos == (1100, 640)  # coordinates still are those of the full screenshot


def test_true_and_false_stay_as_they_were(screen):
    server.screenshot()
    screen.on_click = [BOX]
    out = server.click(10, 10, look=True)
    assert size(out) == (1366, 768) and "changed part" not in out[0]
    assert isinstance(server.click(10, 10), str)


def test_a_change_that_no_picture_showed_is_in_the_next_one(screen):
    server.screenshot()
    screen.on_click = [BOX]
    server.click(10, 10)  # no look: the model has not seen BOX
    screen.on_click = [(1300, 600, 1400, 650)]
    assert holds(crop_of(server.click(10, 10, look="changed")), (500, 300, 700, 350))


def test_faint_change_of_one_pixel_is_not_hidden(screen):
    server.screenshot()
    real = screen.grab

    def grab(*a):
        img = real(*a)
        img.putpixel((2000, 1000), (41, 40, 40))
        return img
    screen.grab = grab
    assert holds(crop_of(server.screenshot(changed=True)), (1000, 500, 1000, 500))


def test_changes_far_apart_give_the_full_picture(screen):
    server.screenshot()
    screen.on_click = [(10, 10, 40, 40), FAR]
    out = server.click(10, 10, look="changed")
    assert size(out) == (1366, 768) and "changed part" not in out[0] and "full picture" in out[0]


def test_no_earlier_picture_gives_the_full_one(screen):
    out = server.click(10, 10, look="changed")
    assert size(out) == (1366, 768) and "full picture" in out[0]
    assert "no picture" in server.click(10, 10, look="changed")


def test_new_window_gives_the_full_picture(screen):
    server.screenshot()
    real = screen.click

    def click(*a, **k):
        real(*a, **k)
        screen.boxes = [BOX]
        screen.wins.append(dict(DIALOG))
    screen.click = click
    out = server.click(10, 10, look="changed")
    assert size(out) == (1366, 768) and "full picture" in out[0]


def test_focus_change_gives_the_full_picture_also_when_an_earlier_action_did_it(screen):
    server.screenshot()
    server.focus_window("Терминал")
    screen.on_click = [BOX]
    assert size(server.click(10, 10, look="changed")) == (1366, 768)
    screen.on_click = [(0, 0, 50, 50)]
    crop_of(server.click(10, 10, look="changed"))  # now the model has seen it


def test_another_monitor_gives_the_full_picture(screen):
    half = FAKE_W // 2
    screen.mons = [{"left": 0, "top": 0, "width": FAKE_W, "height": FAKE_H},
                   {"left": 0, "top": 0, "width": half, "height": FAKE_H},
                   {"left": half, "top": 0, "width": half, "height": FAKE_H}]
    server.screenshot(monitor=1)
    out = server.screenshot(monitor=2, changed=True)
    assert "full picture" in out[0]


def test_costly_frames_give_the_full_picture(screen):
    server.screenshot()
    screen.cheap_frames = False
    assert size(server.click(10, 10, look="changed")) == (1366, 768)


def test_marks_need_the_full_picture(screen):
    server.screenshot()
    screen.on_click = [BOX]
    out = server.click(10, 10, look="changed", marks=True)
    assert size(out) == (1366, 768) and '1. push button "Сохранить"' in out[0]


def test_nothing_changed_sends_no_picture(screen):
    server.screenshot()
    out = server.click(10, 10, look="changed")
    assert isinstance(out, str) and "no picture" in out


def test_screenshot_changed(screen):
    server.screenshot()
    assert "no picture" in server.screenshot(changed=True)
    screen.boxes = [BOX]
    assert holds(crop_of(server.screenshot(changed=True)), (500, 300, 600, 350))
    assert isinstance(server.screenshot(changed=True), str)
    for bad in ({"window": "active"}, {"x0": 1, "y0": 1, "x1": 9, "y1": 9}):
        with pytest.raises(server.BackendError, match="changed"):
            server.screenshot(changed=True, **bad)


def test_a_crop_counts_as_seen_only_where_it_was(screen):
    server.screenshot()
    screen.boxes = [BOX, (1300, 600, 1400, 650)]
    server.screenshot(x0=490, y0=290, x1=610, y1=360)  # shows BOX alone
    crop = crop_of(server.screenshot(changed=True))
    assert holds(crop, (650, 300, 700, 325))
    server.screenshot()
    screen.boxes = []
    server.screenshot(x0=490, y0=290, x1=610, y1=360)
    screen.boxes = [BOX]  # back to what the full picture showed, but the crop after it did not
    assert holds(crop_of(server.screenshot(changed=True)), (500, 300, 600, 350))


def test_batch_look_changed(screen):
    server.screenshot()
    screen.on_click = [BOX]
    out = server.batch([{"tool": "click", "x": 10, "y": 10}], look="changed")
    assert holds(crop_of(out), (500, 300, 600, 350))


def test_the_client_can_say_true_changed_and_nothing_else(screen):
    call = server.mcp._tool_manager.call_tool
    asyncio.run(call("screenshot", {}))
    screen.on_click = [BOX]
    assert "changed part" in asyncio.run(call("click", {"x": 1, "y": 1, "look": "changed"}))[0]
    for yes in (True, "true"):
        assert size(asyncio.run(call("click", {"x": 1, "y": 1, "look": yes}))) == (1366, 768)
    with pytest.raises(Exception, match="look"):
        asyncio.run(call("click", {"x": 1, "y": 1, "look": "chnged"}))


def test_a_picture_the_client_did_not_wait_for_was_not_seen(screen):
    async def go():
        task = asyncio.ensure_future(server.mcp._tool_manager.call_tool("screenshot", {}))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(go())
    server._worker.submit(lambda: None).result()
    assert "full picture" in server.screenshot(changed=True)[0]
