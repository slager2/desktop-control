"""The server's side of the agent's cursor (drawn by cursor_overlay.py). Off unless DESKTOP_CURSOR=1.

Promises to the server: nothing here raises, and only hide() waits, at most HIDE_TIMEOUT. A helper that is
missing, hung or dead means no cursor, never a failed tool; it is restarted at most every RESTART_AFTER s.

The cursor must not get into the agent's own pictures. Way B, always right: hide before the first grab of
a series, show after it. Way A, KWin only: excludeFromCapture, believed only after a marker was seen in a
picture without it and was gone with it (see probe_exclusion).
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import threading
import time

from . import cursor_overlay as O

HIDE_TIMEOUT = 0.15
RESTART_AFTER = 30.0
WRAPPED = ("grab", "move", "click", "scroll", "a11y_act", "a11y_set_text")
_INTS = {"size": (34, 20, 64), "glow": (40, 0, 100), "trail": (50, 0, 100)}


def read_settings(env) -> tuple[dict, list[str]]:
    """(settings, complaints). A wrong value gives the default and a complaint for doctor."""
    s = {"on": env.get("DESKTOP_CURSOR", "").strip().lower() in ("1", "true", "yes", "on"),
         "shape": "shard", "color": "#14c8a8", "label": "", **{k: v[0] for k, v in _INTS.items()}}
    bad = []

    def take(key, ok, value, allowed):
        raw = env.get(f"DESKTOP_CURSOR_{key.upper()}")
        if raw is None or raw == "":
            return
        if ok(raw):
            s[key] = value(raw)
        else:
            bad.append(f"DESKTOP_CURSOR_{key.upper()}: {allowed}, using {s[key] or 'no label'}")
    take("shape", lambda v: v.lower() in O.SHAPES, str.lower, "one of " + ", ".join(O.SHAPES))
    take("color", lambda v: re.fullmatch(r"#[0-9a-fA-F]{6}", v), str.lower, "a color like #14c8a8")
    for k, (_, lo, hi) in _INTS.items():
        take(k, lambda v, lo=lo, hi=hi: re.fullmatch(r"[0-9]{1,3}", v) and lo <= int(v) <= hi, int, f"a number from {lo} to {hi}")
    take("label", lambda v: len(v) <= 16 and v.isprintable(), str, "up to 16 printable characters")
    return s, bad


class AgentCursor:
    def __init__(self, env=None, command: list[str] | None = None, clock=time.monotonic):
        self.conf, self.bad = read_settings(os.environ if env is None else env)
        self.on = self.conf.pop("on")
        self.command, self.clock = command, clock
        self.proc: subprocess.Popen | None = None
        self.ready = self.fatal = self.closed = False
        self.error = ""
        self.started = -RESTART_AFTER
        self.kind = ""             # the backend's name
        self.be = self.raw_grab = None
        self.excluded, self.proven = False, None  # way A holds for this screenshot method
        self.defer = lambda fn: None  # the server puts work on its tool thread
        self.cond = threading.Condition()
        self.answers: dict[int, bool] = {}
        self.n = 0
        self.series = self.calls = 0
        self.hidden_now = False
        self.failed = False
        self.last: dict[str, dict] = {}  # the latest move and state, for a helper that starts later

    # ---- helper process ----
    @property
    def usable(self) -> bool:
        return self.on and not self.fatal and not self.closed and self.kind in ("x11", "wayland")

    def start(self) -> None:
        if not self.usable or self.proc is not None or self.clock() - self.started < RESTART_AFTER:
            return
        self.started = self.clock()
        env = {**os.environ, "NO_AT_BRIDGE": "1", "GDK_SCALE": "1", "GDK_BACKEND": self.kind}
        cmd = self.command or [os.environ.get("DESKTOP_SYSTEM_PYTHON", "/usr/bin/python3"), "-I", O.__file__]
        try:
            self.proc = p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                             bufsize=0, start_new_session=True, env=env)
            os.set_blocking(p.stdin.fileno(), False)
        except OSError as e:
            self.error, self.fatal = f"cannot start the helper: {e.strerror or e}", True
            return
        self._write(p, self.conf)
        threading.Thread(target=self._read, args=(p,), daemon=True, name="agent-cursor").start()

    def _read(self, p) -> None:
        for line in p.stdout:
            try:
                m = json.loads(line)
            except ValueError:
                continue
            with self.cond:
                if "error" in m:
                    self.error, self.fatal = str(m["error"]), True
                elif "ready" in m and p is self.proc:
                    self.ready, self.error = True, ""
                    if self.series:  # a picture is being taken right now: come in hidden
                        self._write(p, {"cmd": "hide", "id": 0})
                        self.hidden_now = True
                    for old in self.last.values():
                        self._write(p, old)
                    self.defer(self._introduce)
                for key, ok in (("hidden", True), ("done", True), ("failed", False)):
                    if key in m:
                        self.answers[m[key]] = ok
                self.cond.notify_all()
        p.wait()
        with self.cond:
            if p is self.proc:
                self._forget()
            self.cond.notify_all()

    def _forget(self) -> None:
        self.proc, self.ready, self.excluded, self.hidden_now = None, False, False, False

    def _write(self, p, obj: dict) -> bool:
        """One line, never blocking (a line below 4 KB goes into a pipe whole or not at all)."""
        try:
            return bool(os.write(p.stdin.fileno(), json.dumps(obj).encode() + b"\n"))
        except (OSError, ValueError):
            return False

    def send(self, cmd: str, **kw) -> bool:
        """Tell the helper; a full pipe means it hangs, then the message is lost."""
        if not self.usable:
            return False
        obj = {"cmd": cmd, **kw}
        if cmd in ("move", "state"):
            self.last[cmd] = obj
        elif cmd == "click":
            self.last["move"] = {"cmd": "move", "x": kw["x"], "y": kw["y"]}
        with self.cond:
            p = self.proc if self.ready else None
            sent = p is not None and self._write(p, obj)
        if not sent:
            self.start()
        return sent

    def ask(self, cmd: str, timeout: float, **kw) -> bool:
        """Send and wait for the answer. False: no answer in time, or a refusal."""
        with self.cond:
            self.n += 1
            n, p = self.n, self.proc
            if not self.ready or p is None or not self._write(p, {"cmd": cmd, "id": n, **kw}):
                return False
            self.cond.wait_for(lambda: n in self.answers or p is not self.proc, timeout)
            return self.answers.pop(n, False)

    def kill(self) -> None:
        with self.cond:
            p = self.proc
            self._forget()
        if p is not None:
            p.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                p.wait(timeout=1)

    def close(self) -> None:
        """The client is gone: a last tick mark; the helper leaves by itself."""
        if self.closed:
            return
        self.send("state", state="done")
        self.closed = True
        p = self.proc
        if p is not None:
            with contextlib.suppress(OSError):
                p.stdin.close()

    # ---- pictures ----
    def is_excluded(self) -> bool:
        return self.excluded and getattr(self.be, "_shot_method", None) == self.proven

    def _hide(self) -> None:
        if self.hidden_now or not self.ready or self.is_excluded():
            return
        if self.excluded:  # another way of taking pictures: prove it again when there is time
            self.excluded = False
            self.defer(self.probe_exclusion)
        if self.ask("hide", HIDE_TIMEOUT):
            self.hidden_now = True
        elif self.ready:
            self.kill()
            time.sleep(0.03)  # the compositor drops the surface of a dead client in its next frame

    @contextlib.contextmanager
    def one_series(self):
        """All grabs inside hide the cursor once; it comes back at the end, also after an error."""
        self.series += 1
        try:
            yield
        finally:
            self.series -= 1
            if not self.series and self.hidden_now:
                self.hidden_now = False
                self.send("show")

    def _introduce(self) -> None:
        """On the tool thread, once the helper is up: where the pointer is, and way A on KWin."""
        try:
            if "move" not in self.last and getattr(self.be, "cursor_is_real", False):
                x, y = self.be.cursor()
                self.send("move", x=x, y=y)
        except Exception:
            pass
        self.probe_exclusion()

    def probe_exclusion(self) -> None:
        """Way A, by experiment and not by version: the marker must be in a picture taken before KWin was
        asked, else its absence afterwards proves nothing."""
        self.excluded = False
        be = self.be
        try:
            if getattr(be, "compositor", "") != "kde" or be._shot_methods()[:1] != ["spectacle"]:
                return  # a portal could open a dialog just for this
            m = be.monitors()[1]
            x, y, s = m["left"] + 48, m["top"] + 48, O.MARKER_SIZE

            def seen() -> bool:
                img = self.raw_grab(x, y, s, s).convert("RGB")
                near = 0
                for i, want in enumerate(O.MARKER):
                    got = img.getpixel((s // 4 + i % 2 * s // 2, s // 4 + i // 2 * s // 2))
                    near += all(abs(a - b) < 60 for a, b in zip(got, want))
                return near >= 3
            try:
                if (self.ask("marker", 1.0, at=[x, y]) and seen() and self.ask("exclude", 5.0)
                        and self.ask("marker", 1.0, at=[x, y])):
                    self.excluded = not seen()
                    self.proven = getattr(be, "_shot_method", None)
            finally:
                self.ask("marker", 1.0, at=None)
        except Exception:
            self.excluded = False

    # ---- what the tools do ----
    def attach(self, be) -> None:
        """Watch the backend's pointer actions and pictures (this instance only)."""
        self.be, self.kind = be, getattr(be, "name", "")
        if not self.usable:
            return
        self.raw_grab = be.grab

        def center(it):
            return it["x"] + it.get("w", 0) // 2, it["y"] + it.get("h", 0) // 2

        def grab(*a, **kw):
            with self.one_series():
                self._hide()
                return self.raw_grab(*a, **kw)

        def pointer(name, cmd):
            real = getattr(be, name)

            def run(x, y, *a, **kw):
                self.send(cmd, x=x, y=y)
                return real(x, y, *a, **kw)
            return run

        def element(name, cmd):
            real = getattr(be, name)

            def run(window, item, *a, **kw):
                with contextlib.suppress(Exception):
                    x, y = center(item)
                    self.send(cmd, x=x, y=y)
                return real(window, item, *a, **kw)
            return run
        be.grab = grab
        be.move, be.scroll = pointer("move", "move"), pointer("scroll", "move")
        be.click = pointer("click", "click")
        be.a11y_act, be.a11y_set_text = element("a11y_act", "click"), element("a11y_set_text", "move")

    @contextlib.contextmanager
    def tool(self, paused=lambda: False):
        """Around every tool call. Steps of a batch belong to the batch."""
        if not self.usable:
            yield
            return
        self.calls += 1
        if self.calls == 1:
            self.failed = False
            self.start()
            self.send("state", state="work")
        try:
            yield
        except BaseException:
            self.failed = True
            raise
        finally:
            self.calls -= 1
            if not self.calls:
                self.send("state", state="pause" if paused() else "error" if self.failed else "idle")

    # ---- doctor ----
    def check(self) -> str:
        """What the system Python lacks ("" = nothing)."""
        cmd = [os.environ.get("DESKTOP_SYSTEM_PYTHON", "/usr/bin/python3"), "-I", O.__file__, "--check"]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=10,
                               env={**os.environ, "GDK_BACKEND": self.kind})
            return p.stdout.strip() if p.returncode == 0 else p.stderr.strip()[-200:] or "the helper does not start"
        except (OSError, subprocess.TimeoutExpired) as e:
            return str(e)

    def doctor(self) -> list[tuple[str, bool | None, str]]:
        if not self.on:
            return []
        rows: list[tuple[str, bool | None, str]] = []
        if sys.platform != "linux" or self.kind not in ("x11", "wayland"):
            rows.append(("agent cursor", False, "Linux only (X11, or Wayland with layer-shell)"))
        elif self.error:
            rows.append(("agent cursor", False, self.error))
        elif lack := self.check():
            rows.append(("agent cursor", False, f"missing: {lack}"))
        elif not self.ready:
            rows.append(("agent cursor", None, "the helper is not running yet"))
        else:
            how = "left out by KWin" if self.is_excluded() else "hidden while they are taken"
            rows.append(("agent cursor", True, f"{self.conf['shape']} {self.conf['color']}, {self.conf['size']} px; screenshots: {how}"))
        return rows + [("agent cursor setting", False, b) for b in self.bad]
