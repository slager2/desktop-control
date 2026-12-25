"""windows() straight from X (EWMH properties through Xlib), no wmctrl/xprop/xwininfo processes:
same rows as the subprocess path (sanitized titles, absolute geometry, desktop/dock dropped)."""
import pytest

from desktop_control.backends import x11
from desktop_control.backends.x11 import X11Backend

WINS = {
    0x2E00003: {"types": ["_NET_WM_WINDOW_TYPE_DESKTOP"], "class": ("nemo-desktop", "Nemo-desktop"),
                "_NET_WM_NAME": "Рабочий стол", "pid": 2008, "desk": 0, "geo": (0, 0, 1920, 1080)},
    0x5400004: {"types": ["_NET_WM_WINDOW_TYPE_NORMAL"], "class": ("Virtual Box", "VirtualBox Manager"),
                "_NET_WM_NAME": 'Oracle VM "Менеджер"', "pid": 26932, "desk": 0, "geo": (-13, 73, 1820, 1020)},
    0x6000052: {"types": [], "state": ["_NET_WM_STATE_HIDDEN"], "class": ("gnome-terminal-server", "Gnome-terminal"),
                "_NET_WM_NAME": "◐ Free\u2028fall\x1b[31m", "pid": 4558, "desk": 1, "geo": (90, 122, 814, 458)},
    0x7000001: {"types": ["_NET_WM_WINDOW_TYPE_NORMAL"], "class": None, "WM_NAME": "old style",
                "desk": 0xFFFFFFFF, "geo": (5, 6, 7, 8)},
    0x7000002: {"types": ["_NET_WM_WINDOW_TYPE_DOCK"], "class": ("panel", "Panel"), "geo": (0, 0, 1920, 30)},
    0x7000003: {"gone": True},
}


class FakeXL:
    alive = True

    def __init__(self, wins=WINS, clients=None, active=0x5400004):
        self.wins, self.active = wins, active
        self.clients = list(wins) if clients is None else clients

    def client_list(self):
        return self.clients

    def active_window(self):
        return self.active

    def _w(self, w):
        d = self.wins.get(w, {"gone": True})
        return None if d.get("gone") else d

    def prop_atoms(self, w, name):
        d = self._w(w)
        if d is None:
            return []
        return {"_NET_WM_WINDOW_TYPE": d.get("types", []), "_NET_WM_STATE": d.get("state", [])}[name]

    def prop_ints(self, w, name):
        d = self._w(w)
        key = {"_NET_WM_PID": "pid", "_NET_WM_DESKTOP": "desk"}[name]
        if d is None or key not in d:
            return None
        v = d[key]
        return list(v) if isinstance(v, tuple) else [v]

    def prop_text(self, w, name):
        d = self._w(w)
        return None if d is None else d.get(name)

    def class_hint(self, w):
        d = self._w(w)
        return None if d is None else d["class"]

    def geometry(self, w):
        d = self._w(w)
        return None if d is None else d["geo"]


@pytest.fixture
def b(monkeypatch):
    be = X11Backend.__new__(X11Backend)
    be._xl = FakeXL()

    def no_proc(*a, **k):
        raise AssertionError(f"no subprocess expected: {a}")
    monkeypatch.setattr(x11, "run", no_proc)
    monkeypatch.setattr(x11.subprocess, "run", no_proc)
    monkeypatch.setattr(x11.subprocess, "Popen", no_proc)
    return be


def test_windows_from_xlib(b):
    ws = b.windows()
    assert [w["id"] for w in ws] == ["0x05400004", "0x06000052", "0x07000001"]
    vb, term, old = ws
    assert vb == {"id": "0x05400004", "title": 'Oracle VM "Менеджер"', "app": "Virtual Box.VirtualBox Manager",
                  "pid": 26932, "x": -13, "y": 73, "w": 1820, "h": 1020, "active": True, "hidden": False, "desk": 0}
    assert term["hidden"] and not term["active"] and term["desk"] == 1
    assert "\u2028" not in term["title"] and "\x1b" not in term["title"] and term["title"].startswith("◐ Free")
    assert (old["title"], old["app"], old["pid"], old["desk"]) == ("old style", "N/A", 0, -1)
    assert (old["x"], old["y"], old["w"], old["h"]) == (5, 6, 7, 8)


def test_windows_without_window_manager(b):
    b._xl.clients = None
    assert b.windows() == []
    b._xl.clients = []
    assert b.windows() == []


def test_windows_xlib_error_falls_back_to_subprocesses(monkeypatch):
    be = X11Backend.__new__(X11Backend)
    be._xl = FakeXL()

    def boom():
        raise OSError("broken")
    be._xl.client_list = boom
    called = []
    monkeypatch.setattr(X11Backend, "_windows_subprocess", lambda self: called.append(1) or [])
    assert be.windows() == [] and called == [1]

