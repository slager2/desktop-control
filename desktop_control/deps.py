"""The system packages a Linux machine needs, and the one command that installs what is missing. The only list of them:
install.sh, plugin.sh, `doctor` and the error texts all ask here. Nothing is ever installed from here.

    python3 -I deps.py [hidden|window|mine]     prints what is missing and the command; code 3 if anything is

It runs before the venv exists, so: the standard library only, and no import of the package.
"""
from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys

MANAGERS = ("metacity", "marco", "xfwm4", "openbox", "muffin", "icewm")  # bg_screen.MANAGERS without their arguments
PACKAGES = {  # what: (apt, dnf, pacman)
    "python": ("python3", "python3", "python"),
    "venv": ("python3-venv", "", ""),
    "Xvfb": ("xvfb", "xorg-x11-server-Xvfb", "xorg-server-xvfb"),
    "Xephyr": ("xserver-xephyr", "xorg-x11-server-Xephyr", "xorg-server-xephyr"),
    "window-manager": ("metacity", "metacity", "metacity"),
    "dbus-daemon": ("dbus", "dbus-daemon", "dbus"),
    "at-spi": ("at-spi2-core", "at-spi2-core", "at-spi2-core"),
    "fonts": ("fonts-dejavu-core", "dejavu-sans-fonts", "ttf-dejavu"),
    "x11vnc": ("x11vnc", "x11vnc", "x11vnc"),
    "xdotool": ("xdotool", "xdotool", "xdotool"),
    "xclip": ("xclip", "xclip", "xclip"),
    "wmctrl": ("wmctrl", "wmctrl", "wmctrl"),
    "xprop": ("x11-utils", "xprop", "xorg-xprop"),
    "xwininfo": ("x11-utils", "xwininfo", "xorg-xwininfo"),
    "libXss": ("libxss1", "libXScrnSaver", "libxss"),
    "gdbus": ("libglib2.0-bin", "glib2", "glib2"),
    "wl-copy": ("wl-clipboard", "wl-clipboard", "wl-clipboard"),
    "wl-paste": ("wl-clipboard", "wl-clipboard", "wl-clipboard"),
    "ydotool": ("ydotool", "ydotool", "ydotool"),
    "grim": ("grim", "grim", "grim"),
    "gtk-launch": ("libgtk-3-bin", "gtk3", "gtk3"),
    "xdg-open": ("xdg-utils", "xdg-utils", "xdg-utils"),
    "pyatspi": ("python3-pyatspi at-spi2-core", "python3-pyatspi at-spi2-core gobject-introspection",  # its DBus typelib
                "python-atspi at-spi2-core"),
    "GTK": ("python3-gi gir1.2-gtk-3.0", "python3-gobject gtk3", "python-gobject gtk3"),
    "gstreamer": ("python3-gi gir1.2-gstreamer-1.0 gstreamer1.0-pipewire gstreamer1.0-plugins-base",  # pictures on GNOME
                  "python3-gobject gstreamer1 pipewire-gstreamer gstreamer1-plugins-base",
                  "python-gobject gstreamer gst-plugin-pipewire gst-plugins-base"),
    "libGL": ("libgl1", "libglvnd-glx", "libglvnd"),  # OCR (opencv) does not load without it
}
X11 = ("xdotool", "xclip", "wmctrl", "xprop", "xwininfo", "gdbus", "gtk-launch", "xdg-open", "pyatspi", "libXss", "libGL")
OWN = ("window-manager", "dbus-daemon", "at-spi", "fonts")
NEEDS = {"hidden": ("Xvfb", *OWN, *X11), "window": ("Xephyr", *OWN, *X11), "x11": X11, "": X11,
         "wayland": ("wl-copy", "wl-paste", "gtk-launch", "xdg-open", "pyatspi", "libGL")}
LIBRARIES = {"libXss": "libXss.so.1", "libGL": "libGL.so.1"}
OS_RELEASE = "/etc/os-release"
X_SOCKETS = "/tmp/.X11-unix"
FAMILIES = {"debian": 0, "ubuntu": 0, "fedora": 1, "rhel": 1, "arch": 2}
INDEXES = {0: "/var/lib/apt/lists", 2: "/var/lib/pacman/sync"}  # empty in a fresh container: nothing can be installed yet
NO_SCREEN = ("there is no screen on this machine (no DISPLAY, no Wayland session). On a server give the agent a hidden screen "
             "of its own: DESKTOP_SCREEN=hidden in the settings of the MCP server (install.sh --screen hidden)")


def screen(env) -> str:
    """Where the agent will work: hidden, window, wayland, x11, or "" if there is no screen at all."""
    own = env.get("DESKTOP_SCREEN", "").strip().lower()
    if own in ("hidden", "window"):
        return own
    session = env.get("XDG_SESSION_TYPE", "").lower()
    if session == "wayland" or session != "x11" and env.get("WAYLAND_DISPLAY"):
        return "wayland"
    try:
        sockets = any(n.startswith("X") for n in os.listdir(X_SOCKETS))
    except OSError:
        sockets = False
    return "x11" if env.get("DISPLAY") or sockets else ""


