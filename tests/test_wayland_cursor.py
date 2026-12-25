"""Real pointer position on KDE (kdotool) and the check after every move. All mocked."""
from __future__ import annotations

import pytest
from test_wayland import make, no_real_processes  # noqa: F401  (autouse fixture)

from desktop_control.backends import wayland as wl
from desktop_control.backends.base import BackendError

ROOT = [{"left": 0, "top": 0, "width": 1920, "height": 1080}] * 2


class Clock:
    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.t += s


def kde(monkeypatch, pointer, tools=("dotool", "kdotool")):
    """pointer: callable returning the kdotool --shell output (or raising)."""
    b = make(monkeypatch, "kde")
    b._mon_cache = (float("inf"), ROOT)
    clock = Clock()
    monkeypatch.setattr(wl.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(wl.time, "sleep", clock.sleep)
    monkeypatch.setattr(b, "_has", lambda tool: tool in tools)
    sent = []
    monkeypatch.setattr(b, "_dotool", lambda *lines: sent.extend(lines))

    def run(*cmd, **k):
        if cmd[:2] == ("kdotool", "getmouselocation"):
            return pointer().encode()
        raise BackendError(f"unexpected {cmd}")
    monkeypatch.setattr(b, "_run", run)
    return b, sent, clock


def test_parse_kdotool_mouse():
    assert wl.parse_kdotool_mouse("X=829\nY=180\nSCREEN=0\nWINDOW={abc}\n") == (829, 180)
    assert wl.parse_kdotool_mouse("X=12.7\nY=3\n") == (12, 3)
    with pytest.raises(ValueError):
        wl.parse_kdotool_mouse("nonsense")


def test_kde_cursor_is_real_when_kdotool_answers(monkeypatch):
    b, _, _ = kde(monkeypatch, lambda: "X=100\nY=200\n")
    assert b.cursor_is_real is True
    assert b.cursor() == (100, 200)


def test_kde_cursor_not_real_without_kdotool_or_when_probe_fails(monkeypatch):
    b, _, _ = kde(monkeypatch, lambda: "X=1\nY=1\n", tools=("dotool",))
    assert b.cursor_is_real is False
    b2, _, _ = kde(monkeypatch, lambda: "garbage")
    assert b2.cursor_is_real is False


def test_move_verified_within_tolerance(monkeypatch):
    b, sent, _ = kde(monkeypatch, lambda: "X=961\nY=538\n")
    b.move(960, 540)  # 1 px and 2 px off: fine
    assert sent == ["mouseto 0.500000 0.500000"]


def test_move_waits_for_the_pointer_to_arrive(monkeypatch):
    answers = iter(["X=0\nY=0\n", "X=0\nY=0\n", "X=0\nY=0\n", "X=960\nY=540\n"])
    b, sent, clock = kde(monkeypatch, lambda: next(answers, "X=960\nY=540\n"))
    assert b.cursor_is_real  # probe consumed the first answer
    b.move(960, 540)
    assert clock.t <= 0.2


def test_click_never_happens_when_the_pointer_missed(monkeypatch):
    b, sent, clock = kde(monkeypatch, lambda: "X=0\nY=0\n")  # the ydotool symptom: stuck at 0,0
    with pytest.raises(BackendError, match="cursor did not reach"):
        b.click(960, 540)
    assert not any(ln.startswith("click") for ln in sent)
    assert 0.2 <= clock.t < 0.5  # gave it ~200 ms, not forever


def test_scroll_never_happens_when_the_pointer_missed(monkeypatch):
    b, sent, _ = kde(monkeypatch, lambda: "X=5\nY=5\n")
    with pytest.raises(BackendError):
        b.scroll(960, 540, "down", 1)
    assert not any("wheel" in ln for ln in sent)


def test_unreadable_pointer_after_move_is_an_error_not_a_guess(monkeypatch):
    state = {"n": 0}

    def pointer():
        state["n"] += 1
        if state["n"] > 1:
            raise BackendError("kdotool: KWin script failed")
        return "X=1\nY=1\n"
    b, sent, _ = kde(monkeypatch, pointer)
    assert b.cursor_is_real
    with pytest.raises(BackendError):
        b.click(100, 100)
    assert not any(ln.startswith("click") for ln in sent)
