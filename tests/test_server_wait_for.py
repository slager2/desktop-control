"""wait_for: poll the accessibility tree (and OCR for text) until an element appears."""
from __future__ import annotations

import pytest

import desktop_control.server as server
from desktop_control import ocr as OCR


def appear_after(fake, n, item):
    """The tree shows `item` from the n-th a11y_tree call on."""
    real = fake.a11y_tree
    count = {"n": 0}

    def tree(window, query="", role=""):
        count["n"] += 1
        if count["n"] >= n and item not in fake.items:
            fake.items.append(item)
        return real(window, query, role)
    fake.a11y_tree = tree
    return count


OK = {"path": "0/9", "role": "push button", "name": "Готово", "states": [], "x": 600, "y": 400, "w": 100,
      "h": 40, "ref": "/org/a11y/9"}


def test_found_at_once_is_numbered_for_ui_click(fake):
    out = server.wait_for("Сохранить")
    assert '1. push button "Сохранить"' in out
    server.ui_click(1)
    assert ("a11y_act", "0x1", "0/1") in fake.calls


def test_waits_until_the_element_appears(fake):
    count = appear_after(fake, 4, OK)
    out = server.wait_for("Готово", role="push button", timeout=5)
    assert '1. push button "Готово"' in out and count["n"] == 4
    assert "@325,210" in out  # center in screenshot coordinates (k = 0.5)


def test_a_loaded_machine_does_not_eat_the_timeout(fake, monkeypatch):
    """The fixture skips sleeps, so wait_for must count time on the fixture's clock too: here every
    look at the real clock is 10 s later than the last one (loading the OCR model on a busy CI runner)."""
    real = {"t": 0.0}

    def busy():
        real["t"] += 10
        return real["t"]
    monkeypatch.setattr(server.time, "monotonic", busy)
    count = appear_after(fake, 4, OK)
    assert '1. push button "Готово"' in server.wait_for("Готово", role="push button", timeout=5)
    assert count["n"] == 4


def test_slow_looks_count_towards_the_timeout(fake, monkeypatch):
    """The other way round: time spent looking (not only sleeping) is part of the timeout."""
    monkeypatch.setattr(OCR, "available", lambda: False)
    real, count = fake.a11y_tree, {"n": 0}

    def slow(window, query="", role=""):
        count["n"] += 1
        fake.clock.t += 2
        return real(window, query, role)
    fake.a11y_tree = slow
    assert "not found within 5 s" in server.wait_for("Нет такого", timeout=5)
    assert count["n"] == 3


def test_times_out_with_a_readable_reply(fake):
    out = server.wait_for("Нет такого", timeout=2)
    assert "not found" in out and "2" in out
    with pytest.raises(Exception, match="stale"):
        server.ui_click(1)


def test_timeout_bounds(fake):
    for bad in (-1, 30.5, True, "5"):
        with pytest.raises(Exception, match="timeout"):
            server.wait_for("x", timeout=bad)
    with pytest.raises(Exception, match="text or role"):
        server.wait_for()
    assert "not found" in server.wait_for("x", timeout=0)


def test_role_only(fake):
    out = server.wait_for(role="entry", timeout=1)
    assert '1. entry "Поиск"' in out


def test_region_filters_tree_matches(fake):
    fake.items.append(dict(OK, name="Сохранить", path="0/7", ref="/r/7", x=2000, y=1000))
    out = server.wait_for("Сохранить", x0=900, y0=400, x1=1300, y1=700)  # around real 2000,1000
    assert "found 1" in out or out.count("Сохранить") == 1
    assert "@1025,510" in out


def test_ocr_fallback_when_tree_has_no_match(fake, monkeypatch):
    monkeypatch.setattr(OCR, "available", lambda: True)
    calls = {"n": 0}

    def read(img):
        calls["n"] += 1
        return [{"text": "Loading done", "score": 0.9, "x": 40, "y": 20, "w": 120, "h": 20}] if calls["n"] >= 2 else []
    monkeypatch.setattr(OCR, "read", read)
    out = server.wait_for("done", timeout=5)
    assert 'text (OCR) "Loading done"' in out and calls["n"] == 2
    server.ui_click(1)
    assert [c for c in fake.calls if c[0] == "click"][-1][1:3] == (100, 30)  # center of the OCR box


def test_no_ocr_for_role_only(fake, monkeypatch):
    monkeypatch.setattr(OCR, "available", lambda: True)
    monkeypatch.setattr(OCR, "read", lambda img: pytest.fail("OCR used for a role-only wait"))
    assert "not found" in server.wait_for(role="slider", timeout=0.5)


def test_tree_errors_fall_back_to_ocr_or_keep_waiting(fake, monkeypatch):
    def broken(*a, **kw):
        raise server.BackendError("no tree")
    fake.a11y_tree = broken
    monkeypatch.setattr(OCR, "available", lambda: False)
    out = server.wait_for("x", timeout=0.5)
    assert "not found" in out and "no tree" in out


def test_stops_on_human_takeover(fake):
    server.wait_for("Сохранить")  # starts the task
    fake.idle = 0  # the human just touched the mouse
    server._state["t_act"] -= 5
    with pytest.raises(Exception, match="Paused"):
        server.wait_for("Нет такого", timeout=5)


def test_stops_on_cancel(fake, monkeypatch):
    import threading
    flag = threading.Event()
    flag.set()
    monkeypatch.setattr(server, "_cancel", flag)
    with pytest.raises(server.Cancelled):
        server.wait_for("Нет такого", timeout=5)
