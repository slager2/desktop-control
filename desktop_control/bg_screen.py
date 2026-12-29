"""DESKTOP_SCREEN: a screen of the agent's own, so that the human's mouse and keyboard stay theirs (Linux).

`window`: Xephyr, an ordinary window in which the human sees what the agent does. `hidden`: Xvfb, nothing to see;
works on a server without a screen. Both are a whole X server with a window manager and a D-Bus session of its own:
over the shared session bus a single-instance program would open its window on the human's screen.

The server points its own environment at the new screen, so every backend, helper and started program goes there.
It never falls back to the human's screen: if the own one is not there, that is an error.
"""
from __future__ import annotations

import ctypes
import os
import re
import secrets
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import deps, view
from .apps import is_chromium_like
from .backends.base import BackendError
from .desktop_entry import desktop_program, parse_exec

VAR, SIZE_VAR = "DESKTOP_SCREEN", "DESKTOP_SCREEN_SIZE"
TITLE = "Claude's screen"
DIR_PREFIX = "desktop-control-screen-"
SERVERS = {"window": "Xephyr", "hidden": "Xvfb"}
MANAGERS = (("metacity", "--composite"), ("marco", "--composite"), ("xfwm4",), ("openbox",), ("muffin",), ("icewm",))
A11Y_LAUNCHERS = ("/usr/libexec/at-spi-bus-launcher", "/usr/lib/at-spi2-core/at-spi-bus-launcher",
                  "/usr/lib/at-spi-bus-launcher")
FIREFOX_LIKE = re.compile(r"^(firefox|librewolf|waterfox|zen|floorp|thunderbird)(-(esr|bin|browser|beta|nightly|developer-edition))?$")
START_TIMEOUT = 10.0
START_CHECK = 1.5  # seconds a browser is watched after its start: without its sandbox Chrome gives up in under one
SANDBOX_VAR = "DESKTOP_BROWSER_SANDBOX"
SANDBOX_ADVICE = ("Use Firefox, or run the agent as a normal user on a machine that allows the sandbox. Only the human may switch it "
                  f"off, where the container itself is the protection: {SANDBOX_VAR}=off in the settings of the MCP server")
QUIT_TIME = 1.5  # seconds the programs get to end by themselves: Chrome writes its profile then
BUS_CONFIG = """<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <keep_umask/>
  <listen>unix:dir={dir}</listen>
  <servicedir>{dir}/services</servicedir>
  <standard_session_servicedirs/>
  <policy context="default">
    <allow send_destination="*" eavesdrop="true"/>
    <allow eavesdrop="true"/>
    <allow own="*"/>
  </policy>
</busconfig>
"""
# The human's keyring does not open here. Started all the same, it keeps the first GTK program waiting for 25 s.
MASKED_SERVICES = ("org.freedesktop.secrets", "org.gnome.keyring")
# Leftovers of the human's session. With any of them a program could talk to that session instead of ours.
FOREIGN = ("AT_SPI_BUS_ADDRESS", "SESSION_MANAGER", "WAYLAND_SOCKET", "NO_AT_BRIDGE", "GTK_IM_MODULE", "QT_IM_MODULE",
           "XMODIFIERS", "DESKTOP_STARTUP_ID", "XDG_ACTIVATION_TOKEN", "DBUS_STARTER_ADDRESS", "DBUS_STARTER_BUS_TYPE")
CLOSED = ("the agent's own screen was closed: the human closed its window, or it crashed. Its programs are closed too. "
          "Tell the human; reconnecting the MCP server opens a new one")


def mode(env) -> str:
    raw = (env.get(VAR) or "").strip().lower()
    if raw in ("", "0", "off", "no", "false"):
        return ""
    if raw not in SERVERS:
        raise BackendError(f'{VAR}="{raw}" is unknown: use window (you can watch) or hidden, or remove it')
    return raw


def size(env) -> str:
    raw = (env.get(SIZE_VAR) or "1366x768").strip().lower()
    m = re.fullmatch(r"(\d{3,4})x(\d{3,4})", raw)
    if not m or min(int(m[1]), int(m[2])) < 200:
        raise BackendError(f'{SIZE_VAR}="{raw}" is wrong: use WIDTHxHEIGHT, for example 1366x768')
    return raw


