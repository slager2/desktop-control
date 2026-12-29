"""DESKTOP_VIEW: the human watches the agent's own screen over VNC and can step in (x11vnc, Linux).

Only the screen of DESKTOP_SCREEN, never the human's. x11vnc is started as one of that screen's processes and ends with it.
It listens on this machine only unless told otherwise, and always wants a password. The password lives in a file of
the screen's private folder and is never logged, returned by a tool or put on a command line; `desktop-control view`
tells the human how to connect. What the human does there comes in through XTEST like our own input, so the takeover
guard sees it as on a shared desktop.
"""
from __future__ import annotations

import getpass
import ipaddress
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import stat
import string
import sys
import tempfile
from pathlib import Path

from . import deps
from .backends.base import BackendError

VAR, LISTEN_VAR, FILE_VAR = "DESKTOP_VIEW", "DESKTOP_VIEW_LISTEN", "DESKTOP_VIEW_PASSWORD_FILE"
MODES = {"watch": "watch only", "control": "watch and control"}
PASSWORD, INFO = "vnc-password", "view.json"  # in the folder of the screen
FIRST_PORT, TUNNEL_PORT = 5900, 5999  # x11vnc takes the first free port; the human's end of the tunnel
LISTENING, CONNECTED = "0A", "01"  # states in /proc/net/tcp
PASSED_ON = ("PATH", "HOME", "LANG", "LD_LIBRARY_PATH", "DISPLAY", "XAUTHORITY")  # X11VNC_* variables can switch protection off


def mode(env) -> str:
    raw = (env.get(VAR) or "").strip().lower()
    if raw in ("", "0", "off", "no", "false"):
        return ""
    if raw not in MODES:
        raise BackendError(f'{VAR}="{raw}" is unknown: use watch (look only) or control (the human can step in), or remove it')
    return raw


def _listen(env) -> str:
    raw = (env.get(LISTEN_VAR) or "127.0.0.1").strip()
    try:
        return str(ipaddress.IPv4Address(raw))
    except ValueError:
        raise BackendError(f'{LISTEN_VAR}="{raw}" is wrong: use the IPv4 address to listen on, or remove it and use an SSH tunnel') from None


def _password(env) -> str:
    """The eight characters VNC uses: random, or from the human's file."""
    path = env.get(FILE_VAR)
    if not path:
        return "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(8))
    try:
        with open(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC), "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise BackendError(f"{FILE_VAR}: {path} is not a file")
            if st.st_uid != os.getuid() or st.st_mode & 0o077:
                raise BackendError(f"{FILE_VAR}: others can get at {path}: it must be yours, and chmod 600")
            line = f.readline(1000).rstrip(b"\r\n")
    except OSError as e:
        raise BackendError(f"{FILE_VAR}: cannot read {path}: {e.strerror}") from None
    if not re.fullmatch(rb"[!-~]{8,}", line):
        raise BackendError(f"{FILE_VAR}: the first line must have at least 8 characters, Latin letters, digits and signs without spaces")
    if line.startswith(b"#") or b"__" in line[:8]:  # x11vnc reads these as remarks and commands
        raise BackendError(f"{FILE_VAR}: the password must not start with # or have __ among its first 8 characters")
    return line[:8].decode()


def sockets(pid: int) -> list[tuple[str, str, int]]:
    """(state, local address, local port) of every TCP socket of a process."""
    own = set()
    for fd in Path(f"/proc/{pid}/fd").iterdir():
        try:
            own.add(os.readlink(fd))
        except OSError:
            pass
    out = []
    for table in ("tcp", "tcp6"):
        try:
            rows = Path(f"/proc/{pid}/net/{table}").read_text().splitlines()[1:]
        except FileNotFoundError:  # a kernel without IPv6
            continue
        for row in rows:
            w = row.split()
            if f"socket:[{w[9]}]" in own:
                addr, port = w[1].split(":")
                raw = b"".join(int(addr[i:i + 8], 16).to_bytes(4, sys.byteorder) for i in range(0, len(addr), 8))
                out.append((w[3], str(ipaddress.ip_address(raw)), int(port, 16)))
    return out


def check_locked(host: str, port: int) -> None:
    """Knock as a viewer would: the server must want a password and offer no way around it."""
    try:
        with socket.create_connection((host, port), 5) as s, s.makefile("rb") as f:
            if not f.read(12).startswith(b"RFB 003."):
                raise BackendError(f"no VNC server answers on {host}:{port}, so its password was not checked")
            s.sendall(b"RFB 003.008\n")
            offered = f.read((f.read(1) or b"\0")[0])
    except OSError as e:
        raise BackendError(f"the VNC server on {host}:{port} does not answer ({e}), so its password was not checked") from None
    if offered != b"\x02":
        raise BackendError(f"the VNC server on {host}:{port} does not insist on a password")


def program() -> str:
    """How the human calls desktop-control from any shell: over SSH it is seldom on the PATH."""
    script = Path(sys.executable).with_name("desktop-control")
    return shlex.quote(str(script)) if script.exists() else f"{shlex.quote(sys.executable)} -m desktop_control.cli"


