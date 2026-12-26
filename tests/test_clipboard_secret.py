"""A clipboard a password manager marked as secret is never read or restored (0.5). Mocked."""
from __future__ import annotations

import subprocess
import types

import pytest
from test_wayland import make
from test_x11_backend import bare_backend

import desktop_control.server as server
from desktop_control.backends import wayland as wl
from desktop_control.backends import x11
from desktop_control.backends.base import SECRET_CLEARED, SECRET_GONE, SECRET_HINT, BackendError
from desktop_control.clip_owner import ClipOwnerError
from desktop_control.wl_clip_owner import UNSUPPORTED

PASSWORD = b"hunter2"


class XClip:
    """xclip on a fake clipboard: {target: data}. Records what was read."""

    def __init__(self, sel):
        self.sel, self.read, self.keys = dict(sel), [], []

    def __call__(self, cmd, input=None, **kw):
        assert cmd[0] == "xclip"
        out = b""
        target = cmd[cmd.index("-t") + 1] if "-t" in cmd else "UTF8_STRING"
        if "-o" not in cmd:
            self.sel = {target: input}
        elif target == "TARGETS":
            out = "\n".join(["TARGETS", *self.sel]).encode()
        else:
            self.read.append(target)
            out = self.sel.get(target, b"")
        return types.SimpleNamespace(stdout=out, stderr=b"", returncode=0)


def x11_backend(monkeypatch, sel, cls='"gedit", "Gedit"'):
    b, clip = bare_backend(), XClip(sel)
    monkeypatch.setattr(b, "_active_class", lambda: cls)
    monkeypatch.setattr(x11, "xdo", lambda *a: clip.keys.append((a[-1], dict(clip.sel))))
    monkeypatch.setattr(x11.time, "sleep", lambda s: None)
    monkeypatch.setattr(x11.subprocess, "run", clip)
    return b, clip


MARKED = {SECRET_HINT: b"secret", "UTF8_STRING": PASSWORD}


@pytest.mark.parametrize("cls", ['"gedit", "Gedit"', '"xterm", "XTerm"'])
def test_x11_marked_secret_is_cleared_not_restored(monkeypatch, cls):
    b, clip = x11_backend(monkeypatch, MARKED, cls)
    b.type_text("hello")
    assert clip.keys[0][1] == {"UTF8_STRING": b"hello"}
    assert clip.sel == {"UTF8_STRING": b""}
    assert clip.read == ["UTF8_STRING"]  # only the "is it still our text" check, after the paste
    assert b.take_clip_note() == SECRET_CLEARED and b.take_clip_note() == ""


def test_x11_secret_replaced_by_the_user_meanwhile_is_left_alone(monkeypatch):
    b, clip = x11_backend(monkeypatch, MARKED)
    b.paste_settle = lambda cap: setattr(clip, "sel", {"UTF8_STRING": b"user copied this"})
    b.type_text("hello")
    assert clip.sel == {"UTF8_STRING": b"user copied this"}
    assert b.take_clip_note() == SECRET_GONE  # not "cleared": we did not clear anything


def test_x11_clipboard_comes_back_when_the_paste_key_fails(monkeypatch):
    b, clip = x11_backend(monkeypatch, {"UTF8_STRING": b"old"})
    monkeypatch.setattr(b, "_combo", lambda c: (_ for _ in ()).throw(BackendError("no key")))
    with pytest.raises(BackendError, match="no key"):
        b.type_text("hello")
    assert clip.sel == {"UTF8_STRING": b"old"} and b.take_clip_note() == ""


class WlClip:
    def __init__(self, sel, help_text=b""):
        self.sel, self.help, self.read, self.copies, self.cleared = dict(sel), help_text, [], [], 0

    def run(self, *cmd, **kw):
        if cmd[:2] == ("wl-copy", "--help"):
            return self.help
        if "--clear" in cmd:
            self.sel, self.cleared = {}, self.cleared + 1
            return b""
        assert cmd[0] == "wl-paste"
        if "--list-types" in cmd:
            return "\n".join(self.sel).encode()
        self.read.append(cmd)
        return next(iter(self.sel.values()), b"")

    def copy(self, cmd, input=None, **kw):
        assert cmd[0] == "wl-copy"
        self.copies.append((tuple(cmd), input))
        self.sel = {cmd[cmd.index("--type") + 1]: input}
        return types.SimpleNamespace(returncode=0)


def wl_backend(monkeypatch, clip):
    b = make(monkeypatch, "kde")
    monkeypatch.setattr(b, "_has", lambda tool: tool in ("wl-copy", "wl-paste"))
    monkeypatch.setattr(b, "terminal_paste_combo", lambda: None)
    monkeypatch.setattr(b, "keys", lambda combos: None)
    monkeypatch.setattr(b, "_run", clip.run)
    monkeypatch.setattr(subprocess, "run", clip.copy)
    monkeypatch.setattr(wl.time, "sleep", lambda s: None)
    monkeypatch.setattr(wl, "WlClipOwner", no_data_control)  # never the real clipboard of the machine running this
    return b


def no_data_control(offers):
    raise ClipOwnerError(UNSUPPORTED)


def test_wayland_marked_secret_is_cleared_not_restored(monkeypatch):
    clip = WlClip({SECRET_HINT: b"secret", "text/plain": PASSWORD})
    b = wl_backend(monkeypatch, clip)
    b.type_text("one\ntwo")
    assert clip.sel == {} and clip.cleared == 1
    assert [d for _, d in clip.copies] == [b"one", b"two"]
    assert len(clip.read) == 1  # the "still our text" check only
    assert b.take_clip_note() == SECRET_CLEARED


@pytest.mark.parametrize("help_text,flag", [(b"  -s, --sensitive\tMark as sensitive", True), (b"-s, --seat", False)])
def test_wayland_own_text_is_marked_sensitive_when_wl_copy_can(monkeypatch, help_text, flag):
    clip = WlClip({"text/plain": b"old"}, help_text)
    b = wl_backend(monkeypatch, clip)
    b.type_text("mine")
    mine, back = clip.copies
    assert mine[1] == b"mine" and ("--sensitive" in mine[0]) is flag
    assert back[1] == b"old" and "--sensitive" not in back[0]  # the user's own text is not a secret


def test_type_text_reply_says_the_secret_was_cleared(fake, monkeypatch):
    monkeypatch.setattr(fake, "type_text", lambda text: setattr(fake, "clip_note", SECRET_CLEARED))
    assert "typed 2 characters; clipboard held a secret and was cleared" in server.type_text("hi")
    monkeypatch.setattr(fake, "type_text", lambda text: None)
    assert "secret" not in server.type_text("hi")


def test_failed_paste_still_says_the_secret_was_cleared(fake, monkeypatch):
    def fail(text):
        fake.clip_note = SECRET_CLEARED
        raise BackendError("xdotool: boom")
    monkeypatch.setattr(fake, "type_text", fail)
    with pytest.raises(BackendError, match="boom; clipboard held a secret and was cleared"):
        server.type_text("hi")