def inner_env(env, display: str, auth: str, bus: str) -> dict[str, str]:
    """The environment of everything on the own screen."""
    out = {k: v for k, v in env.items() if k not in FOREIGN}
    out.update(DISPLAY=display, XAUTHORITY=auth, DBUS_SESSION_BUS_ADDRESS=bus, XDG_SESSION_TYPE="x11", DESKTOP_BACKEND="x11",
               # toolkits try Wayland first, and without the variable libwayland opens "wayland-0"
               WAYLAND_DISPLAY="desktop-control-none", GDK_BACKEND="x11", QT_QPA_PLATFORM="xcb", SDL_VIDEODRIVER="x11",
               MOZ_ENABLE_WAYLAND="0", ELECTRON_OZONE_PLATFORM_HINT="x11",
               GVFS_DISABLE_FUSE="1")  # its mount point is the human's
    return out


def write_auth(path: Path) -> None:
    """An Xauthority file for whatever display number we get (FamilyWild), readable by the user only."""
    name, cookie = b"MIT-MAGIC-COOKIE-1", secrets.token_bytes(16)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(struct.pack(">HHH", 0xFFFF, 0, 0) + struct.pack(">H", len(name)) + name
                + struct.pack(">H", len(cookie)) + cookie)


# ---------------- programs that keep to one copy ----------------

def profiles_dir() -> Path:
    state = os.environ.get("XDG_STATE_HOME", "")
    return Path(state if os.path.isabs(state) else Path.home() / ".local/state") / "desktop-control/profiles"


def _program_at(argv: list[str]) -> tuple[list[str], int, str]:
    """(argv, index of the last word that names the program, "" | "flatpak" | "snap"): past env, `sh -c`, `flatpak run`
    and `snap run`. A shell line is taken apart if it is one simple command; its index is -1 if it is not."""
    i = 0
    while i < len(argv):
        base = os.path.basename(argv[i])
        if base == "env":
            i += 1
            while i < len(argv) and (argv[i].startswith("-") or "=" in argv[i]):
                i += 2 if argv[i] in ("-u", "--unset", "-C", "--chdir") else 1
        elif base in ("sh", "bash", "dash", "zsh", "ksh") and "-c" in argv[i + 1:i + 3]:
            j = argv.index("-c", i + 1) + 1
            line = argv[j] if j < len(argv) else ""
            if re.search(r"[;|&<>$`(){}\n]", line):
                return argv, -1, ""
            words = parse_exec(line)
            argv = argv[:i] + (["env"] if words and "=" in words[0] else []) + words[words[:1] == ["exec"]:]
        elif base in ("flatpak", "snap") and argv[i + 1:i + 2] == ["run"]:
            j = next((k for k in range(i + 2, len(argv)) if not argv[k].startswith("-")), -1)
            return argv, j, base
        else:
            return argv, i, "snap" if argv[i].startswith("/snap/") else ""
    return argv, -1, ""


def isolate(argv: list[str], profiles: Path, home: Path, did: str = "", accessibility: bool = False) -> list[str] | None:
    """argv of a browser or Electron app with a profile of its own; None for any other program. With the human's
    profile the running copy would open the window on their screen, and one started here would swallow theirs.
    did: the desktop id, which may name an app better than its program does."""
    whole, at, box = _program_at(list(argv))
    prog = whole[at] if at >= 0 else desktop_program(argv)
    base = os.path.basename(prog)
    short = re.split(r"[-_]v?\d|[-_]x86|\.appimage", base.lower())[0]  # Cursor-1.2-x86_64.AppImage
    firefox = any(FIREFOX_LIKE.match(n.lower().rsplit(".", 1)[-1]) for n in (base, short, did) if n)
    if not firefox and not any(is_chromium_like(n) for n in (prog, short, did) if n):
        return None
    if at < 0:
        raise BackendError(f"{did or base} is started by a shell script line, so it cannot get a profile of its own here: "
                           "use another browser")
    if box == "flatpak":
        folder = _claim(home / ".var/app" / base / "data/desktop-control")  # a sandbox sees only its own folders
    elif box == "snap":
        folder = _claim(home / "snap" / base.split(".")[0] / "common/desktop-control")
    else:
        folder = _claim(profiles / (short or base))
    if firefox:
        flags = ["--profile", str(folder)]
    else:
        flags = [f"--user-data-dir={folder}", "--password-store=basic", "--no-first-run", "--no-default-browser-check",
                 "--hide-crash-restore-bubble"]
        flags += ["--force-renderer-accessibility"] if accessibility else []
        if os.environ.get(SANDBOX_VAR, "").strip().lower() == "off":
            flags.append("--no-sandbox")
        elif os.geteuid() == 0:
            raise BackendError(f"{short or base} does not run as root with its sandbox on. {SANDBOX_ADVICE}")
        if _shm_size() < 512 << 20:  # 64 MB in a container: pages would crash. It uses /tmp then
            flags.append("--disable-dev-shm-usage")
    return whole[:at + 1] + flags + whole[at + 1:]  # right after the program: the rest may hold a "--"


