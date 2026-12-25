"""X11 release_all (shutdown during a drag) and capability flags."""
import subprocess

from desktop_control.backends import x11
from desktop_control.backends.x11 import X11Backend


def bare():
    return X11Backend.__new__(X11Backend)


def test_flags():
    assert X11Backend.doctor_covers_takeover is True
    assert X11Backend.cursor_is_real is True and X11Backend.active_is_known is True


def test_release_all_releases_everything_and_never_raises(monkeypatch):
    sent = []

    def fake_run(cmd, **kw):
        sent.append(tuple(cmd))
        raise subprocess.TimeoutExpired(cmd, 1) if cmd[-1] == "2" else FileNotFoundError()
    monkeypatch.setattr(x11.subprocess, "run", fake_run)
    bare().release_all()
    assert {("xdotool", "mouseup", b) for b in "123"} <= set(sent)
    assert {("xdotool", "keyup", k) for k in ("ctrl", "alt", "shift", "super")} <= set(sent)
