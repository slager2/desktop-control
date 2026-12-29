"""Backend selection table: platform_name() and detect() under fabricated environments."""
from __future__ import annotations

import sys
import types

import pytest

from desktop_control import backends
from desktop_control.backends import BackendError

ENV = ("DESKTOP_BACKEND", "XDG_SESSION_TYPE", "WAYLAND_DISPLAY", "DISPLAY")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(sys, "platform", "linux")


def setenv(monkeypatch, **env):
    for k, v in env.items():
        monkeypatch.setenv(k, v)


@pytest.mark.parametrize("platform,env,expected", [
    ("linux", {}, "x11"),
    ("linux", {"DISPLAY": ":0"}, "x11"),
    ("linux", {"WAYLAND_DISPLAY": "wayland-0"}, "wayland"),
    # XWayland: DISPLAY is set too, but native Wayland apps are out of reach for X11 tools
    ("linux", {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}, "wayland"),
    ("linux", {"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0"}, "wayland"),
    ("linux", {"XDG_SESSION_TYPE": "wayland"}, "wayland"),
    # an explicit X11 session wins over a stray WAYLAND_DISPLAY
    ("linux", {"XDG_SESSION_TYPE": "x11", "WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}, "x11"),
    ("linux", {"XDG_SESSION_TYPE": "X11", "WAYLAND_DISPLAY": "wayland-0"}, "x11"),
    ("linux", {"XDG_SESSION_TYPE": "tty", "WAYLAND_DISPLAY": "wayland-0"}, "wayland"),
    ("linux", {"XDG_SESSION_TYPE": "tty"}, "x11"),
    # DESKTOP_BACKEND overrides everything
    ("linux", {"DESKTOP_BACKEND": "x11", "XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "w"}, "x11"),
    ("linux", {"DESKTOP_BACKEND": "Wayland", "XDG_SESSION_TYPE": "x11"}, "wayland"),
    ("win32", {"DESKTOP_BACKEND": "x11"}, "x11"),
    ("win32", {}, "windows"),
    ("win32", {"WAYLAND_DISPLAY": "w", "XDG_SESSION_TYPE": "x11"}, "windows"),
    ("darwin", {}, "macos"),
    ("darwin", {"DISPLAY": ":0"}, "macos"),
])
def test_platform_name(monkeypatch, platform, env, expected):
    monkeypatch.setattr(sys, "platform", platform)
    setenv(monkeypatch, **env)
    assert backends.platform_name() == expected


@pytest.mark.parametrize("name,module,cls", [
    ("x11", "x11", "X11Backend"),
    ("wayland", "wayland", "WaylandBackend"),
    ("windows", "windows", "WindowsBackend"),
    ("macos", "macos", "MacBackend"),
])
def test_detect_instantiates_the_chosen_backend(monkeypatch, name, module, cls):
    fake = types.ModuleType(f"desktop_control.backends.{module}")
    made = type(cls, (), {"__init__": lambda self: None})
    setattr(fake, cls, made)
    monkeypatch.setitem(sys.modules, f"desktop_control.backends.{module}", fake)
    monkeypatch.setenv("DESKTOP_BACKEND", name)
    assert isinstance(backends.detect(), made)


def test_detect_rejects_unknown_backend(monkeypatch):
    monkeypatch.setenv("DESKTOP_BACKEND", "beos")
    with pytest.raises(BackendError, match="beos"):
        backends.detect()


def test_a_machine_without_a_screen_is_told_about_the_hidden_one(monkeypatch, tmp_path):
    monkeypatch.setattr(backends.deps, "X_SOCKETS", str(tmp_path))
    with pytest.raises(BackendError, match="no screen.*DESKTOP_SCREEN=hidden"):
        backends.detect()