def started(p: subprocess.Popen, name: str, flags: list[str]) -> None:
    """Raises if the browser ended at once: "launched" would be a lie. Code 0 is a launcher that has handed over."""
    try:
        code = p.wait(START_CHECK)
    except subprocess.TimeoutExpired:
        return
    if code:
        why = ""
        if any(f.startswith("--user-data-dir=") for f in flags) and "--no-sandbox" not in flags:
            why = f". In a container this is mostly its sandbox, which may not make namespaces there. {SANDBOX_ADVICE}"
        raise BackendError(f"{name} ended at once (code {code}): there will be no window{why}")


def _shm_size() -> int:
    try:
        return shutil.disk_usage("/dev/shm").total
    except OSError:
        return 0


browsers: list[subprocess.Popen] = []  # started with a profile of ours; Chrome hides its environment from /proc
_claimed: dict[Path, tuple[Path, int]] = {}  # wanted folder -> (the one we got, its lock held until we end)


def _claim(folder: Path) -> Path:
    """The folder, or folder-2, -3... while another server uses it: a shared profile would open our windows on its screen."""
    if folder in _claimed:
        return _claimed[folder][0]
    import fcntl
    for n in range(1, 21):
        d = folder if n == 1 else folder.with_name(f"{folder.name}-{n}")
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(d / ".desktop-control-lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            continue
        _claimed[folder] = (d, fd)
        return d
    raise BackendError(f"no free browser profile next to {folder}")


def default_app(target: str) -> str | None:
    """Desktop id of what opens this link or file by default."""
    try:
        if "://" in target:
            kind = "x-scheme-handler/" + target.split("://", 1)[0].lower()
        else:
            kind = _out("xdg-mime", "query", "filetype", target)
        did = _out("xdg-mime", "query", "default", kind) if kind else ""
    except (OSError, subprocess.SubprocessError):
        return None
    return did.split(";")[0].removesuffix(".desktop") or None


def _out(*cmd: str) -> str:
    p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
    return p.stdout.decode(errors="replace").strip()


# ---------------- the screen itself ----------------

class Screen:
    def __init__(self, env=None) -> None:
        self.env = os.environ if env is None else env
        self.procs: list[subprocess.Popen] = []  # the X server first
        self.dir: str | None = None
        self.kind = ""
        self.view: view.View | None = None  # DESKTOP_VIEW
        self._lock = threading.Lock()

    @property
    def on(self) -> bool:
        """Asked for. A value we do not know counts: start() refuses it."""
        try:
            return bool(mode(self.env))
        except BackendError:
            return True

    def start(self) -> None:
        """Bring the screen up and point self.env at it. Does nothing when not asked for."""
        kind, watched = mode(self.env), view.mode(self.env)
        if not kind:
            if watched:
                raise BackendError(f"{view.VAR} shows only a screen of the agent's own, never the human's: "
                                   f"set {VAR}=hidden or window too, or remove it")
            return
        if self.procs:
            return self.check()
        if not sys.platform.startswith("linux"):
            raise BackendError(f"{VAR} works on Linux only")
        dims = size(self.env)
        program = SERVERS[kind]
        manager = next((m for m in MANAGERS if shutil.which(m[0])), None)
        if manager is None or not all(shutil.which(p) for p in (program, "dbus-daemon", "xprop")):
            gaps = deps.missing(kind, self.env)
            raise BackendError(f"{VAR}={kind} needs {', '.join(gaps)}: {deps.advice(gaps)}")
        self.view = view.View(self.env) if watched else None
        self.kind = kind
        try:
            self._start(program, dims, manager)
        except BaseException:
            self.close()
            raise

    def _start(self, program: str, dims: str, manager: tuple[str, ...]) -> None:
        _sweep()
        self.dir = tempfile.mkdtemp(prefix=f"{DIR_PREFIX}{os.getpid()}-")
        auth = os.path.join(self.dir, "auth")
        write_auth(Path(auth))
        outer = dict(self.env)
        if program == "Xephyr":
            if not outer.get("DISPLAY"):
                from .backends.x11 import x11_env
                x11_env()
                outer = {**outer, **{k: os.environ[k] for k in ("DISPLAY", "XAUTHORITY") if k in os.environ}}
            args = ["-screen", dims, "-title", TITLE, "-no-host-grab"]
        else:
            args = ["-screen", "0", f"{dims}x24"]
        number = self._spawn_and_read([program, "-displayfd", "{fd}", *args, "-auth", auth, "-nolisten", "tcp", "-noreset"],
                                      outer, f"{program} did not start")
        inner = inner_env(self.env, f":{number}", auth, "")
        bus = self._spawn_and_read(["dbus-daemon", f"--config-file={self._bus_config()}", "--nofork", "--nopidfile", "--print-address={fd}"],
                                   {k: v for k, v in inner.items() if k != "DBUS_SESSION_BUS_ADDRESS"},
                                   "the D-Bus session did not start")
        inner["DBUS_SESSION_BUS_ADDRESS"] = bus
        launcher = next((p for p in A11Y_LAUNCHERS if os.access(p, os.X_OK)), None)
        if launcher:  # --a11y: on for this session only, the human's setting stays as it is
            self._spawn([launcher, "--launch-immediately", "--a11y=1"], inner)
        wm = self._spawn(list(manager), inner)
        self._wait_manager(wm, inner)
        if self.view:
            self.view.start(self, inner)
        for k in set(self.env) - set(inner):
            del self.env[k]
        self.env.update(inner)

    def _bus_config(self) -> str:
        services = Path(self.dir, "services")
        services.mkdir()
        for name in MASKED_SERVICES:
            (services / f"{name}.service").write_text(f"[D-BUS Service]\nName={name}\nExec=/bin/false\n")
        conf = Path(self.dir, "bus.conf")
        conf.write_text(BUS_CONFIG.format(dir=self.dir))
        return str(conf)

    def _quit_programs(self) -> None:
        """Let the programs of this screen end by themselves. Browsers first and by closing their windows, as a
        human would: they save their profile then. The rest gets SIGTERM, told by the cookie file, ours alone."""
        live = {str(p.pid) for p in browsers if p.poll() is None}
        browsers.clear()
        if live and shutil.which("wmctrl"):
            env = dict(self.env)
            try:
                rows = subprocess.run(["wmctrl", "-lp"], env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=1).stdout
                for row in rows.decode(errors="replace").splitlines():
                    w = row.split(None, 3)
                    if len(w) > 2 and w[2] in live:
                        subprocess.run(["wmctrl", "-ic", w[0]], env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=1)
            except (OSError, subprocess.SubprocessError):
                pass
            _wait_end(live)
        mark, ours = f"XAUTHORITY={self.dir}/auth".encode(), {os.getpid(), *(p.pid for p in self.procs)}
        found = set()
        for d in os.listdir("/proc"):
            try:
                if d.isdigit() and int(d) not in ours and (
                        d in live or mark in Path("/proc", d, "environ").read_bytes().split(b"\0")):
                    os.kill(int(d), signal.SIGTERM)
                    found.add(d)
            except OSError:
                pass
        _wait_end(found)

    def _spawn(self, cmd: list[str], env: dict[str, str], fds: tuple[int, ...] = ()) -> subprocess.Popen:
        p = subprocess.Popen(cmd, env=env, pass_fds=fds, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True, preexec_fn=_die_with_us)
        self.procs.append(p)
        return p

    def _spawn_and_read(self, cmd: list[str], env: dict[str, str], failed: str) -> str:
        """Start a server that writes one line to a descriptor when it is ready; that line."""
        r, w = os.pipe()
        try:
            try:
                p = self._spawn([a.replace("{fd}", str(w)) for a in cmd], env, (w,))
            finally:
                os.close(w)
            got, end = b"", time.monotonic() + START_TIMEOUT
            while not got.endswith(b"\n"):
                left = end - time.monotonic()
                if left <= 0 or not select.select([r], [], [], left)[0]:
                    raise BackendError(f"{failed} within {START_TIMEOUT:.0f} s")
                chunk = os.read(r, 4096)
                if not chunk:
                    why = "" if cmd[0] != "Xephyr" or env.get("DISPLAY") else ": there is no screen to show its window on, use hidden"
                    raise BackendError(f"{failed} (code {p.wait(2) if p.poll() is None else p.returncode}){why}")
                got += chunk
            return got.decode().strip()
        except subprocess.TimeoutExpired:
            raise BackendError(failed) from None
        finally:
            os.close(r)

    def _wait_manager(self, wm: subprocess.Popen, env: dict[str, str]) -> None:
        end = time.monotonic() + START_TIMEOUT
        while time.monotonic() < end and wm.poll() is None:
            p = subprocess.run(["xprop", "-root", "_NET_SUPPORTING_WM_CHECK"], env=env, stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=5)
            if b"0x" in p.stdout:
                return
            time.sleep(0.05)
        raise BackendError(f"the window manager {wm.args[0]} did not start on the own screen")

    def check(self) -> None:
        """Raises once the screen is gone: the tools must not touch a dead display, nor the human's."""
        if self.procs and self.procs[0].poll() is not None:
            raise BackendError(CLOSED)

    @property
    def alive(self) -> bool:
        return bool(self.procs) and self.procs[0].poll() is None

    def let_go(self) -> None:
        """For the start of a tool: see View.let_go."""
        if self.view and self.alive:
            self.view.let_go()

    def close(self) -> None:
        """End the screen with all that runs on it."""
        if self.alive and self.dir:
            self._quit_programs()
        with self._lock:
            procs, self.procs = self.procs, []
            folder, self.dir = self.dir, None
        for p in reversed(procs):
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)
        for p in procs:
            try:
                p.wait(1)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
        if folder:
            shutil.rmtree(folder, ignore_errors=True)

    def doctor(self) -> list[tuple[str, bool | None, str]]:
        if not self.on:
            return []
        if not self.alive:
            return [("own screen", False, "not running")]
        seen = f'the window "{TITLE}"' if self.kind == "window" else "hidden"
        return [("own screen", True, f'{seen}, DISPLAY={self.env.get("DISPLAY")}: the human\'s screen is not touched'),
                *([self.view.doctor()] if self.view else [])]


try:
    _prctl = ctypes.CDLL(None).prctl if sys.platform.startswith("linux") else None
except (OSError, AttributeError):
    _prctl = None


def _wait_end(pids: set[str]) -> None:
    end = time.monotonic() + QUIT_TIME
    while time.monotonic() < end and any(_running(d) for d in pids):
        time.sleep(0.05)


def _running(pid: str) -> bool:
    try:
        return Path("/proc", pid, "stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return False


def _sweep() -> None:
    """Remove what servers that were killed left behind: their folders carry their process id."""
    for d in Path(tempfile.gettempdir()).glob(DIR_PREFIX + "*-*"):
        pid = d.name[len(DIR_PREFIX):].split("-")[0]
        try:
            if pid.isdigit() and not os.path.exists(f"/proc/{pid}") and d.lstat().st_uid == os.getuid() and not d.is_symlink():
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass


def _die_with_us() -> None:
    """In the child: end when the server ends, even if that is killed (PR_SET_PDEATHSIG)."""
    if _prctl is not None:
        _prctl(1, signal.SIGTERM)
