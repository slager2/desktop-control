"""Shared fixtures.

Markers:
  live  drives the real desktop (mouse, keyboard, windows). Skipped unless DESKTOP_LIVE=1.
  ocr   needs the OCR model (downloaded on first use). Skipped unless DESKTOP_OCR=1.

The fake backend below lets the server tools run with no display at all. It relies on
`desktop_control.server.set_backend(backend)`; see the docstring of test_server_fake.py.
"""
from __future__ import annotations

import os
import time

import pytest
from PIL import Image

from desktop_control.backends.base import Backend, BackendError


def pytest_collection_modifyitems(config, items):
    live = os.environ.get("DESKTOP_LIVE") == "1"
    ocr = os.environ.get("DESKTOP_OCR") == "1"
    skip_live = pytest.mark.skip(reason="live desktop test: set DESKTOP_LIVE=1")
    skip_ocr = pytest.mark.skip(reason="OCR test: set DESKTOP_OCR=1")
    for item in items:
        if "live" in item.keywords and not live:
            item.add_marker(skip_live)
        if "ocr" in item.keywords and not ocr:
            item.add_marker(skip_ocr)


# A 2732x1536 desktop: with the default 1366 px screenshot width the scale is exactly 0.5.
FAKE_W, FAKE_H = 2732, 1536


class FakeBackend(Backend):
    """Records every call in self.calls as (method, args...) tuples. No display needed.
    Capability flags (doctor_covers_takeover, cursor_is_real, active_is_known) come from Backend;
    tests set them on the instance."""

    name = "fake"

    def __init__(self):
        self.calls: list[tuple] = []
        self.pos = (100, 200)
        self.idle: int | None = None  # what idle_ms() returns
        self.mons: list[dict] | None = None  # monitors() override: [virtual desktop, monitor 1, ...]
        self.focus_sticks = True  # focus() really activates the window (False: the WM refuses)
        self.focus_ok = True  # a11y_focus() confirms the element got keyboard focus
        self.fresh_bounds: dict | None = None  # a11y_act() answer {"ok": False, x, y, w, h} instead of acting
        self.launch_error: str | None = None  # launch() raises BackendError with this text
        self._frames: dict = {}
        self.wins = [
            {"id": "0x1", "title": "Mozilla Firefox", "app": "firefox", "pid": 11, "x": 0, "y": 0,
             "w": 1366, "h": 768, "active": True, "hidden": False, "desk": 0},
            {"id": "0x2", "title": "Терминал", "app": "gnome-terminal", "pid": 12, "x": 1366, "y": 0,
             "w": 1366, "h": 768, "active": False, "hidden": False, "desk": 0},
        ]
        self.items = [
            {"path": "0/1", "role": "push button", "name": "Сохранить", "states": ["enabled"],
             "x": 200, "y": 100, "w": 80, "h": 30, "ref": "/org/a11y/1"},
            {"path": "0/2", "role": "entry", "name": "Поиск", "states": ["editable"],
             "x": 400, "y": 100, "w": 300, "h": 30, "value": "", "ref": "/org/a11y/2"},
        ]

    # screen
    def monitors(self):
        if self.mons:
            return [dict(m) for m in self.mons]
        m = {"left": 0, "top": 0, "width": FAKE_W, "height": FAKE_H}
        return [dict(m), dict(m)]

    def idle_ms(self):
        return self.idle

    def grab(self, left, top, width, height):
        self.calls.append(("grab", left, top, width, height))
        # one shared image per size (the server never draws on a grabbed frame): settle polls stay fast
        img = self._frames.get((width, height))
        if img is None:
            img = self._frames[(width, height)] = Image.new("RGB", (width, height), (40, 40, 40))
        return img

    def cursor(self):
        return self.pos

    # input
    def move(self, x, y):
        self.calls.append(("move", x, y))
        self.pos = (x, y)

    def click(self, x, y, button="left", clicks=1, modifiers=None):
        if button not in ("left", "right", "middle"):
            raise BackendError(f"button: left, right or middle, not {button}")
        self.calls.append(("click", x, y, button, clicks, list(modifiers or [])))
        self.pos = (x, y)

    def button(self, button, down):
        self.calls.append(("button", button, down))

    def scroll(self, x, y, direction, amount):
        self.calls.append(("scroll", x, y, direction, amount))

    def keys(self, combos):
        self.calls.append(("keys", list(combos)))

    def type_text(self, text):
        self.calls.append(("type_text", text))

    # windows
    def windows(self):
        return [dict(w) for w in self.wins]

    def focus(self, window):
        self.calls.append(("focus", window["id"]))
        if self.focus_sticks:
            for w in self.wins:
                w["active"] = w["id"] == window["id"]

    def launch(self, app, accessibility=True):
        self.calls.append(("launch", app, accessibility))
        if self.launch_error:
            raise BackendError(self.launch_error)
        return f"launched {app}"

    # accessibility
    def a11y_tree(self, window, query="", role=""):
        self.calls.append(("a11y_tree", window["id"], query, role))
        items = [dict(i) for i in self.items if (not query or query.casefold() in i["name"].casefold())
                 and (not role or role in i["role"])]
        return {"window": window["title"], "items": items, "total": len(self.items)}

    def a11y_act(self, window, item):
        self.calls.append(("a11y_act", window["id"], item["path"]))
        if self.fresh_bounds is not None:
            return dict(self.fresh_bounds)
        return {"ok": True, "action": "press"}

    def a11y_set_text(self, window, item, text):
        self.calls.append(("a11y_set_text", window["id"], item["path"], text))
        return {"ok": True, "value": text, "match": True}

    def a11y_focus(self, window, item):
        self.calls.append(("a11y_focus", window["id"], item["path"]))
        return {"ok": True} if self.focus_ok else {"ok": False, "error": "focus not confirmed"}

    def a11y_text(self, window):
        return "Привет из фейкового окна"

    def release_all(self):
        self.calls.append(("release_all",))

    def doctor(self):
        return [("fake backend", True, "all present"), ("fake optional", False, "install something")]


class NoA11yBackend(FakeBackend):
    def a11y_tree(self, window, query="", role=""):
        raise BackendError("fake: accessibility tree is not supported")


@pytest.fixture(autouse=True)
def no_real_backend(request, monkeypatch):
    """Unit tests must never auto-detect a real backend: on a CI runner without a display (or on
    macOS without TCC grants) that can hang or touch the screen. Live tests are exempt."""
    if "live" in request.keywords:
        yield
        return
    import desktop_control.server as server

    def refuse():
        raise RuntimeError("unit test tried to use the real desktop backend: use the `fake` fixture")

    monkeypatch.setattr(server, "detect", refuse)
    yield


class FakeClock:
    """Monotonic clock that only moves when slept on (settle polling runs instantly)."""

    def __init__(self):
        self.t = 1000.0

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += max(0.0, s)


@pytest.fixture
def fake(monkeypatch):
    """A FakeBackend injected into the server; sleeps are skipped to keep tests fast. The settle
    loop and wait_for run on a fake clock (fake.clock); only settle sleeps advance it."""
    import desktop_control.server as server

    monkeypatch.setattr(time, "sleep", lambda s: None)
    clock = FakeClock()
    monkeypatch.setattr(server, "_settle_clock", clock.now)
    monkeypatch.setattr(server, "_settle_sleep", clock.sleep)
    monkeypatch.setattr(server, "_wait_clock", clock.now)  # sleeps are skipped: real time must not count either
    b = FakeBackend()
    b.clock = clock
    server.set_backend(b)
    yield b
    server.set_backend(None)
