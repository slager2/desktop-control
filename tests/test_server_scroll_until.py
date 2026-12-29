"""scroll(until=...): turn, look, stop at the text. The fake window shows a drawn page at an offset; a red
rectangle 100x20 is "the text", which the fake OCR reads only when it is whole."""
from __future__ import annotations

import threading

import pytest
from PIL import Image
from test_settle_shift import page

import desktop_control.server as server
from desktop_control import ocr as OCR

VIEW_W, VIEW_H = 800, 600  # the only window; the pane is below a header of 60
LONG = page(6000)


@pytest.fixture
def paged(fake, monkeypatch):
    monkeypatch.setattr(server.time, "sleep", fake.clock.sleep)
    monkeypatch.setattr(OCR, "available", lambda: True)
    fake.mons = [{"left": 0, "top": 0, "width": VIEW_W, "height": VIEW_H}] * 2
    fake.wins = [dict(fake.wins[0], w=VIEW_W, h=VIEW_H)]
    fake.items, fake.at, fake.notch, fake.page, fake.looked = [], 0, 100, LONG.copy(), []
    fake.header = Image.new("RGB", (VIEW_W, 60), "navy")

    def grab(left, top, w, h):
        img = Image.new("RGB", (VIEW_W, VIEW_H), "white")
        img.paste(fake.page.crop((0, fake.at, VIEW_W, fake.at + VIEW_H - 60)), (0, 60))
        img.paste(fake.header, (0, 0))
        return img.crop((left, top, left + w, top + h))

    def scroll(x, y, direction, n):
        fake.calls.append(("scroll", x, y, direction, n))
        end = fake.page.height - (VIEW_H - 60)
        fake.at = max(0, min(end, fake.at + fake.notch * n * (1 if direction == "down" else -1)))

    def read(img):
        fake.looked.append(img.size)
        r, g, b = img.split()
        red = Image.composite(r, Image.new("L", img.size), g.point(lambda v: 255 if v < 10 else 0)).point(lambda v: 255 if v > 240 else 0)
        box = red.getbbox()
        if not box or (box[2] - box[0], box[3] - box[1]) != (100, 20):
            return []
        return [{"text": "Chapter 9", "score": 0.9, "x": box[0], "y": box[1], "w": 100, "h": 20}]
    fake.grab, fake.scroll = grab, scroll
    monkeypatch.setattr(OCR, "read", read)
    return fake


def text_at(fake, y):
    fake.page.paste((255, 0, 0), (200, y, 300, y + 20))


def turns(fake):
    return [c for c in fake.calls if c[0] == "scroll"]


@pytest.mark.parametrize("y", [700, 1555, 2003, 3333, 5970])
def test_finds_the_text_wherever_it_is_and_numbers_it(paged, y):
    text_at(paged, y)
    out = server.scroll(400, 300, until="Chapter 9")
    assert out.startswith('found "Chapter 9" after scrolling down×') and '1. text (OCR) "Chapter 9"' in out
    server.ui_click(1)
    click = [c for c in paged.calls if c[0] == "click"][-1]
    assert click[1:3] == (250, y - paged.at + 60 + 10)


@pytest.mark.parametrize("notch", [15, 53, 120, 300, 470])
def test_never_jumps_over_it_whatever_a_notch_is(paged, notch):
    paged.notch = notch
    text_at(paged, 2010)
    assert server.scroll(400, 300, amount=200, until="Chapter 9").startswith("found")


def test_steps_grow_so_that_looks_stay_few(paged):
    paged.notch = 50
    text_at(paged, 5000)
    server.scroll(400, 300, until="Chapter 9")
    assert len(turns(paged)) <= 5000 / 540 * 1.6 + 3


def test_a_notch_longer_than_the_pane_is_said(paged):
    paged.notch = 900
    out = server.scroll(400, 300, until="Chapter 9")
    assert out.startswith('"Chapter 9" not found: reached the end') and "may have been passed" in out


def test_what_stands_around_the_pane_does_not_make_a_jump_an_end(paged):
    """Only the right 300 px scroll, by more than the pane at a time; the rest of the window never moves."""
    paged.notch, side, real = 900, LONG.crop((0, 1000, 500, 1540)), paged.grab

    def grab(left, top, w, h):
        img = real(0, 0, VIEW_W, VIEW_H)
        img.paste(side, (0, 60))
        return img.crop((left, top, left + w, top + h))
    paged.grab = grab
    out = server.scroll(700, 300, until="Chapter 9")
    assert "reached the end" in out and "may have been passed" in out and paged.at == 6000 - 540