class View:
    def __init__(self, env) -> None:
        """Reads the settings; raises on a wrong one, before anything is started."""
        self.mode, self.listen, self.password = mode(env), _listen(env), _password(env)
        if not shutil.which("x11vnc"):
            raise BackendError(f"{VAR} needs x11vnc: {deps.advice(['x11vnc'])}")
        self.proc, self.port, self._x = None, 0, None

    @property
    def host(self) -> str:
        """Where this machine itself reaches the server."""
        return "127.0.0.1" if self.listen == "0.0.0.0" else self.listen

    def start(self, screen, env: dict[str, str]) -> None:
        """Start x11vnc on the screen and make sure of where it listens and that it is locked. Raises otherwise."""
        folder = Path(screen.dir)
        _private(folder / PASSWORD, self.password + "\n")
        cmd = ["x11vnc", "-norc", "-safer", "-nocmds", "-passwdfile", str(folder / PASSWORD),
               "-listen", self.listen, "-autoport", str(FIRST_PORT),
               "-no6", "-rfbportv6", "-1",  # without either it also listens on every IPv6 address, whatever -listen says
               "-forever", "-shared", "-nolookup", "-desktop", "Claude's screen",
               "-nosel",  # the human's clipboard stays theirs
               "-repeat",  # by default it turns key repeat off, and the agent's held keys need it
               "-flag", "/proc/self/fd/{fd}"]
        line = screen._spawn_and_read(cmd + ["-viewonly"] * (self.mode == "watch"), {k: env[k] for k in PASSED_ON if k in env},
                                      "the VNC server x11vnc did not start")
        self.proc = screen.procs[-1]
        try:
            self.port = int(line.removeprefix("PORT="))
            doors = [s[1:] for s in sockets(self.proc.pid) if s[0] == LISTENING]
        except (ValueError, OSError):
            raise BackendError("the VNC server x11vnc did not start: it does not say where it listens") from None
        if doors != [(self.listen, self.port)]:
            found = ", ".join(f"{a} port {p}" for a, p in doors) or "nowhere"
            raise BackendError(f"the VNC server x11vnc was to listen on {self.listen} only, but listens on: {found}. It was closed")
        check_locked(self.host, self.port)
        _private(folder / INFO, json.dumps({"pid": self.proc.pid, "listen": self.listen, "port": self.port, "mode": self.mode}))

    def let_go(self) -> None:
        """Release what a viewer that went away in mid-press left down: a held key repeats forever, and the human would
        look busy for good. Only for a moment when nothing of ours is down."""
        try:
            if self.proc is None or any(s[0] == CONNECTED for s in sockets(self.proc.pid)):
                return
        except OSError:
            pass  # x11vnc is gone, and every viewer with it
        from .backends import xlib
        self._x = self._x or xlib.open_display()
        if self._x is None or not self._x.alive:
            return
        for b in self._x.pressed_buttons():
            self._x.button(b, False)
        for kc in self._x.pressed_keycodes():
            self._x.key(kc, False)
        self._x.sync()

    def doctor(self) -> tuple[str, bool | None, str]:
        if self.proc is None or self.proc.poll() is not None:
            return "view", False, "the VNC server has ended: nobody can watch. Reconnecting the MCP server starts it again"
        try:
            check_locked(self.host, self.port)
        except BackendError as e:
            return "view", False, str(e)
        return "view", True, (f"VNC on {self.listen}:{self.port}, {MODES[self.mode]}, with a password. "
                              f"How to connect, for the human to run: {program()} view")


def _private(path: Path, text: str) -> None:
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(text)


# ---------------- desktop-control view ----------------

USAGE = "usage: desktop-control view [--password [PID]]"


def places() -> list[str]:
    """Where the folders of screens are. An SSH session may have another TMPDIR than the server."""
    return list(dict.fromkeys((tempfile.gettempdir(), "/tmp")))


def sessions() -> dict[int, tuple[Path, dict]]:
    """Screens that can be watched now: process id of the server -> (folder, what INFO says)."""
    from .bg_screen import DIR_PREFIX, _running
    out = {}
    for place in places():
        for d in Path(place).glob(DIR_PREFIX + "*-*"):
            pid = d.name[len(DIR_PREFIX):].split("-")[0]
            try:
                st = d.lstat()
                if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
                    continue
                info = json.loads((d / INFO).read_text())
                if pid.isdigit() and all(_running(str(p)) for p in (pid, info["pid"])):
                    out[int(pid)] = (d, info)
            except (OSError, ValueError):
                pass
    return out


def view_command(args: list[str]) -> int:
    if args and (args[0] != "--password" or len(args) > 2):
        print(USAGE, file=sys.stderr)
        return 2
    found = sessions()
    if not found:
        print(f"no screen to watch now. The server needs DESKTOP_SCREEN and {VAR}, and the screen starts with the agent's first "
              "action. If it runs, ask the agent for `doctor`", file=sys.stderr)
        return 1
    if args:
        pid = next(iter(found)) if len(args) == 1 and len(found) == 1 else int(args[1]) if args[1:] and args[1].isdecimal() else 0
        if pid not in found:
            print("which one? desktop-control view --password PID, with PID one of: " + " ".join(map(str, found)), file=sys.stderr)
            return 1
        print((found[pid][0] / PASSWORD).read_text(), end="")
        return 0
    for pid, (_, info) in found.items():
        host = "127.0.0.1" if info["listen"] == "0.0.0.0" else info["listen"]
        print(f"The agent's screen (server process {pid}): VNC on {info['listen']}:{info['port']}, {MODES[info['mode']]}")
        if not ipaddress.ip_address(info["listen"]).is_loopback:
            print("  Others on the network can reach this address. VNC is not encrypted: the tunnel below is safer.")
        print(f"""  1. On your own computer (after the @: the address you use for this machine with ssh):
       ssh -N -L {TUNNEL_PORT}:{host}:{info['port']} {getpass.getuser()}@{socket.gethostname()}
  2. Open 127.0.0.1:{TUNNEL_PORT} in a VNC viewer.
  3. The password is printed by:
       {program()} view --password{f" {pid}" if len(found) > 1 else ""}
""")
    print(f"To stop the agent at once: {program()} stop")
    return 0
