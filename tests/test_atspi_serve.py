"""atspi.py serve mode with a fake pyatspi: JSON-lines protocol, per-request env, frame cache."""
import io
import json
import sys

import pytest
import test_atspi_helper as helper
from test_atspi_helper import App, Node, RefNode

atspi = helper.atspi  # the fake-pyatspi fixture


def serve(atspi, *requests, raw=None):
    """Run the serve loop over the given requests; returns the parsed reply lines."""
    lines = raw if raw is not None else [json.dumps(r, ensure_ascii=False) for r in requests]
    inp = io.BytesIO(("\n".join(lines) + "\n").encode())
    out = io.BytesIO()
    atspi.serve(inp, out)
    return [json.loads(x) for x in out.getvalue().decode().splitlines()]


def oneshot(atspi, monkeypatch, capsys, argv, stdin=None):
    monkeypatch.setattr(sys, "argv", ["atspi.py", *argv])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(stdin or {})))
    atspi.main()
    return json.loads(capsys.readouterr().out)


class Field(RefNode):
    def queryEditableText(self):
        node = self

        def set_text(t):
            node._text = t
            return True
        import types
        return types.SimpleNamespace(setTextContents=set_text)


def window():
    return Node("Win", children=[
        RefNode("OK", role="push button", actions=["click"], path="/a/1"),
        Field("Поле", role="entry", text="old", path="/a/2"),
        Node("Привет", role="label"),
    ])


@pytest.fixture
def win(atspi):
    w = window()
    sys.modules["pyatspi"].apps = [App(7, [w])]
    return w


def test_reply_equals_oneshot_plus_id(atspi, win, monkeypatch, capsys):
    cases = [
        (["tree", "7", "Win"], None),
        (["tree", "7", "Win", "ok", ""], None),
        (["text", "7", "Win"], None),
        (["act", "7", "Win", "0", "push button", "OK", "/a/1"], None),
        (["act", "7", "Win", "0", "push button", "Cancel"], None),
        (["set", "7", "Win", "1", "entry", "Поле", "/a/2"], {"text": "новое"}),
    ]
    for i, (argv, stdin) in enumerate(cases):
        want = oneshot(atspi, monkeypatch, capsys, argv, stdin)
        win.children[1]._text = "old"
        got = serve(atspi, {"id": i, "argv": argv, "stdin": stdin or {}, "env": {}})
        win.children[1]._text = "old"
        assert got == [{**want, "id": i}], argv


def test_many_requests_one_reply_each_in_order(atspi, win):
    reqs = [{"id": n, "argv": ["tree", "7", "Win"], "stdin": {}, "env": {}} for n in range(5)]
    got = serve(atspi, *reqs)
    assert [r["id"] for r in got] == list(range(5)) and all(r["items"] for r in got)


def test_set_text_comes_from_request_stdin(atspi, win):
    got = serve(atspi, {"id": 1, "argv": ["set", "7", "Win", "1", "entry", "Поле"], "stdin": {"text": "секрет"}, "env": {}})
    assert got == [{"ok": True, "value": "секрет", "match": True, "id": 1}]
    got = serve(atspi, {"id": 2, "argv": ["set", "7", "Win", "1", "entry", "Поле", "argvtext"], "stdin": {}, "env": {}})
    assert got[0]["error"].startswith("text in argv rejected")


def test_env_is_per_request_not_process(atspi, monkeypatch):
    a = Node("Same", extents=(0, 0, 100, 100), children=[Node("A", role="push button")])
    b = Node("Same", extents=(500, 500, 200, 150), children=[Node("B", role="push button")])
    sys.modules["pyatspi"].apps = [App(7, [a, b])]
    monkeypatch.setenv("ATSPI_GEOM", "0,0,100,100")  # the process env must not leak into requests
    got = serve(atspi,
                {"id": 1, "argv": ["tree", "7", "Same"], "stdin": {}, "env": {"ATSPI_GEOM": "500,500,200,150"}},
                {"id": 2, "argv": ["tree", "7", "Same"], "stdin": {}, "env": {"ATSPI_GEOM": "0,0,100,100"}},
                {"id": 3, "argv": ["tree", "7", "Same"], "stdin": {}, "env": {"ATSPI_GEOM": "500,500,200,150",
                                                                              "ATSPI_COORDS": "window"}})
    assert [r["items"][0]["name"] for r in got] == ["B", "A", "B"]
    assert "coords" not in got[0] and got[2]["coords"] == "window"


def counting_frame(atspi, monkeypatch, result):
    calls = []
    real = atspi.frame

    def frame(pid, title):
        calls.append((pid, title))
        return result() if callable(result) else real(pid, title)
    monkeypatch.setattr(atspi, "frame", frame)
    return calls


