"""GTK 4 reports DESKTOP_COORDS as (0, 0) and only WINDOW_COORDS are right (relative to the window
content, without the CSD shadow). The helper then adds the content origin the backend passes in
ATSPI_CONTENT (X window geometry minus _GTK_FRAME_EXTENTS)."""
import importlib.util
import sys
import types
from pathlib import Path

import pytest

ATSPI = Path(__file__).resolve().parents[1] / "desktop_control" / "atspi.py"


class _Const(types.ModuleType):
    def __getattr__(self, name):
        return name


@pytest.fixture
def atspi(monkeypatch):
    fake = _Const("pyatspi")
    fake.apps = []
    fake.Registry = types.SimpleNamespace(getDesktop=lambda i: fake.apps)
    monkeypatch.setitem(sys.modules, "pyatspi", fake)
    spec = importlib.util.spec_from_file_location("atspi_coords_under_test", ATSPI)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.delenv("ATSPI_GEOM", raising=False)
    monkeypatch.delenv("ATSPI_CONTENT", raising=False)
    return mod


class State:
    def __init__(self, *s):
        self.s = set(s)

    def contains(self, x):
        return x in self.s


class N:
    def __init__(self, name, role, desk, win, children=(), toolkit=("gtk", "3.24")):
        self.name, self.role, self.children = name, role, list(children)
        self.ext = {"DESKTOP_COORDS": desk, "WINDOW_COORDS": win}
        self._state = State("STATE_SHOWING", "STATE_SENSITIVE", "STATE_ACTIVE")
        self.toolkit = toolkit

    def getState(self):
        return self._state

    def getRoleName(self):
        return self.role

    @property
    def childCount(self):
        return len(self.children)

    def getChildAtIndex(self, i):
        return self.children[i]

    def queryComponent(self):
        def get(c):
            x, y, w, h = self.ext[c]
            return types.SimpleNamespace(x=x, y=y, width=w, height=h)
        return types.SimpleNamespace(getExtents=get)

    def queryAction(self):
        return types.SimpleNamespace(nActions=0)

    def getApplication(self):
        name, ver = self.toolkit
        return types.SimpleNamespace(get_toolkit_name=lambda: name, get_toolkit_version=lambda: ver)


def tree(atspi, monkeypatch, capsys, win, geom, content):
    import json
    monkeypatch.setattr(atspi, "frame", lambda pid, title: win)
    monkeypatch.setenv("ATSPI_GEOM", geom)
    monkeypatch.setenv("ATSPI_CONTENT", content)
    monkeypatch.setattr(sys, "argv", ["atspi.py", "tree", "1", "w"])
    atspi.main()
    return {i["name"]: (i["x"], i["y"], i["w"], i["h"]) for i in json.loads(capsys.readouterr().out)["items"]}


def test_gtk4_window_coords_plus_content_origin(atspi, monkeypatch, capsys):
    btn = N("Закрыть", "push button", (0, 0, 30, 30), (389, 15, 30, 30), toolkit=("GTK", "4.14.5"))
    win = N("w", "frame", (0, 0, 420, 316), (0, 0, 420, 316), [btn], toolkit=("GTK", "4.14.5"))
    # X window 448x345 at (473,136) with _GTK_FRAME_EXTENTS 14,14,12,17 -> content (487,148) 420x316
    got = tree(atspi, monkeypatch, capsys, win, "473,136,448,345", "487,148,420,316")
    assert got["Закрыть"] == (487 + 389, 148 + 15, 30, 30)


def test_frame_with_equal_desktop_and_window_coords_is_window_relative(atspi, monkeypatch, capsys):
    btn = N("OK", "push button", (5, 6, 10, 10), (5, 6, 10, 10), toolkit=("other", "1"))
    win = N("w", "frame", (0, 0, 300, 200), (0, 0, 300, 200), [btn], toolkit=("other", "1"))
    assert tree(atspi, monkeypatch, capsys, win, "100,50,300,200", "100,50,300,200")["OK"] == (105, 56, 10, 10)


