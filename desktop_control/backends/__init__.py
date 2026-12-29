"""Pick the backend for this machine.

Decision order (first match wins):
  1. DESKTOP_BACKEND=x11|wayland|windows|macos overrides everything.
  2. sys.platform win32 -> windows, darwin -> macos.
  3. XDG_SESSION_TYPE=x11 -> x11 (an explicit X session wins even if WAYLAND_DISPLAY leaked in).
  4. XDG_SESSION_TYPE=wayland, or WAYLAND_DISPLAY set -> wayland, even when DISPLAY is set too:
     that DISPLAY is XWayland, and X11 tools there see only XWayland windows and cannot inject
     input into native Wayland apps.
  5. otherwise x11.
"""
from __future__ import annotations

import os
import sys

from .. import deps
from .base import Backend, BackendError

__all__ = ["Backend", "BackendError", "detect", "platform_name"]


def platform_name() -> str:
    forced = os.environ.get("DESKTOP_BACKEND", "").strip().lower()
    if forced:
        return forced
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    session = os.environ.get("XDG_SESSION_TYPE", "").lower()
    if session == "x11":
        return "x11"
    if session == "wayland" or os.environ.get("WAYLAND_DISPLAY"):
        return "wayland"  # a DISPLAY here is XWayland: X11 tools cannot see or drive native Wayland apps
    return "x11"


def detect() -> Backend:
    name = platform_name()
    if name == "windows":
        from .windows import WindowsBackend
        return WindowsBackend()
    if name == "macos":
        from .macos import MacBackend
        return MacBackend()
    if name == "wayland":
        from .wayland import WaylandBackend
        be = WaylandBackend()
        if getattr(be, "compositor", "") == "gnome":
            from .gnome import GnomeBackend
            return GnomeBackend()
        return be
    if name == "x11":
        if not os.environ.get("DESKTOP_BACKEND") and not deps.screen(os.environ):
            raise BackendError(deps.NO_SCREEN)
        from .x11 import X11Backend
        return X11Backend()
    raise BackendError(f"unknown DESKTOP_BACKEND={name}")