def test_frame_lookup_cached_per_pid_title_geometry(atspi, win, monkeypatch):
    calls = counting_frame(atspi, monkeypatch, None)
    t = {"argv": ["tree", "7", "Win"], "stdin": {}}
    serve(atspi, {"id": 1, **t, "env": {}}, {"id": 2, **t, "env": {}},
          {"id": 3, **t, "env": {"ATSPI_GEOM": "1,2,3,4"}}, {"id": 4, **t, "env": {"ATSPI_GEOM": "1,2,3,4"}},
          {"id": 5, "argv": ["tree", "7", "Other"], "stdin": {}, "env": {}})
    assert calls == [(7, "Win"), (7, "Win"), (7, "Other")]


def test_cache_dropped_after_stale(atspi, win, monkeypatch):
    calls = counting_frame(atspi, monkeypatch, None)
    serve(atspi,
          {"id": 1, "argv": ["tree", "7", "Win"], "stdin": {}, "env": {}},
          {"id": 2, "argv": ["act", "7", "Win", "0", "push button", "Gone"], "stdin": {}, "env": {}},
          {"id": 3, "argv": ["tree", "7", "Win"], "stdin": {}, "env": {}})
    assert len(calls) == 2


def test_failed_resolve_is_never_cached(atspi, win, monkeypatch):
    seq = iter([None, None, win])
    calls = counting_frame(atspi, monkeypatch, lambda: next(seq))
    got = serve(atspi, *[{"id": n, "argv": ["tree", "7", "Win"], "stdin": {}, "env": {}} for n in range(4)])
    assert [r.get("error") for r in got] == ["window not found in AT-SPI"] * 2 + [None, None]
    assert len(calls) == 3


def test_exception_gives_error_reply_and_drops_cache(atspi, win, monkeypatch):
    calls = counting_frame(atspi, monkeypatch, None)
    boom = {"on": False}
    real_walk = atspi.walk

    def walk(*a, **kw):
        if boom["on"]:
            raise RuntimeError("D-Bus went away")
        return real_walk(*a, **kw)
    monkeypatch.setattr(atspi, "walk", walk)
    t = {"argv": ["tree", "7", "Win"], "stdin": {}, "env": {}}
    out = io.BytesIO()
    inp = io.BytesIO((json.dumps({"id": 1, **t}) + "\n").encode())
    atspi.serve(inp, out)
    boom["on"] = True
    atspi.serve(io.BytesIO((json.dumps({"id": 2, **t}) + "\n").encode()), out)
    boom["on"] = False
    atspi.serve(io.BytesIO((json.dumps({"id": 3, **t}) + "\n").encode()), out)
    got = [json.loads(x) for x in out.getvalue().decode().splitlines()]
    assert got[1]["id"] == 2 and "D-Bus went away" in got[1]["error"]
    assert got[2]["items"] and len(calls) == 2  # looked up again after the exception


def test_dead_cached_window_is_looked_up_again(atspi, win, monkeypatch):
    calls = counting_frame(atspi, monkeypatch, None)
    t = {"argv": ["tree", "7", "Win"], "stdin": {}, "env": {}}
    out = io.BytesIO()
    atspi.serve(io.BytesIO((json.dumps({"id": 1, **t}) + "\n").encode()), out)
    win.name = "Renamed"  # the cached frame no longer is the window that was resolved
    atspi.serve(io.BytesIO((json.dumps({"id": 2, **t}) + "\n").encode()), out)
    assert len(calls) == 2


def test_stdout_carries_only_replies(atspi, win, monkeypatch, capsys):
    real_walk = atspi.walk

    def noisy(*a, **kw):
        print("debug noise")
        return real_walk(*a, **kw)
    monkeypatch.setattr(atspi, "walk", noisy)
    got = serve(atspi, {"id": 1, "argv": ["tree", "7", "Win"], "stdin": {}, "env": {}})
    assert len(got) == 1 and got[0]["id"] == 1
    assert "debug noise" not in capsys.readouterr().out


def test_malformed_request_gets_error_and_loop_goes_on(atspi, win):
    got = serve(atspi, raw=["not json", json.dumps({"id": 5, "argv": []}), "",
                            json.dumps({"id": 6, "argv": ["tree", "7", "Win"], "stdin": {}, "env": {}})])
    assert got[0] == {"id": None, "error": "bad request"}
    assert got[1]["id"] == 5 and got[1]["error"]
    assert got[2]["id"] == 6 and got[2]["items"]
