"""Class and title come from xprop (WM_CLASS, _NET_WM_NAME), not from splitting a wmctrl line:
a WM_CLASS with spaces ("VirtualBox Manager", Chrome with --user-data-dir) shifts every column."""
import types

from desktop_control.backends import x11
from desktop_control.backends.x11 import X11Backend, xprop_strings

WMCTRL = ("0x00400003  0 44238  124  171  200  200  Virtual Box.VirtualBox Manager  host Oracle VM Manager\n"
          "0x00400010  1 777    0    0    300  300  google-chrome (/tmp/p).Google-chrome  host Chrome\n")

PROPS = {
    "0x00400003": ('_NET_WM_WINDOW_TYPE(ATOM) = _NET_WM_WINDOW_TYPE_NORMAL\n'
                   'WM_CLASS(STRING) = "Virtual Box", "VirtualBox Manager"\n'
                   '_NET_WM_NAME(UTF8_STRING) = "Oracle VM \\"Менеджер\\""\n').encode(),
    # C locale: xprop prints UTF-8 bytes as octal escapes
    "0x00400010": ('_NET_WM_WINDOW_TYPE(ATOM) = _NET_WM_WINDOW_TYPE_NORMAL\n'
                   'WM_CLASS(STRING) = "google-chrome (/tmp/p)", "Google-chrome"\n'
                   '_NET_WM_NAME(UTF8_STRING) = "\\320\\237\\321\\200\\320\\270 - Chrome"\n'
                   'WM_NAME(STRING) = "ignored"\n').encode(),
}


class FakePopen:
    calls = []

    def __init__(self, cmd, **kw):
        assert cmd[:2] == ["xprop", "-id"]
        assert {"WM_CLASS", "_NET_WM_NAME", "_NET_WM_WINDOW_TYPE", "_NET_WM_STATE"} <= set(cmd[3:])
        FakePopen.calls.append(cmd[2])
        self.out = PROPS[cmd[2]]

    def communicate(self, timeout=None):
        return self.out, b""


def test_xprop_strings():
    assert xprop_strings('"Virtual Box", "VirtualBox Manager"') == ["Virtual Box", "VirtualBox Manager"]
    assert xprop_strings('"a \\"q\\" \\\\ b"') == ['a "q" \\ b']
    assert xprop_strings('"\\320\\237\\321\\200\\320\\270"') == ["При"]
    assert xprop_strings('"Привет\\n x\\007y"') == ["Привет\n x\x07y"]
    assert xprop_strings("") == [] and xprop_strings("not a string") == []


def test_windows_take_class_and_title_from_xprop(monkeypatch):
    FakePopen.calls = []
    monkeypatch.setattr(x11.subprocess, "run",
                        lambda cmd, **kw: types.SimpleNamespace(returncode=0, stdout=WMCTRL.encode(), stderr=b""))
    monkeypatch.setattr(x11.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(x11, "run", lambda *cmd, **kw: "0" if cmd[0] == "xdotool" else "")
    monkeypatch.setattr(X11Backend, "_abs_geometry", staticmethod(lambda wid: None))
    ws = X11Backend.__new__(X11Backend).windows()
    assert [(w["app"], w["title"], w["pid"], w["desk"]) for w in ws] == [
        ("Virtual Box.VirtualBox Manager", 'Oracle VM "Менеджер"', 44238, 0),
        ("google-chrome (/tmp/p).Google-chrome", "При - Chrome", 777, 1)]
    assert sorted(FakePopen.calls) == ["0x00400003", "0x00400010"]  # still one xprop per window
