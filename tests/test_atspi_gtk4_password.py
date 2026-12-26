"""GTK 4 reports a hidden-text Gtk.Entry as a plain "text" with no marker at all (checked live on
GTK 4.14: same role, states, attributes and interfaces as a visible entry, and getText returns the
secret). So for GTK 4: single-line text fields never return their text, and a field whose name,
description, label or nearest preceding label has a telltale word (atspi.SECRET: password, пароль, PIN,
token, токен, OTP, CVV, код подтверждения...) is treated as "password text" (refused by set/act/focus/text)."""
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
    spec = importlib.util.spec_from_file_location("atspi_gtk4_under_test", ATSPI)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.delenv("ATSPI_GEOM", raising=False)
    return mod


class State:
    def __init__(self, states):
        self.states = set(states)

    def contains(self, s):
        return s in self.states


class N:
    def __init__(self, name="", role="frame", children=(), text=None, multi=False, editable=None, description=""):
        self.name, self.role, self.description = name, role, description
        self.children = list(children)
        for i, c in enumerate(self.children):
            c.parent, c.index = self, i
        self.parent, self.index = None, -1
        ed = role in ("text", "entry", "password text") if editable is None else editable
        self._state = State({"STATE_SHOWING", "STATE_SENSITIVE"} | ({"STATE_EDITABLE"} if ed else set())
                            | ({"STATE_MULTI_LINE"} if multi else set()))
        self._text, self.text_reads, self.written = text, 0, None

    def getState(self):
        return self._state

    def getRoleName(self):
        return self.role

    def getIndexInParent(self):
        return self.index

    def getRelationSet(self):
        return []

    @property
    def childCount(self):
        return len(self.children)

    def getChildAtIndex(self, i):
        return self.children[i]

    def __getitem__(self, i):
        return self.children[i]

    def queryText(self):
        if self._text is None:
            raise NotImplementedError
        self.text_reads += 1
        t = self._text
        return types.SimpleNamespace(characterCount=len(t), getText=lambda a, b: t[a:b])

    def queryEditableText(self):
        node = self

        def put(t):
            node.written = t
            node._text = t
            return True
        return types.SimpleNamespace(setTextContents=put)

    def queryComponent(self):
        e = types.SimpleNamespace(x=1, y=2, width=30, height=10)
        return types.SimpleNamespace(getExtents=lambda c: e)

    def queryAction(self):
        return types.SimpleNamespace(nActions=0, getName=lambda i: "", doAction=lambda i: True)


def form():
    return N("Вход", children=[N("", "panel", children=[
        N("Пароль:", "label", text="Пароль:"),
        N("", "text", text="hunter2"),                       # nameless, after a "Пароль:" label
        N("API Token", "text", text="tok-123"),               # by its own name
        N("Ключ", "text", text="k-999", description="Secret key"),  # by description
        N("Город:", "label", text="Город:"),
        N("Город", "text", text="Алматы"),                   # plain field: no value, still usable
        N("", "text", text="многострочный", multi=True),     # multi-line: value kept
        N("Spinning PIN-less", "push button"),
    ])])


def items(atspi, root):
    out = []
    atspi.walk(root, [], out, [0, 1000])
    return out


def test_gtk4_hides_values_and_flags_secret_fields(atspi):
    atspi.CTX["gtk4"] = True
    got = {(i["path"], i["role"]): i for i in items(atspi, form())}
    roles = [(i["name"], i["role"]) for i in got.values()]
    assert ("", "password text") in roles and ("API Token", "password text") in roles
    assert ("Ключ", "password text") in roles and ("Город", "text") in roles
    dump = json.dumps(list(got.values()), ensure_ascii=False)
    for secret in ("hunter2", "tok-123", "k-999", "Алматы"):
        assert secret not in dump
    assert "многострочный" in dump


def test_gtk4_text_mode_never_reads_single_line_fields(atspi):
    atspi.CTX["gtk4"] = True
    root = form()
    out = []
    atspi.text(root, out, set(), [1000, 0])
    joined = "\n".join(out)
    for secret in ("hunter2", "tok-123", "k-999", "Алматы"):
        assert secret not in joined
    assert "многострочный" in joined and "Город" in joined


def test_gtk3_entries_unchanged(atspi):
    atspi.CTX["gtk4"] = False
    got = items(atspi, form())
    assert all(i["role"] != "password text" for i in got)
    assert any(i.get("value") == "Алматы" for i in got)


def test_pin_matches_only_as_a_word(atspi):
    assert atspi.SECRET.search("PIN-код") and atspi.SECRET.search("Enter PIN")
    assert not atspi.SECRET.search("Spinning") and not atspi.SECRET.search("Shipping")
    assert atspi.SECRET.search("Пароля нет") and atspi.SECRET.search("Passphrase")


@pytest.mark.parametrize("label", [
    "Введите токен", "Токен доступа", "Секрет", "Секретный вопрос", "API key", "api_key", "API-KEY", "ApiKey:",
    "OTP", "Enter OTP code", "TOTP", "2FA code", "Код 2FA", "CVV", "CVC", "CVV/CVC",
    "Одноразовый код", "Введите код подтверждения", "Код подтверждения:",
    "Password", "passwd", "Пароль:", "PIN-код", "Passphrase", "API token", "Client secret",
])
def test_secret_words_match(atspi, label):
    assert atspi.SECRET.search(label)
    atspi.CTX["gtk4"] = True
    root = N("Вход", children=[N(label, "label"), N("", "text")])
    assert [i["role"] for i in items(atspi, root)] == ["password text"]


@pytest.mark.parametrize("label", [
    "Код", "Почтовый код", "Код города", "Промокод", "Ключевые слова", "Ключ", "Ключ доступа",
    "Laptop", "Options", "Adopt", "Capital", "Keyboard", "Map key", "Therapist", "Подтверждение заказа",
    "Spinning", "Shipping", "Город", "Поиск", "Секретарь", "ФИО секретаря", "Secretary", "",
])
def test_ordinary_words_do_not_match(atspi, label):
    assert not atspi.SECRET.search(label)
    atspi.CTX["gtk4"] = True
    root = N("Форма", children=[N(label, "label"), N("", "text")])
    assert [i["role"] for i in items(atspi, root)] == ["text"]


def run(atspi, monkeypatch, capsys, root, mode, req):
    monkeypatch.setattr(atspi, "frame", lambda pid, title: root)
    monkeypatch.setattr(atspi, "toolkit_is_gtk4", lambda w: True)
    monkeypatch.setattr(sys, "argv", ["atspi.py", mode, "1", "Вход"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(req)))
    atspi.main()
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("mode", ["set", "act", "focus", "text"])
def test_gtk4_secret_field_refused_even_if_asked_as_text(atspi, monkeypatch, capsys, mode):
    root = form()
    field = root.children[0].children[1]
    r = run(atspi, monkeypatch, capsys, root, mode, {"path": "0.1", "role": "text", "name": "", "text": "x"})
    assert r.get("error") in ("password", "stale") and field.written is None and field.text_reads == 0
    r = run(atspi, monkeypatch, capsys, root, mode, {"path": "0.1", "role": "password text", "name": "", "text": "x"})
    assert r == {"error": "password"} and field.written is None and field.text_reads == 0


def test_gtk4_plain_field_still_settable(atspi, monkeypatch, capsys):
    root = form()
    r = run(atspi, monkeypatch, capsys, root, "set", {"path": "0.5", "role": "text", "name": "Город", "text": "Астана"})
    assert r == {"ok": True, "value": "Астана", "match": True}
