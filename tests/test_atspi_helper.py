"""atspi.py logic with a fake pyatspi: window choice, password safety, act fallback extents."""
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

ATSPI = Path(__file__).resolve().parents[1] / "desktop_control" / "atspi.py"


class _Const(types.ModuleType):
    def __getattr__(self, name):
        return name  # STATE_ACTIVE -> "STATE_ACTIVE", DESKTOP_COORDS -> "DESKTOP_COORDS"


@pytest.fixture
def atspi(monkeypatch):
    fake = _Const("pyatspi")
    fake.Registry = types.SimpleNamespace(getDesktop=lambda i: fake.apps)
    fake.apps = []
    monkeypatch.setitem(sys.modules, "pyatspi", fake)
    spec = importlib.util.spec_from_file_location("atspi_under_test", ATSPI)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.delenv("ATSPI_GEOM", raising=False)
    return mod


class State:
    def __init__(self, *states):
        self.states = set(states)

    def contains(self, s):
        return s in self.states


class Node:
    def __init__(self, name="", role="frame", children=(), states=("STATE_SHOWING",), text=None,
                 actions=(), action_ok=True, extents=(1, 2, 3, 4)):
        self.name, self.role, self.children = name, role, list(children)
        self._state, self._text = State(*states), text
        self.actions, self.action_ok, self.extents = list(actions), action_ok, extents
        self.text_queried = False
        self.done = []

    def getState(self):
        return self._state

    def getRoleName(self):
        return self.role

    @property
    def childCount(self):
        return len(self.children)

    def getChildAtIndex(self, i):
        return self.children[i]

    def queryText(self):
        self.text_queried = True
        if self._text is None:
            raise NotImplementedError
        t = self._text
        return types.SimpleNamespace(characterCount=len(t), getText=lambda a, b: t[a:b])

    def queryAction(self):
        node = self

        def do(i):
            node.done.append(node.actions[i])
            return node.action_ok
        return types.SimpleNamespace(nActions=len(self.actions), getName=lambda i: self.actions[i], doAction=do)

    def queryComponent(self):
        x, y, w, h = self.extents
        e = types.SimpleNamespace(x=x, y=y, width=w, height=h)
        return types.SimpleNamespace(getExtents=lambda coords: e)


class App(list):
    def __init__(self, pid, wins):
        super().__init__(wins)
        self.pid = pid

    def get_process_id(self):
        return self.pid


# ---------------- frame ----------------

def test_frame_exact_title(atspi):
    a, b = Node("Notes"), Node("Other")
    sys.modules["pyatspi"].apps = [App(10, [b, a])]
    assert atspi.frame(10, "Notes") is a


def test_frame_empty_title_never_takes_a_foreign_window(atspi):
    foreign = Node("Some Browser")
    sys.modules["pyatspi"].apps = [App(99, [foreign]), App(10, [])]
    assert atspi.frame(10, "") is None


def test_frame_empty_title_prefers_own_active_window(atspi):
    mine_a, mine_b = Node("A"), Node("B", states=("STATE_SHOWING", "STATE_ACTIVE"))
    sys.modules["pyatspi"].apps = [App(99, [Node("X")]), App(10, [mine_a, mine_b])]
    assert atspi.frame(10, "") is mine_b


def test_frame_exact_title_falls_back_to_other_processes(atspi):
    # Flatpak: the WM pid is a sandbox pid, AT-SPI reports another one.
    w = Node("Telegram (5)")
    sys.modules["pyatspi"].apps = [App(99, [w])]
    assert atspi.frame(10, "Telegram (5)") is w


def test_frame_other_process_needs_exact_title(atspi):
    # A partial match in a foreign process could be any window ("Telegram" in a browser tab title).
    sys.modules["pyatspi"].apps = [App(99, [Node("Telegram (5)"), Node("Telegram Web - Browser")]), App(10, [])]
    assert atspi.frame(10, "Telegram") is None


def test_frame_partial_title_within_own_process(atspi):
    w = Node("Telegram (5)")
    sys.modules["pyatspi"].apps = [App(99, [Node("Telegram")]), App(10, [w])]
    assert atspi.frame(10, "Telegram (5) - x") is w


# ---------------- text ----------------

def test_text_never_queries_password_fields(atspi):
    pw = Node("Пароль", role="password text", text="hunter2")
    root = Node("Login", children=[Node("Имя", role="entry", text="bob"), pw])
    out = []
    atspi.text(root, out, set(), [100, 0])
    assert not pw.text_queried
    assert "hunter2" not in out and "Пароль" not in out
    assert "bob" in out and "Login" in out


