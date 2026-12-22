"""Pick the backend for this machine. Override with DESKTOP_BACKEND=x11|wayland|windows|macos."""
from __future__ import annotations

import os
import sys

from .base import Backend, BackendError

__all__ = ["Backend", "BackendError", "detect", "platform_name"]


def platform_name() -> str:
    forced = os.environ.get("DESKTOP_BACKEND")
    if forced:
        return forced
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    if os.environ.get("XDG_SESSION_TYPE") == "wayland" or (os.environ.get("WAYLAND_DISPLAY") and not os.environ.get("DISPLAY")):
        # XWayland apps are invisible to X11 tools from a Wayland session: use the Wayland backend.
        return "wayland"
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
        return WaylandBackend()
    if name == "x11":
        from .x11 import X11Backend
        return X11Backend()
    raise BackendError(f"неизвестный DESKTOP_BACKEND={name}")
