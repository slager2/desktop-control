"""Final helper protocol shared by the X11 and Wayland backends:
  act|focus PID TITLE PATH ROLE NAME [REF]
  set       PID TITLE PATH ROLE NAME [REF]   + stdin {"text": ...}   (text never in argv)
  env ATSPI_COORDS=window: WINDOW_COORDS, replies carry "coords": "window"."""
import importlib.util
import io
import json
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
    fake.Registry = types.SimpleNamespace(getDesktop=lambda i: [])
    monkeypatch.setitem(sys.modules, "pyatspi", fake)
    spec = importlib.util.spec_from_file_location("atspi_proto_under_test", ATSPI)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for k in ("ATSPI_GEOM", "ATSPI_CONTENT", "ATSPI_COORDS"):
        monkeypatch.delenv(k, raising=False)
    return mod


class State:
    def __init__(self, *s):
        self.s = set(s)

    def contains(self, x):
        return x in self.s


class N:
    def __init__(self, name, role, children=(), path="", desk=(500, 600, 10, 10), win=(5, 6, 10, 10), actions=()):
        self.name, self.role, self.children, self.path = name, role, list(children), path
        self.ext = {"DESKTOP_COORDS": desk, "WINDOW_COORDS": win}
        self._state = State("STATE_SHOWING", "STATE_SENSITIVE", "STATE_EDITABLE")
        self.actions, self.done, self._text, self.written = list(actions), [], "", None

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
        node = self
        return types.SimpleNamespace(nActions=len(self.actions), getName=lambda i: node.actions[i],
                                     doAction=lambda i: node.done.append(node.actions[i]) or True)

    def queryText(self):
        t = self._text
        return types.SimpleNamespace(characterCount=len(t), getText=lambda a, b: t[a:b])

    def queryEditableText(self):
        node = self

        def put(t):
            node.written = node._text = t
            return True
        return types.SimpleNamespace(setTextContents=put)


def call(atspi, monkeypatch, capsys, win, argv, stdin=None):
    monkeypatch.setattr(atspi, "frame", lambda pid, title: win)
    monkeypatch.setattr(sys, "argv", ["atspi.py", *argv])
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin) if stdin is not None else
                        types.SimpleNamespace(read=lambda: pytest.fail("must not read stdin")))
    atspi.main()
    return json.loads(capsys.readouterr().out)


def test_act_ref_as_trailing_argv(atspi, monkeypatch, capsys):
    b = N("OK", "push button", path="/a/1", actions=["click"])
    win = N("W", "frame", [b])
    assert call(atspi, monkeypatch, capsys, win, ["act", "1", "W", "0", "push button", "OK", "/a/2"]) == {"error": "stale"}
    assert b.done == []
    assert call(atspi, monkeypatch, capsys, win, ["act", "1", "W", "0", "push button", "OK", "/a/1"])["ok"] is True


def test_focus_ref_as_trailing_argv(atspi, monkeypatch, capsys):
    e = N("Поле", "entry", path="/a/1")
    r = call(atspi, monkeypatch, capsys, N("W", "frame", [e]), ["focus", "1", "W", "0", "entry", "Поле", "/a/9"])
    assert r == {"error": "stale"}


def test_set_text_from_stdin_with_argv_item(atspi, monkeypatch, capsys):
    e = N("Поле", "entry", path="/a/1")
    r = call(atspi, monkeypatch, capsys, N("W", "frame", [e]), ["set", "1", "W", "0", "entry", "Поле", "/a/1"],
             stdin=json.dumps({"text": "привет"}))
    assert r == {"ok": True, "value": "привет", "match": True}


@pytest.mark.parametrize("argv", [
    ["set", "1", "W", "0", "entry", "Поле", "секрет", "/a/1"],   # old: TEXT then REF
    ["set", "1", "W", "0", "entry", "Поле", "секрет"],           # old: TEXT, no ref
])
def test_set_refuses_text_in_argv(atspi, monkeypatch, capsys, argv):
    e = N("Поле", "entry", path="/a/1")
    r = call(atspi, monkeypatch, capsys, N("W", "frame", [e]), argv)
    assert "stdin" in r["error"] and e.written is None


def test_set_without_text_in_stdin_writes_nothing(atspi, monkeypatch, capsys):
    e = N("Поле", "entry", path="/a/1")
    r = call(atspi, monkeypatch, capsys, N("W", "frame", [e]), ["set", "1", "W", "0", "entry", "Поле", "/a/1"], stdin="")
    assert "stdin" in r["error"] and e.written is None


def test_coords_window_env(atspi, monkeypatch, capsys):
    monkeypatch.setenv("ATSPI_COORDS", "window")
    b = N("OK", "push button", path="/a/1")  # no action: act returns fresh extents
    win = N("W", "frame", [b], desk=(0, 0, 0, 0), win=(0, 0, 300, 200))
    r = call(atspi, monkeypatch, capsys, win, ["tree", "1", "W"])
    assert r["coords"] == "window" and (r["items"][0]["x"], r["items"][0]["y"]) == (5, 6)
    r = call(atspi, monkeypatch, capsys, win, ["act", "1", "W", "0", "push button", "OK", "/a/1"])
    assert r["coords"] == "window" and (r["x"], r["y"]) == (5, 6) and r["ok"] is False


def test_desktop_coords_reply_has_no_coords_key(atspi, monkeypatch, capsys):
    b = N("OK", "push button", path="/a/1")
    r = call(atspi, monkeypatch, capsys, N("W", "frame", [b], desk=(1, 2, 300, 200), win=(0, 0, 300, 200)),
             ["tree", "1", "W"])
    assert "coords" not in r and (r["items"][0]["x"], r["items"][0]["y"]) == (500, 600)