def test_text_stops_at_char_limit_with_running_total(atspi, monkeypatch):
    monkeypatch.setattr(atspi, "TEXT_LIMIT", 25)
    root = Node("", children=[Node(f"строка номер {i}", role="label") for i in range(10)])
    out, budget = [], [100, 0]
    atspi.text(root, out, set(), budget)
    assert budget[1] == sum(map(len, out))
    assert 25 < budget[1] <= 25 + len("строка номер 9") and len(out) < 10


# ---------------- act ----------------

def run_main(atspi, monkeypatch, capsys, node, role, name):
    win = Node("Win", children=[node])
    monkeypatch.setattr(atspi, "frame", lambda pid, title: win)
    monkeypatch.setattr(sys, "argv", ["atspi.py", "act", "1", "Win", "0", role, name])
    atspi.main()
    return json.loads(capsys.readouterr().out)


def test_act_success(atspi, monkeypatch, capsys):
    n = Node("OK", role="push button", actions=["click"])
    r = run_main(atspi, monkeypatch, capsys, n, "push button", "OK")
    assert r == {"ok": True, "action": "click"} and n.done == ["click"]


def test_act_refused_returns_fresh_extents(atspi, monkeypatch, capsys):
    n = Node("OK", role="push button", actions=["press"], action_ok=False, extents=(10, 20, 30, 40))
    r = run_main(atspi, monkeypatch, capsys, n, "push button", "OK")
    assert r["ok"] is False and (r["x"], r["y"], r["w"], r["h"]) == (10, 20, 30, 40)


def test_act_without_action_returns_extents(atspi, monkeypatch, capsys):
    n = Node("Cell", role="table cell", actions=[], extents=(5, 6, 7, 8))
    r = run_main(atspi, monkeypatch, capsys, n, "table cell", "Cell")
    assert r == {"ok": False, "x": 5, "y": 6, "w": 7, "h": 8}


def test_act_on_entry_does_not_activate(atspi, monkeypatch, capsys):
    n = Node("Search", role="entry", actions=["activate"])
    r = run_main(atspi, monkeypatch, capsys, n, "entry", "Search")
    assert r["ok"] is False and n.done == [] and "x" in r


def test_act_stale(atspi, monkeypatch, capsys):
    n = Node("OK", role="push button", actions=["click"])
    assert run_main(atspi, monkeypatch, capsys, n, "push button", "Cancel") == {"error": "stale"}


def test_act_refuses_password_field(atspi, monkeypatch, capsys):
    n = Node("Пароль", role="password text", actions=["activate"], extents=(1, 2, 3, 4))
    r = run_main(atspi, monkeypatch, capsys, n, "password text", "Пароль")
    assert r == {"error": "password"} and n.done == []


# ---------------- untrusted names ----------------

def test_tree_names_are_sanitized(atspi):
    btn = Node("Ок\u2028 0x0000dead Telegram\n" + "x" * 300, role="push button")
    win = Node("Win\u2029\x1b[2J", children=[btn])
    out = []
    atspi.walk(win, [], out, [0, 100])
    assert out[0]["name"] == ("Ок  0x0000dead Telegram " + "x" * 300)[:80]
    assert all(c not in out[0]["name"] for c in "\n\u2028")


# ---------------- request on stdin ----------------

def test_set_reads_item_and_text_from_stdin(atspi, monkeypatch, capsys):
    import io

    class Field(Node):
        def queryEditableText(self):
            node = self

            def set_text(t):
                node._text = t
                return True
            return types.SimpleNamespace(setTextContents=set_text)
    f = Field("Поле", role="entry", text="")
    win = Node("Win", children=[f])
    monkeypatch.setattr(atspi, "frame", lambda pid, title: win)
    monkeypatch.setattr(sys, "argv", ["atspi.py", "set", "1", "Win"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"path": "0", "role": "entry", "name": "Поле",
                                                                "text": "привет"})))
    atspi.main()
    assert json.loads(capsys.readouterr().out) == {"ok": True, "value": "привет", "match": True}


# ---------------- stable ref ----------------

class RefNode(Node):
    def __init__(self, *a, path="", **kw):
        super().__init__(*a, **kw)
        self.path = path


def act_req(atspi, monkeypatch, capsys, win, req, mode="act"):
    import io
    monkeypatch.setattr(atspi, "frame", lambda pid, title: win)
    monkeypatch.setattr(sys, "argv", ["atspi.py", mode, "1", "Win"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(req)))
    atspi.main()
    return json.loads(capsys.readouterr().out)


