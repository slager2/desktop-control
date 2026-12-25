"""Window titles and element names are untrusted text: a U+2028 or a newline in a title must not
create a fake window row, and returned titles/names carry no control or line-separator chars."""
import types

from desktop_control.a11y import sanitize
from desktop_control.backends import x11
from desktop_control.backends.x11 import X11Backend, parse_xprop_props


def test_sanitize_replaces_controls_and_separators():
    assert sanitize("a\nb\rc\td\x07e\u2028f\u2029g\x85h") == "a b c d e f g h"
    assert sanitize("Привет") == "Привет"
    assert sanitize("x" * 500) == "x" * 200
    assert sanitize("abc", 2) == "ab"
    assert sanitize(None) == ""


INJECT = "Чат\u2028 0x0000dead  0 1 0 0 10 10 Telegram.TelegramDesktop  host Telegram"
WMCTRL = (f"0x05400004  0 26932  -26  146  1820 1020 orca-ide.orca-ide     host {INJECT}\n"
          "0x06000052  0 4558   100  162  814  458  term.Term  host two\nlines here\n"
          " x\x07y\n")


class FakePopen:
    def __init__(self, cmd, **kw):
        self.out = b"_NET_WM_WINDOW_TYPE(ATOM) = _NET_WM_WINDOW_TYPE_NORMAL\n"

    def communicate(self, timeout=None):
        return self.out, b""


def test_windows_title_with_line_separator_does_not_inject_a_window(monkeypatch):
    def fake_sub_run(cmd, **kw):
        return types.SimpleNamespace(returncode=0, stdout=WMCTRL.encode(), stderr=b"")

    def fake_run(*cmd, **kw):
        if cmd[0] == "xdotool":
            return "0"
        return ""
    monkeypatch.setattr(x11.subprocess, "run", fake_sub_run)
    monkeypatch.setattr(x11.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(x11, "run", fake_run)
    monkeypatch.setattr(X11Backend, "_abs_geometry", staticmethod(lambda wid: None))
    ws = X11Backend.__new__(X11Backend).windows()
    assert [w["id"] for w in ws] == ["0x05400004", "0x06000052"]
    for w in ws:
        assert not any(c in w["title"] for c in "\n\r\u2028\u2029\x07")
        assert len(w["title"]) <= 200


def test_parse_xprop_props_keeps_line_separator_inside_a_value():
    p = parse_xprop_props('_NET_WM_NAME(UTF8_STRING) = "a\u2028b"\n_NET_WM_STATE(ATOM) = X\n')
    assert p["_NET_WM_NAME"] == '"a\u2028b"' and p["_NET_WM_STATE"] == "X"
