"""X11 release_all, capability flags and doctor rows (ok True/False/None = not verified)."""
import types

import pytest

from desktop_control.backends import x11
from desktop_control.backends.x11 import X11Backend


def bare():
    b = X11Backend.__new__(X11Backend)
    b._idle, b._sys_py = (lambda: 5), "/usr/bin/python3"
    return b


def doctor_env(monkeypatch, a11y_out="(<true>,)\n", a11y_rc=0, moves=None):
    from PIL import Image
    calls = []

    def fake_sub_run(cmd, **kw):
        calls.append(tuple(cmd))
        if cmd[0] == "gdbus":
            return types.SimpleNamespace(returncode=a11y_rc, stdout=a11y_out.encode(), stderr=b"")
        return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
    monkeypatch.setattr(x11.subprocess, "run", fake_sub_run)
    monkeypatch.setattr(x11.shutil, "which", lambda t: f"/usr/bin/{t}")
    b = bare()
    monkeypatch.setattr(b, "monitors", lambda: [{"left": 0, "top": 0, "width": 100, "height": 100}] * 2)
    monkeypatch.setattr(b, "grab", lambda *a: Image.new("RGB", (32, 32)))
    pos = [(50, 50)]
    moved = []

    def move(x, y):
        moved.append((x, y))
        if moves is None or moves:
            pos[0] = (x, y)
    monkeypatch.setattr(b, "move", move)
    monkeypatch.setattr(b, "cursor", lambda: pos[0])
    monkeypatch.setattr(x11.time, "sleep", lambda s: None)
    return b, calls, moved


def rows(b, **kw):
    out = b.doctor(**kw)
    assert all(len(r) == 3 and r[1] in (True, False, None) for r in out)
    return {n: (ok, d) for n, ok, d in out}


def test_doctor_atspi_enabled_row(monkeypatch):
    b, calls, _ = doctor_env(monkeypatch)
    r = rows(b)
    key = next(k for k in r if "IsEnabled" in k or "enabled" in k.lower())
    assert r[key][0] is True
    assert any(c[0] == "gdbus" and "org.a11y.Status" in c and "IsEnabled" in c for c in calls)
    b, _, _ = doctor_env(monkeypatch, a11y_out="(<false>,)\n")
    assert rows(b)[key][0] is False and "gsettings" in rows(b)[key][1]


def test_doctor_mouse_not_probed_by_default(monkeypatch):
    monkeypatch.delenv("DESKTOP_DOCTOR_PROBE", raising=False)
    b, _, moved = doctor_env(monkeypatch)
    r = rows(b)
    mouse = next(k for k in r if "mouse" in k)
    assert r[mouse][0] is None and moved == []


@pytest.mark.parametrize("how", ["param", "env"])
def test_doctor_mouse_probe_moves_and_returns(monkeypatch, how):
    b, _, moved = doctor_env(monkeypatch)
    if how == "env":
        monkeypatch.setenv("DESKTOP_DOCTOR_PROBE", "1")
        r = rows(b)
    else:
        monkeypatch.delenv("DESKTOP_DOCTOR_PROBE", raising=False)
        r = rows(b, probe_mouse=True)
    mouse = next(k for k in r if "mouse" in k)
    assert r[mouse][0] is True
    assert moved == [(60, 50), (50, 50)]  # 10 px away and back


def test_doctor_mouse_probe_detects_stuck_pointer(monkeypatch):
    b, _, moved = doctor_env(monkeypatch, moves=[])
    r = rows(b, probe_mouse=True)
    mouse = next(k for k in r if "mouse" in k)
    assert r[mouse][0] is False and moved[-1] == (50, 50)


def test_doctor_reports_idle_detector(monkeypatch):
    b, _, _ = doctor_env(monkeypatch)
    assert any("human detector" in k for k in rows(b))