def missing(where: str, env=None) -> list[str]:
    """Names from PACKAGES that this machine lacks for that screen."""
    env = os.environ if env is None else env
    names = list(NEEDS[where])
    if where == "wayland":
        desktop = env.get("XDG_CURRENT_DESKTOP", "").lower()
        if "gnome" in desktop:  # Mutter itself gives input and the clipboard
            names = ["gstreamer", *(n for n in names if n not in ("wl-copy", "wl-paste"))]
        elif "cosmic" not in desktop and not shutil.which("wtype"):  # COSMIC goes through /dev/uinput, apt's ydotool is no use there
            names.append("ydotool")
    if where in ("hidden", "window") and env.get("DESKTOP_VIEW", "").strip().lower() in ("watch", "control"):
        names.append("x11vnc")
    return [n for n in names if not _have(n)]


def _have(name: str) -> bool:
    if name == "window-manager":
        return any(shutil.which(m) for m in MANAGERS)
    if name in LIBRARIES:
        return _library(LIBRARIES[name])
    checks = {"fonts": _font, "at-spi": _a11y_launcher, "pyatspi": _pyatspi, "gstreamer": _gstreamer}
    return checks[name]() if name in checks else shutil.which(name) is not None


def _library(name: str) -> bool:
    try:
        ctypes.CDLL(name)
        return True
    except OSError:
        return False


def _font() -> bool:
    home = os.path.expanduser("~")
    return any(f.endswith((".ttf", ".otf", ".ttc"))
               for d in ("/usr/share/fonts", "/usr/local/share/fonts", f"{home}/.fonts", f"{home}/.local/share/fonts")
               for _, _, files in os.walk(d) for f in files)


def _a11y_launcher() -> bool:
    return any(os.access(p, os.X_OK) for p in ("/usr/libexec/at-spi-bus-launcher", "/usr/lib/at-spi2-core/at-spi-bus-launcher",
                                               "/usr/lib/at-spi-bus-launcher"))


def _pyatspi() -> bool:
    return _system_python("import pyatspi")


def _gstreamer() -> bool:
    return _system_python("import gi; gi.require_version('Gst', '1.0'); from gi.repository import Gst; Gst.init(None); "
                          "assert Gst.ElementFactory.find('pipewiresrc') and Gst.ElementFactory.find('appsink')")


def _system_python(code: str) -> bool:
    try:
        return subprocess.run([os.environ.get("DESKTOP_SYSTEM_PYTHON", "/usr/bin/python3"), "-I", "-c", code],
                              capture_output=True, stdin=subprocess.DEVNULL, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _family() -> tuple[int | None, str]:
    """(column of PACKAGES or None, the distro's own name)."""
    found = {}
    try:
        with open(OS_RELEASE, encoding="utf-8") as f:
            for line in f:
                key, _, value = line.strip().partition("=")
                found[key] = value.strip("\"'").lower()
    except OSError:
        pass
    ids = [found.get("ID", ""), *found.get("ID_LIKE", "").split()]
    return next((FAMILIES[i] for i in ids if i in FAMILIES), None), ids[0] or "this system"


def command(names: list[str], fresh: bool | None = None) -> str:
    """One line to copy that installs these; "" if the distro is not known or nothing is needed.
    fresh: update the package lists first (by default only if there are none yet)."""
    family, _ = _family()
    if family is None:
        return ""
    packages = list(dict.fromkeys(p for n in names for p in PACKAGES[n][family].split()))
    if not packages:
        return ""
    if fresh is None:
        try:
            fresh = family in INDEXES and not any(e.name not in ("partial", "lock", "auxfiles") for e in os.scandir(INDEXES[family]))
        except OSError:
            fresh = True
    what = " ".join(packages)
    steps = [[*(["apt update"] if fresh else []), f"apt install {what} -y --no-install-recommends"],
             [f"dnf install {what} -y --setopt=install_weak_deps=False"],
             [f"pacman -S{'yu' if fresh else ''} --needed {what} --noconfirm"]][family]
    if os.geteuid() == 0:
        return " && ".join(steps)
    if shutil.which("sudo"):
        return " && ".join(f"sudo {s}" for s in steps)
    return f"su -c '{' && '.join(steps)}'"


def advice(names: list[str]) -> str:
    """What to do about these: the command, or the names alone for a distro we do not know."""
    line = command(names)
    if line:
        return line
    return f"no package names known for {_family()[1]}; in Debian they are: " + " ".join(dict.fromkeys(PACKAGES[n][0] for n in names))


def doctor(env=None) -> list[tuple[str, bool | None, str]]:
    if not sys.platform.startswith("linux"):
        return []
    env = os.environ if env is None else env
    gaps = missing(screen(env) or "hidden", env)
    if not gaps:
        return [("system packages", True, "nothing is missing")]
    return [("system packages", False, f"missing {' '.join(gaps)}. One command for all of it: {advice(gaps)}")]


def main(args: list[str]) -> int:
    env = dict(os.environ)
    if args and args[0] != "mine":
        env["DESKTOP_SCREEN"] = args[0]
    elif args:
        env.pop("DESKTOP_SCREEN", None)
    where = screen(env)
    if not where:
        print("No screen found here" + ("." if args else ": for a server choose --screen hidden."))
    gaps = missing(where if where or args else "hidden", env)
    try:
        import ensurepip  # noqa: F401
        import venv  # noqa: F401
    except ImportError:
        gaps.insert(0, "venv")
        if os.path.basename(os.path.realpath("/usr/bin/python3")) != (own := f"python3.{sys.version_info[1]}"):
            PACKAGES["venv"] = (f"{own}-venv", "", "")  # a second Python has a package of its own
    if not gaps:
        return 0
    print(f"Missing: {' '.join(gaps)}\nInstall them with this one command:\n\n  {advice(gaps)}\n")
    return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