def test_gtk3_and_chromium_keep_desktop_coords(atspi, monkeypatch, capsys):
    btn = N("OK", "push button", (60, 80, 10, 10), (10, 30, 10, 10))
    win = N("w", "frame", (50, 50, 300, 200), (0, -32, 300, 200), [btn])
    assert tree(atspi, monkeypatch, capsys, win, "50,82,300,168", "50,82,300,168")["OK"] == (60, 80, 10, 10)
    # A Chromium window at the desktop origin: desktop == window coords, but adding (0,0) is harmless
    cbtn = N("Tab", "push button", (99, 25, 50, 20), (0, 0, 50, 20), toolkit=("Chromium", "1.0"))
    cwin = N("c", "frame", (0, 0, 1596, 898), (0, 0, 1596, 898), [cbtn], toolkit=("Chromium", "1.0"))
    assert tree(atspi, monkeypatch, capsys, cwin, "0,0,1920,1080", "0,0,1920,1080")["Tab"] == (99, 25, 50, 20)


def test_geom_score_for_window_relative_frame_uses_size(atspi, monkeypatch):
    a = N("A", "frame", (0, 0, 420, 316), (0, 0, 420, 316), toolkit=("GTK", "4.14.5"))
    b = N("B", "frame", (0, 0, 600, 400), (0, 0, 600, 400), toolkit=("GTK", "4.14.5"))

    class App(list):
        def get_process_id(self):
            return 7
    sys.modules["pyatspi"].apps = [App([b, a])]
    monkeypatch.setenv("ATSPI_GEOM", "473,136,448,345")
    monkeypatch.setenv("ATSPI_CONTENT", "487,148,420,316")
    assert atspi.frame(7, "nomatch") is a


def test_zero_size_frame_is_not_taken_for_window_relative(atspi, monkeypatch, capsys):
    # Qt (Telegram Desktop) reports (0,0,0,0) for the frame in both coordinate systems.
    btn = N("OK", "push button", (300, 400, 10, 10), (25, 35, 10, 10), toolkit=("Qt", "6.12.1"))
    win = N("q", "frame", (0, 0, 0, 0), (0, 0, 0, 0), [btn], toolkit=("Qt", "6.12.1"))
    assert tree(atspi, monkeypatch, capsys, win, "280,370,800,600", "280,370,800,600")["OK"] == (300, 400, 10, 10)


def test_gtk4_button_origin_reported_at_its_label_is_corrected(atspi, monkeypatch, capsys):
    # GTK 4.14: a button 88x34 at (59,40) reports its label's origin (76,45) with its own size.
    label = N("Удалить", "label", (0, 0, 54, 24), (76, 45, 54, 24), toolkit=("GTK", "4.14.5"))
    btn = N("Удалить", "push button", (0, 0, 88, 34), (76, 45, 88, 34), [label], toolkit=("GTK", "4.14.5"))
    row = N("", "label", (0, 0, 53, 34), (0, 40, 53, 34), toolkit=("GTK", "4.14.5"))
    win = N("w", "frame", (0, 0, 420, 260), (0, 0, 420, 260), [row, btn], toolkit=("GTK", "4.14.5"))
    assert tree(atspi, monkeypatch, capsys, win, "0,37,420,260", "0,37,420,260")["Удалить"] == (59, 40 + 37, 88, 34)


@pytest.mark.parametrize("ver,x", [("4.14.5", 59), ("4.14.6", 76), ("4.22.4", 76), ("", 59)])
def test_gtk4_button_origin_is_corrected_only_before_4_14_6(atspi, monkeypatch, capsys, ver, x):
    # 4.14.6 reports the button itself right, and still puts its label at the same point
    kit = ("GTK", ver)
    label = N("Удалить", "label", (0, 0, 54, 24), (76, 45, 54, 24), toolkit=kit)
    btn = N("Удалить", "push button", (0, 0, 88, 34), (76, 45, 88, 34), [label], toolkit=kit)
    win = N("w", "frame", (0, 0, 420, 260), (0, 0, 420, 260), [btn], toolkit=kit)
    got = tree(atspi, monkeypatch, capsys, win, "0,37,420,260", "0,37,420,260")["Удалить"]
    assert got == (x, (40 if x == 59 else 45) + 37, 88, 34)


def test_firefox_maximized_at_the_corner_under_a_title_bar_is_not_window_relative(atspi, monkeypatch):
    """Firefox counts WINDOW_COORDS from the corner of the title bar. In a window maximized at (0,0) both kinds are
    equal and right; adding the origin once more put every click a title bar too low."""
    monkeypatch.setenv("ATSPI_GEOM", "0,37,1366,731")
    monkeypatch.setenv("ATSPI_CONTENT", "0,37,1366,731")
    here = (0, 37, 1366, 731)
    w = N("Page", "frame", here, here, toolkit=("Gecko", "146.0"))
    assert atspi._window_relative(w) is False
    assert atspi._geom_score(w) == 0