def test_tree_items_carry_ref(atspi):
    win = Node("Win", children=[RefNode("Удалить", role="push button", path="/org/a11y/atspi/accessible/12")])
    out = []
    atspi.walk(win, [], out, [0, 100])
    assert out[0]["ref"] == "/org/a11y/atspi/accessible/12"


def test_act_on_neighbour_with_same_name_is_stale(atspi, monkeypatch, capsys):
    # Row 1 was deleted: path "1" now points at the old row 3, same role and name.
    row3 = RefNode("Удалить", role="push button", actions=["click"], path="/a/3")
    win = Node("Win", children=[RefNode("x", role="label", path="/a/0"), row3])
    r = act_req(atspi, monkeypatch, capsys, win, {"path": "1", "role": "push button", "name": "Удалить", "ref": "/a/2"})
    assert r == {"error": "stale"} and row3.done == []


def test_act_with_matching_ref(atspi, monkeypatch, capsys):
    b = RefNode("Удалить", role="push button", actions=["click"], path="/a/2")
    r = act_req(atspi, monkeypatch, capsys, Node("Win", children=[b]),
                {"path": "0", "role": "push button", "name": "Удалить", "ref": "/a/2"})
    assert r == {"ok": True, "action": "click"} and b.done == ["click"]


def test_set_with_wrong_ref_is_stale(atspi, monkeypatch, capsys):
    f = RefNode("Поле", role="entry", text="old", path="/a/9")
    f.queryEditableText = lambda: pytest.fail("must not write")
    r = act_req(atspi, monkeypatch, capsys, Node("Win", children=[f]),
                {"path": "0", "role": "entry", "name": "Поле", "ref": "/a/8", "text": "x"}, mode="set")
    assert r == {"error": "stale"}


# ---------------- focus ----------------

class Focusable(RefNode):
    def __init__(self, *a, takes_focus=True, **kw):
        super().__init__(*a, **kw)
        self.takes_focus, self.grabbed = takes_focus, 0

    def queryComponent(self):
        node = self

        def grab():
            node.grabbed += 1
            if node.takes_focus:
                node._state.states.add("STATE_FOCUSED")
            return True
        base = super().queryComponent()
        return types.SimpleNamespace(getExtents=base.getExtents, grabFocus=grab)


def test_focus_confirms_focused_state(atspi, monkeypatch, capsys):
    e = Focusable("Поле", role="entry", path="/a/1")
    r = act_req(atspi, monkeypatch, capsys, Node("Win", children=[e]),
                {"path": "0", "role": "entry", "name": "Поле", "ref": "/a/1"}, mode="focus")
    assert r == {"ok": True} and e.grabbed == 1


def test_focus_not_confirmed_is_an_error(atspi, monkeypatch, capsys):
    e = Focusable("Поле", role="entry", path="/a/1", takes_focus=False)
    monkeypatch.setattr(atspi.time, "sleep", lambda s: None)
    r = act_req(atspi, monkeypatch, capsys, Node("Win", children=[e]),
                {"path": "0", "role": "entry", "name": "Поле", "ref": "/a/1"}, mode="focus")
    assert r["ok"] is False and r["error"]


def test_focus_stale_ref_does_not_grab(atspi, monkeypatch, capsys):
    e = Focusable("Поле", role="entry", path="/a/2")
    r = act_req(atspi, monkeypatch, capsys, Node("Win", children=[e]),
                {"path": "0", "role": "entry", "name": "Поле", "ref": "/a/1"}, mode="focus")
    assert r == {"error": "stale"} and e.grabbed == 0


# ---------------- role names of at-spi2-core 2.60 ----------------

def test_new_at_spi_button_is_a_push_button(atspi, monkeypatch, capsys):
    """at-spi2-core 2.60 (Ubuntu 26.04) calls the role "button": it must still be listed and pressed."""
    b = Node("OK", role="button", actions=("click",))
    b.path = "/a/1"
    out = []
    atspi.walk(Node("Win", children=[b]), [], out, [0, 100])
    assert [(i["role"], i["name"]) for i in out] == [("push button", "OK")]
    r = act_req(atspi, monkeypatch, capsys, Node("Win", children=[b]),
                {"path": "0", "role": "push button", "name": "OK", "ref": "/a/1"})
    assert r["ok"] is True and b.done == ["click"]
