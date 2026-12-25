"""The X11 backend passes the element in argv (PATH ROLE NAME REF) and any text as JSON on stdin:
text typed into a field must never show up in `ps` (argv is world-readable). The helper runs as a
persistent worker now, so the request is captured at the client call (argv, stdin, env)."""
import json
import sys

from desktop_control.backends import x11
from desktop_control.backends.x11 import X11Backend

WIN = {"id": "0x1", "title": "Форма", "pid": 42, "x": 0, "y": 0, "w": 100, "h": 100}
ITEM = {"path": "0.1", "role": "entry", "name": "Поле", "ref": "/org/a11y/atspi/accessible/7"}


def capture(monkeypatch, reply=b'{"ok": true, "value": "v", "match": true}'):
    calls = []

    def fake_call(argv, stdin, env, timeout):
        # the shape the one-shot helper used to get: [python, -I, atspi.py, *argv] and kw input/env
        calls.append((["python", "-I", "atspi.py", *argv], {"input": json.dumps(stdin), "env": env}))
        return json.loads(reply)
    monkeypatch.setattr(x11, "atspi_call", fake_call)
    monkeypatch.setattr(X11Backend, "_frame_extents", staticmethod(lambda wid: (0, 0, 0, 0)), raising=False)
    b = X11Backend.__new__(X11Backend)
    b._sys_py = sys.executable
    return b, calls


def test_set_text_keeps_text_out_of_argv(monkeypatch):
    b, calls = capture(monkeypatch)
    b.a11y_set_text(WIN, ITEM, "секрет-123 очень личное")
    helper = [c for c in calls if "atspi.py" in " ".join(map(str, c[0]))]
    assert len(helper) == 1
    cmd, kw = helper[0]
    assert all("секрет" not in str(a) for a in cmd)
    assert json.loads(kw["input"]) == {"text": "секрет-123 очень личное"}
    assert cmd[3:] == ["set", "42", "Форма", "0.1", "entry", "Поле", ITEM["ref"]]


def test_helper_always_gets_stdin(monkeypatch):
    """Never inherit our stdin: the MCP protocol arrives there and the helper must not eat it."""
    b, calls = capture(monkeypatch, reply=b'{"window": "w", "items": [], "total": 0, "text": ""}')
    b.a11y_tree(WIN)
    b.a11y_text(WIN)
    b.a11y_act(WIN, ITEM)
    helper = [kw for cmd, kw in calls if "atspi.py" in " ".join(map(str, cmd))]
    assert len(helper) == 3 and all(kw.get("input") is not None for kw in helper)


def test_a11y_focus_goes_to_helper_focus_mode(monkeypatch):
    b, calls = capture(monkeypatch, reply=b'{"ok": true}')
    assert b.a11y_focus(WIN, ITEM) == {"ok": True}
    cmd, kw = [c for c in calls if "atspi.py" in " ".join(map(str, c[0]))][0]
    assert cmd[3:] == ["focus", "42", "Форма", "0.1", "entry", "Поле", ITEM["ref"]]


def test_a11y_focus_refuses_password_field(monkeypatch):
    b, calls = capture(monkeypatch)
    assert b.a11y_focus(WIN, {**ITEM, "role": "password text"}) == {"error": "password"}
    assert calls == []


def test_helper_gets_content_rect_without_csd_shadow(monkeypatch):
    b, calls = capture(monkeypatch, reply=b'{"window": "w", "items": [], "total": 0}')
    monkeypatch.setattr(X11Backend, "_frame_extents", staticmethod(lambda wid: (14, 14, 12, 17)))
    b.a11y_tree({**WIN, "x": 473, "y": 136, "w": 448, "h": 345})
    env = [kw["env"] for cmd, kw in calls if "atspi.py" in " ".join(map(str, cmd))][0]
    assert env["ATSPI_GEOM"] == "473,136,448,345"
    assert env["ATSPI_CONTENT"] == "487,148,420,316"


def test_frame_extents_parsing(monkeypatch):
    monkeypatch.setattr(x11, "run", lambda *c, **k: "_GTK_FRAME_EXTENTS(CARDINAL) = 26, 26, 23, 29\n")
    assert X11Backend._frame_extents_xprop("0x1") == (26, 26, 23, 29)
    monkeypatch.setattr(x11, "run", lambda *c, **k: "_GTK_FRAME_EXTENTS:  not found.\n")
    assert X11Backend._frame_extents_xprop("0x1") == (0, 0, 0, 0)


def test_frame_extents_read_through_the_open_x_connection(monkeypatch):
    class Xl:
        def prop_ints(self, w, name):
            assert (w, name) == (0x1a, "_GTK_FRAME_EXTENTS")
            return [26, 26, 23, 29]
    monkeypatch.setattr(x11, "run", lambda *c, **k: (_ for _ in ()).throw(AssertionError("subprocess")))
    b = X11Backend.__new__(X11Backend)
    monkeypatch.setattr(b, "_x", lambda: Xl(), raising=False)
    assert b._frame_extents("0x1a") == (26, 26, 23, 29)
