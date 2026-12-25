"""KDE window list: plasmashell, minimized state from KWin, active window. All mocked."""
from __future__ import annotations

import pytest
from test_wayland import make, no_real_processes  # noqa: F401  (autouse fixture)

from desktop_control.backends import wayland as wl
from desktop_control.backends.base import BackendError

WINS = {
    "{aaa}": {"name": "Документ — Kate", "class": "org.kde.kate", "pid": "100", "pos": "10,20", "geo": "800x600"},
    "{bbb}": {"name": "", "class": "plasmashell", "pid": "5", "pos": "0,1040", "geo": "1920x40"},
    "{ccc}": {"name": "Zen Browser", "class": "zen", "pid": "200", "pos": "0,0", "geo": "1920x1080"},
    "{ddd}": {"name": "Plasma Settings", "class": "plasmashell", "pid": "5", "pos": "5,5", "geo": "300x300"},
}
GDBUS_INFO = {
    "{aaa}": "({'caption': <'Документ — Kate'>, 'minimized': <false>, 'x': <10.0>},)",
    "{ccc}": "({'caption': <'Zen Browser'>, 'minimized': <true>, 'resourceClass': <'zen'>},)",
    "{ddd}": "({'minimized': <false>},)",
}


def backend(monkeypatch, kwin=True):
    b = make(monkeypatch, "kde")
    monkeypatch.setattr(b, "_has", lambda tool: tool in ("kdotool", "gdbus"))

    def run(*cmd, **k):
        if cmd[0] == "kdotool":
            sub, *rest = cmd[1:]
            if sub == "getactivewindow":
                return b"{aaa}\n"
            if sub == "search":
                return "\n".join(WINS).encode()
            w = WINS[rest[0]]
            return {"getwindowname": w["name"], "getwindowclassname": w["class"], "getwindowpid": w["pid"],
                    "getwindowgeometry": f"Window {rest[0]}\n  Position: {w['pos']}\n  Geometry: {w['geo']}\n"
                    }[sub].encode()
        if cmd[0] == "gdbus":
            if not kwin:
                raise BackendError("gdbus: no such method")
            assert "org.kde.KWin.getWindowInfo" in cmd
            return GDBUS_INFO[cmd[-1]].encode()
        raise AssertionError(cmd)
    monkeypatch.setattr(b, "_run", run)
    return b


def test_plasmashell_without_title_dropped(monkeypatch):
    ids = [w["id"] for w in backend(monkeypatch).windows()]
    assert "{bbb}" not in ids and "{ddd}" in ids and "{aaa}" in ids


def test_minimized_comes_from_kwin_not_from_zero_width(monkeypatch):
    ws = {w["id"]: w for w in backend(monkeypatch).windows()}
    assert ws["{ccc}"]["hidden"] is True   # minimized windows keep their full geometry in KWin
    assert ws["{aaa}"]["hidden"] is False
    assert ws["{aaa}"]["active"] is True and ws["{ccc}"]["active"] is False
    assert ws["{aaa}"]["w"] == 800 and ws["{aaa}"]["x"] == 10


def test_minimized_unknown_without_kwin_dbus(monkeypatch):
    ws = backend(monkeypatch, kwin=False).windows()
    assert all(w["hidden"] is None for w in ws)  # unknown, not a confident "visible"


def test_parse_kwin_info_gdbus_and_qdbus():
    assert wl.parse_kwin_info(GDBUS_INFO["{ccc}"])["minimized"] is True
    assert wl.parse_kwin_info("caption: Zen\nminimized: false\nx: 0\n")["minimized"] is False
    assert wl.parse_kwin_info("") == {}


@pytest.mark.parametrize("compositor,tools,known", [("kde", {"kdotool"}, True), ("kde", set(), False),
                                                    ("sway", set(), True), ("hyprland", set(), True),
                                                    ("river", set(), False)])
def test_active_is_known(monkeypatch, compositor, tools, known):
    b = make(monkeypatch, compositor)
    monkeypatch.setattr(b, "_has", lambda tool: tool in tools)
    assert b.active_is_known is known