def test_a_clock_and_a_caret_do_not_hide_the_end(paged):
    real, n = paged.grab, [0]

    def grab(left, top, w, h):
        n[0] += 1
        img = real(0, 0, VIEW_W, VIEW_H)
        img.paste("white", (700, 20, 703 + n[0] % 40, 32))
        return img.crop((left, top, left + w, top + h))
    paged.grab = grab
    out = server.scroll(400, 300, until="Chapter 9")
    assert "reached the end" in out and "passed" not in out


def test_a_row_that_lights_up_under_the_pointer_is_no_scrolling(paged):
    """GTK lists: at the end the page stays, but another row is lit."""
    real = paged.grab

    def grab(left, top, w, h):
        img = real(0, 0, VIEW_W, VIEW_H)
        row = 280 + 24 * (len(turns(paged)) % 2)
        img.paste(Image.eval(img.crop((0, row, VIEW_W, row + 24)), lambda v: v * 3 // 4), (0, row))
        return img.crop((left, top, left + w, top + h))
    paged.grab = grab
    out = server.scroll(400, 300, until="Chapter 9")
    assert "reached the end" in out and "passed" not in out and max(c[4] for c in turns(paged)) <= 5


def test_braces_in_the_text(paged):
    assert '"{x} {way' in server.scroll(400, 300, amount=2, until="{x} {way")


def test_one_wild_jump_is_taken_back(paged):
    """An app that speeds the wheel up: ten notches go further than ten times one."""
    text_at(paged, 1500)
    real = paged.scroll

    def fast(x, y, direction, n):
        paged.notch = 100 if n < 3 else 400
        real(x, y, direction, n)
    paged.scroll = fast
    out = server.scroll(400, 300, until="Chapter 9")
    assert out.startswith("found") and "passed" not in out and "up" in [c[3] for c in turns(paged)]


def test_already_there_scrolls_nothing(paged):
    text_at(paged, 200)
    out = server.scroll(400, 300, until="Chapter 9")
    assert "already on the screen" in out and "1. text (OCR)" in out and not turns(paged)


def test_reaches_the_end(paged):
    out = server.scroll(400, 300, until="Chapter 9")
    assert out.startswith('"Chapter 9" not found: reached the end after scrolling down×') and "passed" not in out
    assert paged.at == 6000 - 540
    with pytest.raises(server.BackendError, match="stale"):
        server.ui_click(1)


def test_the_end_is_not_a_page_that_loads_more(paged):
    paged.page = LONG.crop((0, 0, VIEW_W, 2000))
    more = LONG.copy()
    more.paste((255, 0, 0), (200, 3000, 300, 3020))
    real, seen = paged.grab, []

    def grab(*a):
        if paged.at >= 2000 - 540 and paged.page.height == 2000:
            seen.append(paged.clock.now())
            if seen[-1] - seen[0] > 0.6:
                paged.page = more
        return real(*a)
    paged.grab = grab
    assert server.scroll(400, 300, until="Chapter 9").startswith("found")


def test_nothing_scrolls_here(paged):
    paged.scroll = lambda *a: paged.calls.append(("scroll", *a))
    out = server.scroll(400, 300, until="Chapter 9")
    assert "found: nothing scrolls down there" in out


def test_stops_at_the_amount(paged):
    out = server.scroll(400, 300, amount=7, until="Chapter 9")
    assert out.startswith('"Chapter 9" not found: stopped at the amount after scrolling down×7')
    assert sum(c[4] for c in turns(paged)) == 7


def test_stops_after_the_time(paged, monkeypatch):
    real = OCR.read

    def slow(img):
        paged.clock.t += 8
        return real(img)
    monkeypatch.setattr(OCR, "read", slow)
    out = server.scroll(400, 300, until="Chapter 9")
    assert "stopped after 30 s" in out and "×" in out


def test_up(paged):
    text_at(paged, 1000)
    paged.at = 5000
    assert server.scroll(400, 300, "up", until="Chapter 9").startswith('found "Chapter 9" after scrolling up×')


def test_sideways(paged):
    wide = LONG.crop((0, 0, VIEW_W, 5000)).transpose(Image.Transpose.TRANSPOSE)
    wide.paste((255, 0, 0), (3001, 200, 3101, 220))

    def grab(left, top, w, h):
        img = wide.crop((paged.at, 0, paged.at + VIEW_W, VIEW_H))
        return img.crop((left, top, left + w, top + h))

    def scroll(x, y, direction, n):
        paged.at = max(0, min(5000 - VIEW_W, paged.at + 100 * n * (1 if direction == "right" else -1)))
    paged.grab, paged.scroll = grab, scroll
    assert server.scroll(400, 300, "right", until="Chapter 9").startswith('found "Chapter 9" after scrolling right×')


def test_found_in_the_tree_without_ocr(paged, monkeypatch):
    monkeypatch.setattr(OCR, "available", lambda: False)
    button = {"path": "0/5", "role": "link", "name": "Chapter 9", "states": [], "x": 300, "y": 0, "w": 90, "h": 20, "ref": "/r/5"}

    def tree(window, query="", role=""):
        items = [dict(button, y=2500 - paged.at + 60)]  # some apps list what is out of view too
        return {"window": window["title"], "items": items, "total": 1}
    paged.a11y_tree = tree
    out = server.scroll(400, 300, until="Chapter 9")
    assert out.startswith("found") and '1. link "Chapter 9"' in out
    assert 0 < 2500 - paged.at < 540
    server.ui_click(1)
    assert ("a11y_act", "0x1", "0/5") in paged.calls


def test_no_way_to_look_scrolls_nothing(paged, monkeypatch):
    monkeypatch.setattr(OCR, "available", lambda: False)

    def broken(*a, **k):
        raise server.BackendError("no tree")
    paged.a11y_tree = broken
    with pytest.raises(server.BackendError, match="OCR is not installed"):
        server.scroll(400, 300, until="Chapter 9")
    assert not turns(paged)


def test_tree_alone_is_said_in_the_no(paged, monkeypatch):
    monkeypatch.setattr(OCR, "available", lambda: False)
    assert "only the accessibility tree" in server.scroll(400, 300, until="Chapter 9")


def test_takeover_and_cancel_say_how_far_it_got(paged, monkeypatch):
    real, n = paged.scroll, []

    def scroll(*a):
        real(*a)
        n.append(a)
        if len(n) == 2:
            hooks[0]()
    paged.scroll = scroll
    flag = threading.Event()
    monkeypatch.setattr(server, "_cancel", flag)
    hooks = [flag.set]
    with pytest.raises(server.Cancelled, match="scrolling down×"):
        server.scroll(400, 300, until="Chapter 9")
    assert len(n) == 2
    flag.clear()
    n.clear()
    hooks[0] = lambda: monkeypatch.setattr(server, "guard", lambda *a, **k: server.taken_over())
    with pytest.raises(server.BackendError, match="Paused.*scrolling down×"):
        server.scroll(400, 300, until="Chapter 9")
    assert len(n) == 2


def test_validation(paged):
    for args, why in (({"until": "x", "marks": True}, "marks"), ({"until": "  "}, "until")):
        with pytest.raises(server.BackendError, match=why):
            server.scroll(400, 300, **args)
        with pytest.raises(server.BackendError, match=why):
            server.batch([{"tool": "key", "combo": "Tab"}, {"tool": "scroll", "x": 1, "y": 1, **args}])
    paged.cheap_frames = False
    with pytest.raises(server.BackendError, match="not possible on this system"):
        server.scroll(400, 300, until="x")
    assert not turns(paged)


def test_batch(paged):
    text_at(paged, 3000)
    out = server.batch([{"tool": "scroll", "x": 400, "y": 300, "until": "Chapter 9"},
                        {"tool": "ui_click", "query": "Chapter 9", "ocr": True}], look=False)
    assert '1. found "Chapter 9"' in out and '2. clicked on text "Chapter 9"' in out
    out = server.batch([{"tool": "scroll", "x": 400, "y": 300, "until": "Chapter 9", "direction": "down", "amount": 3},
                        {"tool": "key", "combo": "Tab"}], look=False)
    paged.at = 4000
    out = server.batch([{"tool": "scroll", "x": 400, "y": 300, "until": "Chapter 9"}, {"tool": "key", "combo": "Tab"}], look=False)
    assert "ERROR in scroll" in out and "reached the end" in out and "pressed" not in out


def test_look_and_a_plain_scroll(paged):
    text_at(paged, 1500)
    out = server.scroll(400, 300, until="Chapter 9", look=True)
    assert isinstance(out, list) and "1. text (OCR)" in out[0]
    paged.calls.clear()
    assert server.scroll(400, 300).startswith("scrolled down×5 at 400,300")
    server.scroll(400, 300, amount=99)
    assert [c[4] for c in turns(paged)] == [5, 30]


def test_a_tree_that_follows_late_is_waited_for(paged, monkeypatch):
    """Chrome: the picture has scrolled, the tree still tells the old places for a while."""
    monkeypatch.setattr(OCR, "available", lambda: False)
    link = {"path": "0/5", "role": "link", "name": "Chapter 9", "states": [], "x": 300, "y": 0, "w": 90, "h": 20}
    other = dict(link, path="0/6", name="Other")
    seen = [(0.0, 0)]  # (when, offset)

    def tree(window, query="", role=""):
        now = paged.clock.now()
        if paged.at != seen[-1][1]:
            seen.append((now, paged.at))
        at = next(a for t, a in reversed(seen) if a == 0 or now - t >= 0.4)
        items = [dict(i, y=y - at + 60) for i, y in ((link, 2500), (other, at + 100)) if query in i["name"] and 0 < y - at < 540]
        items = [dict(i, y=i["y"] - at % 7) for i in items]
        return {"window": "", "items": items, "total": len(items)}
    paged.a11y_tree = tree
    out = server.scroll(400, 300, until="Chapter 9")
    assert out.startswith("found") and 0 < 2500 - paged.at < 540
    assert server._state["tree"]["items"][0]["y"] == 2500 - paged.at + 60 - paged.at % 7


def test_after_a_turn_only_the_new_strip_is_read(paged):
    server.scroll(400, 300, until="Chapter 9", amount=1)
    assert [h for _, h in paged.looked] == [VIEW_H, 100 + server.SCROLL_KEEP]


def test_going_up_the_new_strip_is_at_the_top(paged):
    paged.at = 3000
    text_at(paged, 2930)
    assert server.scroll(400, 300, "up", until="Chapter 9").startswith("found") and paged.looked[1][1] == 100 + server.SCROLL_KEEP


def test_a_text_that_loads_late_in_the_old_part_is_read_too(paged):
    real = paged.scroll

    def scroll(*a):
        real(*a)
        text_at(paged, 300)  # was on the screen all the time, empty
    paged.scroll = scroll
    assert server.scroll(400, 300, until="Chapter 9").startswith('found "Chapter 9" after scrolling down×1 ')


def test_a_scrollbar_that_moves_does_not_make_it_read_all(paged):
    real = paged.grab

    def grab(left, top, w, h):
        img = real(0, 0, VIEW_W, VIEW_H)
        img.paste("gray", (788, 60 + paged.at // 11, 800, 100 + paged.at // 11))
        return img.crop((left, top, left + w, top + h))
    paged.grab = grab
    server.scroll(400, 300, until="Chapter 9", amount=1)
    assert paged.looked[1][1] == 100 + server.SCROLL_KEEP


def test_a_tree_that_follows_in_pieces_is_waited_for(paged, monkeypatch):
    """Without OCR: the first change in the tree is not yet the whole new page."""
    monkeypatch.setattr(OCR, "available", lambda: False)
    late = {"at": 0, "polls": 0}

    def tree(w, query="", role=""):
        if paged.at != late["at"]:
            late["polls"] += 1
            if late["polls"] >= 4:
                late["at"], late["polls"] = paged.at, 0
        rows = [{"path": [n], "x": 200, "y": 60 + n * 100 - late["at"], "w": 100, "h": 20, "role": "label",
                 "name": "Chapter 9" if n == 20 else f"row {n}"} for n in range(60)]
        rows.append({"path": [99], "x": 0, "y": 0, "w": 9, "h": 9, "role": "label", "name": f"bar {late['polls'] > 0}"})
        if late["polls"]:
            rows[-1]["x"] = 1  # one piece has moved already
        items = [r for r in rows if 60 <= r["y"] <= VIEW_H - 20 or r["path"] == [99]]
        return {"window": "", "items": [r for r in items if query in r["name"]], "total": len(items)}
    paged.a11y_tree = tree
    out = server.scroll(400, 300, until="Chapter 9")
    assert out.startswith("found"), out
