#!/usr/bin/env python3
"""Live acceptance of the mouse on KDE Plasma (Wayland): drives the real backend and compares what
a test window received with what was sent.

    .venv/bin/python scripts/kde_acceptance.py --mouse dotoold    # dotoold must be running
    .venv/bin/python scripts/kde_acceptance.py --mouse own        # the backend's own dotool process

It MOVES THE REAL MOUSE. It says what it will do and waits for "yes" first (--yes skips that).
Clicks go only into its own window: before each one the window must be active, must not have
moved, and must itself report the pointer at the intended spot. Ctrl+C releases everything.

Prints a table and writes a JSON report without user, host or home names. A check that could not
run is NOT CHECKED, never PASS. Exit code: 0 nothing failed, 1 something failed, 2 could not
start or stopped early, 130 Ctrl+C.

--backend x11 runs the same checks on X11, --inject FAULT breaks the backend on purpose: both
exist to test this script itself.
"""
from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import os
import platform
import random
import re
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import desktop_control.server as server  # noqa: E402
from desktop_control.backends.base import BackendError  # noqa: E402
from desktop_control.backends.wayland import dotool_pipe, parse_kscreen  # noqa: E402

PASS, FAIL, SKIP, INFO = "PASS", "FAIL", "NOT CHECKED", "INFO"
MOVE_TOL = 2.0    # px, the acceptance limit for the pointer itself
CLICK_TOL = 3.0   # px, a click inside the window: the limit above plus the calibration error
HOVER_TOL = 12.0  # px, further off than this nothing is clicked at all
NOTCHES = 5
QUIET = 0.8       # s without new events after an action; longer than a double-click time
SETTLE = 0.5      # s for the pointer to arrive
RELEASE_WAIT = 2.0
HUMAN_WAIT = 15.0
HUMAN_MOVE = 60   # px; the server's guard ignores less than 25
NO_PIPE = "/nonexistent/dotool-pipe"  # DOTOOL_PIPE for --mouse own: hides a running dotoold from the backend
FAULTS = ("offset", "invert-scroll", "short-scroll", "lost-click", "extra-click", "lost-modifier",
          "stuck-modifier", "dead-drag", "no-release")
CHECKS = [  # id, group, text
    ("moves", "moves", "20 pointer moves, corners included"),
    ("click-left", "clicks", "left click"),
    ("click-right", "clicks", "right click"),
    ("click-middle", "clicks", "middle click"),
    ("double", "clicks", "double click"),
    ("triple", "clicks", "three clicks at one point"),
    ("ctrl", "clicks", "ctrl+click"),
    ("shift", "clicks", "shift+click"),
    ("drag", "drag", "drag moves the slider"),
    ("scroll-up", "scroll", "scroll up"),
    ("scroll-down", "scroll", "scroll down"),
    ("scroll-left", "scroll", "scroll left"),
    ("scroll-right", "scroll", "scroll right"),
    ("sigterm", "kill", "SIGTERM to the server in mid-drag"),
    ("sigkill", "kill", "SIGKILL to the server in mid-drag"),
    ("monitor2-moves", "monitors", "second monitor: moves"),
    ("monitor2-click", "monitors", "second monitor: click"),
    ("scale-moves", "monitors", "scale 125-150%: moves"),
    ("scale-click", "monitors", "scale 125-150%: click"),
    ("human", "human", "human moves the mouse: agent pauses"),
    ("route", "route", "commands went the chosen way"),
]
GROUPS = ("moves", "clicks", "drag", "scroll", "kill", "monitors", "human")


class Abort(Exception):
    """Going on would be unsafe or pointless; what is left stays NOT CHECKED."""


class Verdict(NamedTuple):
    status: str
    expected: str
    got: str
    details: object = None


# ---------------- pure: parsing ----------------

def parse_pointer(text: str) -> tuple[float, float]:
    """`kdotool|xdotool getmouselocation --shell` -> (x, y), fractions kept."""
    vals = dict(re.findall(r"^\s*([XY])=(-?[\d.]+)\s*$", text, re.M))
    if len(vals) != 2:
        raise ValueError("no X= and Y= in the reply")
    return float(vals["X"]), float(vals["Y"])


def parse_geometry(text: str) -> tuple[float, float, float, float]:
    """`kdotool|xdotool getwindowgeometry` -> (x, y, w, h)."""
    pos = re.search(r"Position:\s*(-?[\d.]+),\s*(-?[\d.]+)", text)
    size = re.search(r"Geometry:\s*([\d.]+)x([\d.]+)", text)
    if not (pos and size):
        raise ValueError("no Position and Geometry in the reply")
    return float(pos[1]), float(pos[2]), float(size[1]), float(size[2])


def parse_scales(data: dict) -> list[dict]:
    """`kscreen-doctor -j` -> [{"left","top","width","height","scale"}] of the enabled outputs."""
    out = []
    for o in data.get("outputs", []):
        for m in parse_kscreen({"outputs": [o]}):
            out.append({**m, "scale": float(o.get("scale") or 1)})
    return out


def scrub(value, secrets: dict[str, str]):
    """The report with home path, user and host names replaced, in every string."""
    if isinstance(value, dict):
        return {k: scrub(v, secrets) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v, secrets) for v in value]
    if isinstance(value, str):
        for secret, placeholder in secrets.items():
            if secret.startswith("/") and len(secret) > 1:
                value = value.replace(secret, placeholder)
            elif len(secret) > 1:
                value = re.sub(rf"(?<!\w){re.escape(secret)}(?!\w)", placeholder, value)
    return value


def move_points(mons: list[dict], n: int = 20) -> list[tuple[int, int]]:
    """n points: the 4 corners of every monitor (as many as fit), the rest spread inside them."""
    pts = [(m["left"] + dx * (m["width"] - 1), m["top"] + dy * (m["height"] - 1))
           for m in mons for dx, dy in ((0, 0), (1, 0), (1, 1), (0, 1))][:max(4, n - 8)]
    rnd = random.Random(1)
    while len(pts) < n:
        m = mons[len(pts) % len(mons)]
        pts.append((m["left"] + round(m["width"] * rnd.uniform(.05, .95)),
                    m["top"] + round(m["height"] * rnd.uniform(.05, .95))))
    return pts[:n]


def monitor_of(mons: list[dict], x: float, y: float) -> int | None:
    for i, m in enumerate(mons):
        if m["left"] <= x < m["left"] + m["width"] and m["top"] <= y < m["top"] + m["height"]:
            return i
    return None


# ---------------- pure: verdicts ----------------

def judge_moves(samples: list[dict], tol: float = MOVE_TOL) -> Verdict:
    """samples: {"sent": (x, y), "got": (x, y) | None, "error": text | None}."""
    want = f"{len(samples)} moves, error <= {tol:g} px"
    seen = [(max(abs(s["got"][0] - s["sent"][0]), abs(s["got"][1] - s["sent"][1])), s) for s in samples if s["got"]]
    if not samples or not seen:
        return Verdict(SKIP, want, "the pointer position could not be read", samples)
    worst, at = max(seen, key=lambda p: p[0])
    got = f"max {worst:.1f} px, at {at['sent'][0]},{at['sent'][1]}"
    bad = sum(e > tol for e, _ in seen)
    errors = [s["error"] for s in samples if s.get("error")]
    if bad:
        got += f"; {bad} of {len(samples)} off"
    if errors:
        got += f"; {len(errors)} backend errors: {errors[0][:120]}"
    if bad or errors:
        return Verdict(FAIL, want, got, samples)
    if len(seen) < len(samples):
        return Verdict(SKIP, want, got + f"; only {len(seen)} positions could be read", samples)
    return Verdict(PASS, want, got, samples)


def _of(events: list[dict], kind: str) -> list[dict]:
    return [e for e in events if e["type"] == kind]


def judge_click(events: list[dict], button: str, clicks: int, mods: list[str], at: tuple[float, float]) -> Verdict:
    """Presses, releases, multi-click level, modifiers and place of everything the window saw."""
    level = {1: "", 2: ", double", 3: ", triple"}[clicks]
    names = "+".join([*sorted(mods), button])
    want = f"{clicks} x {names}{level}"
    press, release = _of(events, "press"), _of(events, "release")
    if not press:
        return Verdict(FAIL, want, "no press reached the window")
    kinds = {"+".join([*sorted(e["mods"]), e["button"]]) for e in press}
    seen = ", triple" if _of(events, "triple") else ", double" if _of(events, "double") else ""
    off = max(max(abs(e["x"] - at[0]), abs(e["y"] - at[1])) for e in press)
    got = f"{len(press)} x {'/'.join(sorted(kinds))}{seen}, {off:.1f} px off"
    ok = len(press) == clicks and kinds == {names} and seen == level and off <= CLICK_TOL
    if len(release) != len(press):
        ok, got = False, got + f", {len(release)} releases"
    after = [e for e in _of(events, "motion") if e["t"] > press[-1]["t"]]
    if after and (after[-1]["mods"] or after[-1]["held"]):
        ok, got = False, got + f", still held afterwards: {'+'.join(after[-1]['mods'] + after[-1]['held'])}"
    elif not after:
        return Verdict(FAIL if not ok else SKIP, want, got + ", state after the click was not seen")
    return Verdict(PASS if ok else FAIL, want, got)


def judge_scroll(events: list[dict], direction: str, amount: int) -> Verdict:
    """GDK gives one named event per notch, or (some compositors) only smooth deltas."""
    want = f"{amount} {direction}"
    seen: dict[str, int] = {}
    named = [e for e in _of(events, "scroll") if e["direction"]]
    for e in named or _of(events, "scroll"):
        d = e["direction"]
        if not d and (e["dx"] or e["dy"]):
            d = (("right" if e["dx"] > 0 else "left") if abs(e["dx"]) > abs(e["dy"])
                 else ("down" if e["dy"] > 0 else "up"))
        if d:
            seen[d] = seen.get(d, 0) + 1
    if not seen:
        return Verdict(FAIL, want, "no scroll reached the window")
    got = ", ".join(f"{n} {d}" for d, n in seen.items())
    if not named:
        total = sum(e["dx"] + e["dy"] for e in _of(events, "scroll"))
        got += f" (smooth events, total {total:g})"
    return Verdict(PASS if seen == {direction: amount} else FAIL, want, got)


def judge_drag(events: list[dict], start: tuple[float, float], end: tuple[float, float], travel: float,
               slack: float = 0.0) -> Verdict:
    """The slider must end where the knob was dragged to. slack: px lost to screenshot scaling."""
    value = 100 * (end[0] - start[0]) / travel
    tol = 2 + 100 * (CLICK_TOL + slack) / travel
    want = f"slider {value:.0f} (+-{tol:.0f}), press and release once"
    press, release, slider = _of(events, "press"), _of(events, "release"), _of(events, "slider")
    got = f"slider {slider[-1]['value']:.0f}" if slider else "slider did not move"
    got += f", {len(press)} press, {len(release)} release"
    ok = len(press) == len(release) == 1 and bool(slider) and abs(slider[-1]["value"] - value) <= tol
    held = [e for e in _of(events, "motion") if "left" in e["held"]]
    got += f", {len(held)} moves with the button held"
    if release:
        off = max(abs(release[-1]["x"] - end[0]), abs(release[-1]["y"] - end[1]))
        got += f", released {off:.1f} px off"
        ok = ok and off <= CLICK_TOL + slack
    return Verdict(PASS if ok and held else FAIL, want, got)


def judge_kill(sig: str, sent: float, at: float, release: dict | None, where: float | None,
               exited: float | None) -> Verdict:
    """sent: when the signal went; at / where: share of the drag done at the signal / at release."""
    want = "button released" if sig == "SIGTERM" else "cannot be handled; reported only"
    good, bad = (PASS, FAIL) if sig == "SIGTERM" else (INFO, INFO)
    end = "server exited" if exited is not None else "server STILL RUNNING after 5 s"
    if release is None:
        return Verdict(bad, want, f"killed at {at:.0%} of the drag: button STAYS HELD ({RELEASE_WAIT:g} s watched), {end}")
    if release["t"] < sent or where >= 0.97:
        return Verdict(SKIP, want, "the drag ended by itself before the kill took effect")
    return Verdict(good, want, f"killed at {at:.0%}, released at {where:.0%} of the drag, "
                               f"{1000 * (release['t'] - sent):.0f} ms after the signal, {end}")


# ---------------- the outside world ----------------

class Desk:
    """Independent readings of pointer and window: kdotool or xdotool, not the backend."""

    def __init__(self, tool: str):
        self.tool = tool

    def _ask(self, *args: str) -> str:
        p = subprocess.run([self.tool, *args], capture_output=True, timeout=5, text=True)
        if p.returncode:
            raise ValueError(f"{self.tool} {args[0]} failed: {p.stderr.strip()[:120]}")
        return p.stdout

    def pointer(self) -> tuple[float, float]:
        return parse_pointer(self._ask("getmouselocation", "--shell"))

    def state(self, wid: str) -> tuple[bool, tuple[float, float, float, float]]:
        """(is it the active window, geometry)."""
        wid = str(int(wid, 16)) if wid.startswith("0x") else wid
        return self._ask("getactivewindow").strip() == wid, parse_geometry(self._ask("getwindowgeometry", wid))


class TestWindow:
    """acceptance_window.py in a child process, with its event log."""
    __test__ = False  # not a pytest class

    def __init__(self, gdk: str):
        self.title = f"desktop-control acceptance {random.randrange(16**6):06x}"
        env = {**os.environ, "GDK_BACKEND": gdk, "GDK_SCALE": "1", "NO_AT_BRIDGE": "1"}
        py = os.environ.get("DESKTOP_SYSTEM_PYTHON", "/usr/bin/python3")
        self.events: list[dict] = []
        self._cond = threading.Condition()
        self._err = tempfile.TemporaryFile()
        self.p = subprocess.Popen([py, "-I", str(Path(__file__).with_name("acceptance_window.py")), self.title],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._err, env=env,
                                  start_new_session=True)  # our Ctrl+C must not kill it before the release
        threading.Thread(target=self._read, daemon=True).start()
        if self.wait(lambda e: e["type"] == "layout", 0, 15) is None:
            self._err.seek(0)
            last = self._err.read().decode(errors="replace").strip().splitlines()[-1:]
            self.close()
            raise Abort(f"the test window did not open (needs python3-gi and GTK 3): {''.join(last)[:200]}")

    def _read(self) -> None:
        for raw in self.p.stdout:
            with contextlib.suppress(ValueError):
                e = json.loads(raw)
                with self._cond:
                    self.events.append(e)
                    self._cond.notify_all()

    def alive(self) -> bool:
        return self.p.poll() is None

    def mark(self) -> int:
        return len(self.events)

    def since(self, mark: int) -> list[dict]:
        return self.events[mark:]

    def wait(self, pred, mark: int, timeout: float) -> dict | None:
        """The first event after mark that satisfies pred."""
        end = time.monotonic() + timeout
        with self._cond:
            while True:
                while mark < len(self.events):
                    e, mark = self.events[mark], mark + 1
                    if pred(e):
                        return e
                left = end - time.monotonic()
                if left <= 0:
                    return None
                self._cond.wait(left)

    def reset(self) -> dict:
        m = self.mark()
        with contextlib.suppress(OSError):
            self.p.stdin.write(b"reset\n")
            self.p.stdin.flush()
        layout = self.wait(lambda e: e["type"] == "layout", m, 5)
        if layout is None:
            raise Abort("the test window stopped answering")
        return layout

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.p.stdin.close()
        try:
            self.p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.p.kill()


class ServerChild:
    """The real MCP server in its own process, spoken to over stdio."""

    def __init__(self, handlers: bool = True):
        code = "import desktop_control.server as s; s.main()"
        if not handlers:  # --inject no-release: a server that forgot its SIGTERM handler
            code = "import desktop_control.server as s; s.install_shutdown_handlers = lambda: None; s.main()"
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        self.p = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, env=env, start_new_session=True)
        self._send({"id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "acceptance", "version": "1"}}})
        if self.reply(20) is None:
            self.stop()
            raise Abort("the server process did not answer initialize")
        self._send({"method": "notifications/initialized"})

    def _send(self, msg: dict) -> None:
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", **msg}).encode() + b"\n")
        self.p.stdin.flush()

    def call(self, name: str, args: dict) -> None:
        self._send({"id": 2, "method": "tools/call", "params": {"name": name, "arguments": args}})

    def reply(self, timeout: float) -> str | None:
        """The next line from the server, None if there is none in time."""
        if not select.select([self.p.stdout], [], [], timeout)[0]:
            return None
        return self.p.stdout.readline().decode(errors="replace") or None

    def stop(self) -> None:
        if self.p.poll() is None:
            self.p.terminate()
            try:
                self.p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.p.kill()
                self.p.wait()


class Faulty:
    """A backend with one deliberate defect (--inject), to prove the checks notice it."""

    def __init__(self, be, fault: str):
        self.__dict__.update(_be=be, _fault=fault)

    def __getattr__(self, name):
        return getattr(self._be, name)

    def __setattr__(self, name, value):
        setattr(self._be, name, value)

    def move(self, x, y):
        d = 5 if self._fault == "offset" else 0
        self._be.move(x + d, y)

    def click(self, x, y, button="left", clicks=1, modifiers=None):
        f, d = self._fault, 5 if self._fault == "offset" else 0
        if f == "lost-click":
            clicks -= 1
            if not clicks:
                return
        if f == "lost-modifier":
            modifiers = None
        self._be.click(x + d, y, button, clicks, modifiers)
        if f == "extra-click":
            self._be.click(x, y, button)
        if f == "stuck-modifier" and modifiers:
            press_modifier(self._be, modifiers[0])

    def button(self, button, down):
        if self._fault != "dead-drag":
            self._be.button(button, down)

    def scroll(self, x, y, direction, amount):
        if self._fault == "invert-scroll":
            direction = {"up": "down", "down": "up", "left": "right", "right": "left"}[direction]
        self._be.scroll(x, y, direction, amount - (self._fault == "short-scroll"))


def press_modifier(be, mod: str) -> None:
    """Hold a modifier down (fault injection only; release_all lets go of it)."""
    if hasattr(be, "_hold"):
        be._hold([mod], True)
    else:
        subprocess.run(["xdotool", "keydown", mod], check=True, timeout=5)


def dotoold_running() -> bool:
    """Does somebody read dotoold's FIFO? (A leftover FIFO has no reader.)"""
    p = dotool_pipe()
    try:
        if not stat.S_ISFIFO(os.stat(p).st_mode):
            return False
        os.close(os.open(p, os.O_WRONLY | os.O_NONBLOCK))
        return True
    except OSError:
        return False


# ---------------- the checks ----------------

class Acceptance:
    """Runs the checks against a backend. desk, win, spawn and ask are replaceable (unit tests)."""

    def __init__(self, be, desk, win, *, ask=None, fault: str = "", simulate_human: bool = False,
                 scales: list[dict] | None = None, mouse: str = "", spawn=ServerChild):
        self.be, self.desk, self.win, self.ask, self.fault = be, desk, win, ask, fault
        self.simulate_human, self.scales, self.mouse, self.spawn = simulate_human, scales or [], mouse, spawn
        self.rows = {cid: Verdict(SKIP, "", "not reached") for cid, _, _ in CHECKS}
        self.origin, self.geometry, self.wid = (0.0, 0.0), None, ""
        self.layout: dict = {}
        self.child: ServerChild | None = None

    def run(self, groups: tuple[str, ...]) -> str:
        """Every selected check; returns why it stopped early, or ""."""
        for cid, group, _ in CHECKS:
            if group not in groups and group != "route":
                self.rows[cid] = Verdict(SKIP, "", "not selected (--only)")
        steps = [("moves", ("moves",), self.moves), ("clicks", (), self.clicks), ("drag", ("drag",), self.drag),
                 ("scroll", (), self.scrolls), ("kill", (), self.kills), ("monitors", (), self.monitors),
                 ("human", ("human",), self.human)]
        try:
            self.open()
            for group, cid, step in steps:
                if group not in groups:
                    continue
                if cid:
                    self.check(cid[0], step)
                else:
                    step()
            return ""
        except Abort as e:
            return str(e)
        finally:
            self.rows["route"] = self.route()

    def check(self, cid: str, fn, *args) -> None:
        """One check: a backend error is a failure of the backend, not a reason to stop."""
        if not self.win.alive():
            raise Abort("the test window was closed")
        try:
            v = fn(*args)
        except BackendError as e:
            self.be.release_all()
            v = Verdict(FAIL, "no error", f"backend error: {str(e)[:200]}")
        except Abort as e:
            self.rows[cid] = Verdict(SKIP, "", f"stopped: {str(e)[:200]}")
            raise
        self.rows[cid] = v
        print(f"  {v.status:<11} {next(t for i, _, t in CHECKS if i == cid)}", flush=True)

    # ---- window ----
    def open(self) -> None:
        w = next((w for w in self.be.windows() if w["title"] == self.win.title), None)
        if w is None:
            raise Abort("the backend does not list the test window")
        self.wid = w["id"]
        self.be.focus(w)
        end = time.monotonic() + 3
        while not self.state()[0]:
            if time.monotonic() > end:
                raise Abort("the test window did not become active")
            time.sleep(0.1)
        self.calibrate()

    def state(self):
        try:
            return self.desk.state(self.wid)
        except (ValueError, OSError, subprocess.SubprocessError) as e:
            raise Abort(f"cannot read the window state: {e}")

    def pointer(self) -> tuple[float, float]:
        try:
            return self.desk.pointer()
        except (ValueError, OSError, subprocess.SubprocessError) as e:
            raise Abort(f"cannot read the pointer: {e}")

    def calibrate(self) -> None:
        """Where the window's own (0, 0) is on the screen: pointer position minus the position in
        the motion event, at two points. Only moves, no clicks."""
        self.layout = self.win.reset()
        _, self.geometry = self.state()
        x, y, w, h = self.geometry
        origins = []
        for dx, dy in ((0, 0), (90, 60)):
            try:  # step aside first: a pointer that is already there gives no motion event
                self.be.move(round(x + w / 2) + dx - 25, round(y + h / 2) + dy - 15)
                time.sleep(0.05)
                m = self.win.mark()
                self.be.move(round(x + w / 2) + dx, round(y + h / 2) + dy)
            except BackendError as e:
                raise Abort(f"the very first move failed: {str(e)[:200]}")
            time.sleep(0.3)
            seen = _of(self.win.since(m), "motion")
            if not seen:
                raise Abort("the test window did not see the pointer over it (covered, or moves do not arrive)")
            p = self.pointer()
            origins.append((p[0] - seen[-1]["x"], p[1] - seen[-1]["y"]))
        if max(abs(a - b) for a, b in zip(*origins)) > MOVE_TOL:
            raise Abort(f"window and screen coordinates do not agree: {origins}")
        self.origin = tuple(sum(v) / 2 for v in zip(*origins))

    def middle(self, name: str) -> tuple[float, float]:
        r = self.layout["targets"][name]
        return r["x"] + r["w"] // 2, r["y"] + r["h"] // 2

    def aim(self, name: str, at: tuple[float, float] | None = None) -> tuple[int, int, tuple[float, float]]:
        """Bring the pointer over a target and prove that it is over our window: only then may the
        caller press anything. Returns screen x, y and the same point in window coordinates."""
        at = at or self.middle(name)
        active, geometry = self.state()
        if not active:
            raise Abort("the test window is not active any more (if KWin opened Overview, press Esc); nothing was clicked")
        if geometry != self.geometry:
            raise Abort("the test window was moved or resized; nothing was clicked")
        x, y = round(self.origin[0] + at[0]), round(self.origin[1] + at[1])
        self.be.move(x - 9, y - 7)
        time.sleep(0.05)
        m = self.win.mark()
        self.be.move(x, y)
        near = self.win.wait(lambda e: e["type"] == "motion" and e["target"] == name
                             and max(abs(e["x"] - at[0]), abs(e["y"] - at[1])) <= HOVER_TOL, m, 1.5)
        if near is None:
            raise Abort(f"the test window does not see the pointer at {name}: covered, or the mouse was moved; "
                        "nothing was clicked")
        time.sleep(0.05)
        if not self.state()[0]:
            raise Abort("the test window lost the focus; nothing was clicked")
        return x, y, (x - self.origin[0], y - self.origin[1])

    # ---- groups ----
    def sample(self, points) -> list[dict]:
        out = []
        for x, y in points:
            error = got = None
            try:
                self.be.move(x, y)
            except BackendError as e:
                error = str(e)
            end = time.monotonic() + SETTLE
            while True:
                with contextlib.suppress(ValueError, OSError, subprocess.SubprocessError):
                    got = self.desk.pointer()
                if (got and max(abs(got[0] - x), abs(got[1] - y)) <= MOVE_TOL) or time.monotonic() > end:
                    break
                time.sleep(0.02)
            out.append({"sent": (x, y), "got": got, "error": error})
        return out

    def screens(self) -> list[dict]:
        mons = self.be.monitors()
        return mons[1:] or mons

    def moves(self) -> Verdict:
        return judge_moves(self.sample(move_points(self.screens())))

    def click(self, target: str, button: str, clicks: int, mods: list[str]) -> Verdict:
        x, y, at = self.aim(target)
        m = self.win.mark()
        self.be.click(x, y, button, clicks, list(mods))
        time.sleep(QUIET)
        self.be.move(x + 6, y + 4)  # its motion event tells what is still held
        time.sleep(0.2)
        return judge_click(self.win.since(m), button, clicks, mods, at)

    def clicks(self) -> None:
        for i, (cid, button, n, mods) in enumerate([
                ("click-left", "left", 1, []), ("click-right", "right", 1, []), ("click-middle", "middle", 1, []),
                ("double", "left", 2, []), ("triple", "left", 3, []), ("ctrl", "left", 1, ["ctrl"]),
                ("shift", "left", 1, ["shift"])]):
            self.check(cid, self.click, f"B{i * 2 + 1}", button, n, mods)
            if self.fault == "stuck-modifier":
                self.be.release_all()

    def drag_line(self) -> tuple[tuple[float, float], tuple[float, float]]:
        """From the slider's knob at 0 to 70, in window coordinates."""
        self.layout = self.win.reset()
        k = self.layout["knob"]
        return (k["x"], k["y"]), (k["x"] + round(self.layout["travel"] * 0.7), k["y"])

    def shot_args(self, a, b) -> tuple[dict, float]:
        """drag() arguments: the server takes screenshot pixels. Also the px lost to rounding."""
        server.set_backend(self.be)  # forgets earlier state: our own moves must not look human
        v = server.view()
        (x0, y0), (x1, y1) = (server.to_shot(v, self.origin[0] + p[0], self.origin[1] + p[1]) for p in (a, b))
        return {"x0": x0, "y0": y0, "x1": x1, "y1": y1}, 1 / v["k"]

    def drag(self) -> Verdict:
        a, b = self.drag_line()
        self.aim("slider", a)
        args, slack = self.shot_args(a, b)
        m = self.win.mark()
        server.drag(**args)
        time.sleep(0.4)
        return judge_drag(self.win.since(m), a, b, self.layout["travel"], slack)

    def scroll(self, direction: str) -> Verdict:
        x, y, _ = self.aim("scroll")
        m = self.win.mark()
        self.be.scroll(x, y, direction, NOTCHES)
        time.sleep(QUIET)
        return judge_scroll(self.win.since(m), direction, NOTCHES)

    def scrolls(self) -> None:
        for d in ("up", "down", "left", "right"):
            self.check(f"scroll-{d}", self.scroll, d)

    def kills(self) -> None:
        for sig in ("SIGTERM", "SIGKILL"):
            self.check(sig.lower(), self.kill, sig)

    def kill(self, sig: str) -> Verdict:
        v = Verdict(SKIP, "", "")
        for _ in range(3):  # a fast drag can end before the signal lands
            v = self.kill_once(sig)
            if v.status != SKIP:
                break
        return v

    def kill_once(self, sig: str) -> Verdict:
        a, b = self.drag_line()
        self.aim("slider", a)
        args, _ = self.shot_args(a, b)
        self.child = child = self.spawn(handlers=self.fault != "no-release")
        try:
            if not self.state()[0]:
                raise Abort("the test window lost the focus; nothing was pressed")
            m = self.win.mark()
            child.call("drag", args)
            moving = self.win.wait(lambda e: e["type"] == "motion" and "left" in e["held"], m, 15)
            sent = time.monotonic()
            child.p.send_signal(getattr(signal, sig))
            if moving is None:
                said = child.reply(1) or "no reply"
                self.be.release_all()
                return Verdict(FAIL if sig == "SIGTERM" else SKIP, "a drag in progress",
                               f"the server's drag never reached the window: {said.strip()[:160]}")
            release = self.win.wait(lambda e: e["type"] == "release", m, RELEASE_WAIT)
            try:
                child.p.wait(timeout=5)
                exited = time.monotonic() - sent
            except subprocess.TimeoutExpired:
                exited = None
            share = lambda e: (e["x"] - a[0]) / (b[0] - a[0])  # noqa: E731
            v = judge_kill(sig, sent, share(moving), release, share(release) if release else None, exited)
        finally:
            child.stop()
            self.child = None
        if release is None:
            self.be.release_all()
            if self.win.wait(lambda e: e["type"] == "release", m, 1.5) is None:
                print("\n!!! The left button may still be held. Click the real mouse once inside the test window.\n")
                raise Abort(v.got + "; the script could not release it either")
            v = v._replace(got=v.got + "; the script released it")
        return v

    def click_on(self, i: int, what: str) -> Verdict:
        """A click on monitor i. Only a human can bring the window there on Wayland."""
        mons = self.screens()
        x, y, w, h = self.state()[1]
        if monitor_of(mons, x + w / 2, y + h / 2) != i:
            m = mons[i]
            if self.ask is None or not self.ask(
                    f"Drag the test window onto the monitor {m['width']}x{m['height']} at {m['left']},{m['top']} "
                    f"({what}), let go of the mouse and press Enter (s = skip): "):
                return Verdict(SKIP, "click on that monitor", "the window was not on that monitor")
            x, y, w, h = self.state()[1]
            if monitor_of(mons, x + w / 2, y + h / 2) != i:
                return Verdict(SKIP, "click on that monitor", "the window is still on another monitor")
        self.open()
        return self.click("B8", "left", 1, [])

    def monitors(self) -> None:
        mons = self.screens()
        second = next((i for i, m in enumerate(mons) if i and (m["left"], m["top"]) != (mons[0]["left"], mons[0]["top"])), None)
        scaled = next((s for s in self.scales if 1.25 <= s["scale"] <= 1.5), None)
        scaled = scaled and monitor_of(mons, scaled["left"], scaled["top"])
        why = ("the scale is not readable here" if not self.scales else
               "no such monitor, scales: " + ", ".join(f"{s['scale']:.0%}" for s in self.scales))
        for name, i, missing in (("monitor2", second, "only one monitor"), ("scale", scaled, why)):
            if i is None:
                self.rows[f"{name}-moves"] = self.rows[f"{name}-click"] = Verdict(SKIP, "", missing)
                continue
            self.check(f"{name}-moves", lambda i=i: judge_moves(self.sample(move_points([mons[i]], 8))))
            self.check(f"{name}-click", self.click_on, i, name)

    def human(self) -> Verdict:
        want = "next action refused, resume works"
        if self.ask is None and not self.simulate_human:
            return Verdict(SKIP, want, "nobody to ask (no terminal, or --skip-human)")
        if not self.simulate_human and not self.ask(
                f"Last step. Press Enter, then within {HUMAN_WAIT:g} s move the REAL mouse a hand's width and let go "
                "(s = skip): "):
            return Verdict(SKIP, want, "skipped by the user")
        self.open()  # answering in the terminal took the focus away from the test window
        x, y, _ = self.aim("B8")
        server.set_backend(self.be)
        args = dict(zip("xy", server.to_shot(server.view(), x, y)))
        server.move_mouse(**args)
        if server.guard_blind():
            return Verdict(FAIL, want, "the backend sees neither idle time nor the real pointer")
        start = self.pointer()
        time.sleep(0.6)
        if self.simulate_human:  # X11 self-test only
            subprocess.run(["xdotool", "mousemove_relative", "--", "-150", "40"], check=True, timeout=5)
        else:
            print("Move the mouse now...", flush=True)
        end, moved = time.monotonic() + HUMAN_WAIT, 0.0
        while moved < HUMAN_MOVE:
            if time.monotonic() > end:
                return Verdict(SKIP, want, f"the mouse did not move by {HUMAN_MOVE} px in {HUMAN_WAIT:g} s")
            time.sleep(0.05)
            p = self.pointer()
            moved = max(abs(p[0] - start[0]), abs(p[1] - start[1]))
        who = "simulated human" if self.simulate_human else "human"
        try:
            server.move_mouse(**args)
            return Verdict(FAIL, want, f"{who} moved the mouse {moved:.0f} px, the agent went on")
        except BackendError as e:
            if "Paused" not in str(e):
                raise
        time.sleep(3.5)  # resume refuses while the human's last input is fresh
        try:
            server.resume()
            server.move_mouse(**args)
        except BackendError as e:
            return Verdict(FAIL, want, f"{who}: paused, but did not work after resume: {str(e)[:120]}")
        return Verdict(PASS, want, f"{who} moved {moved:.0f} px: paused, works again after resume")

    def route(self) -> Verdict:
        """Did the commands go through dotoold, or did the backend quietly fall back?"""
        if not self.mouse:
            return Verdict(SKIP, "", "dotool is not used by this backend")
        got = "own" if getattr(self.be, "_dotool_proc", None) is not None else "dotoold"
        if got == "dotoold" and self.mouse == "own":
            return Verdict(SKIP, self.mouse, "no own dotool process was started")
        return Verdict(PASS if got == self.mouse else FAIL, self.mouse, got)


# ---------------- report ----------------

def table(rows: list[tuple[str, str, str, str]]) -> str:
    """check, expected, got, status; the last column is never cut."""
    rows = [("check", "expected", "got", "result"), *rows]
    wide = [max(len(r[i]) for r in rows) for i in range(3)]
    lines = ["  ".join([*(r[i].ljust(wide[i]) for i in range(3)), r[3]]) for r in rows]
    return "\n".join([lines[0], "-" * len(lines[0]), *lines[1:]])


def summary(rows: dict[str, Verdict], stopped: str) -> tuple[int, str]:
    """(exit code, the closing lines)."""
    count = lambda s: sum(v.status == s for v in rows.values())  # noqa: E731
    text = f"{count(PASS)} passed, {count(FAIL)} FAILED, {count(SKIP)} NOT CHECKED, {count(INFO)} for information"
    if stopped:
        text += f"\nSTOPPED EARLY: {stopped}"
    if count(SKIP):
        names = [t for cid, _, t in CHECKS if rows[cid].status == SKIP]
        text += "\nNOT CHECKED (this is not a pass): " + "; ".join(names)
    if "STILL RUNNING" in rows["sigterm"].got:
        text += "\nThe server did not exit after SIGTERM within 5 s (reported apart: the check is about the button)."
    if rows["scroll-up"].status == rows["scroll-down"].status == FAIL and "down" in rows["scroll-up"].got:
        text += "\nScroll came out inverted: check that natural scrolling is off for the dotool device in System Settings."
    return 1 if count(FAIL) else 2 if stopped else 0, text


def version(*cmd: str) -> str:
    if not shutil.which(cmd[0]):
        return "not installed"
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return ((p.stdout or p.stderr).strip().splitlines() or ["unknown"])[0][:80]


def environment(args, mons: list[dict], scales: list[dict], layout: dict) -> dict:
    env = {"backend": args.backend, "session": os.environ.get("XDG_SESSION_TYPE", "unknown"),
           "desktop": os.environ.get("XDG_CURRENT_DESKTOP", "unknown"), "python": platform.python_version(),
           "gtk": layout.get("gtk", "?"), "test window": "native Wayland" if layout.get("wayland") else "X11",
           "desktop-control": version("git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"),
           "monitors": [f"{m['width']}x{m['height']}+{m['left']}+{m['top']}" for m in mons],
           "scale": [s["scale"] for s in scales] or "unknown"}
    if args.backend == "wayland":
        env.update({"plasma": version("plasmashell", "--version"), "kwin": version("kwin_wayland", "--version"),
                    "kdotool": version("kdotool", "--version"), "dotool": version("dotool", "--version"),
                    "mouse mode": args.mouse, "dotoold running": args.dotoold})
    else:
        env["xdotool"] = version("xdotool", "--version")
    return env


HOW_TO = """How to run each mode (this script never starts or stops your services):
  with dotoold:     systemctl --user start dotoold    (or run `dotoold` in another terminal)
                    then: --mouse dotoold
  without dotoold:  --mouse own    (a running dotoold may stay: it is ignored for this run)"""


def prepare(args) -> str:
    """Check the prerequisites and fix args.mouse and the environment; returns the problem, or ""."""
    os.environ["DESKTOP_BACKEND"] = args.backend
    args.dotoold = False
    if args.backend == "x11":
        args.mouse = ""
        if os.environ.get("XDG_SESSION_TYPE") == "wayland" or os.environ.get("WAYLAND_DISPLAY"):
            return "--backend x11 is for an X11 session only"
        return "" if shutil.which("xdotool") else "xdotool is needed"
    if args.simulate_human:
        return "--simulate-human is only for --backend x11"
    if not os.environ.get("WAYLAND_DISPLAY"):
        return "this is not a Wayland session (WAYLAND_DISPLAY is not set)"
    if "kde" not in os.environ.get("XDG_CURRENT_DESKTOP", "").lower() and not os.environ.get("KDE_FULL_SESSION"):
        return "this is not a KDE Plasma session"
    missing = [t for t in ("dotool", "kdotool", "kscreen-doctor") if not shutil.which(t)]
    if missing:
        return f"not installed: {', '.join(missing)}"
    args.dotoold = dotoold_running()
    if args.mouse == "auto":
        args.mouse = "dotoold" if args.dotoold else "own"
    if args.mouse == "dotoold":
        if not args.dotoold:
            return "dotoold is not running\n" + HOW_TO
        if not shutil.which("dotoolc"):
            return "dotoolc is not installed"
    else:
        os.environ["DOTOOL_PIPE"] = NO_PIPE  # for this process and the servers it starts
        if not os.access("/dev/uinput", os.W_OK):
            return "/dev/uinput is not writable: join the input group, `sudo modprobe uinput`, log in again"
    return ""


def plan(args, groups) -> str:
    return f"""This script will use your REAL mouse for about 1-2 minutes ({args.backend}{', ' + args.mouse if args.mouse else ''}):
  - open its own small window and bring it to the front
  - move the pointer around all monitors, corners included (moves only, no clicks there)
  - click, scroll and drag ONLY inside its own window, and stop if that window is not on top
  - press ctrl and shift for a moment
  - start its own copies of the desktop-control server and kill them in the middle of a drag
  - ask you to do a thing or two at the end
Checks: {', '.join(groups)}
Do not touch mouse or keyboard until it asks. Ctrl+C stops it and releases everything.
A screen corner may open Overview: if so, press Esc and run again."""


def tty_ask(prompt: str) -> bool:
    return input("\n" + prompt).strip().lower() not in ("s", "skip", "n", "no")


def parse_args(argv):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--backend", choices=("wayland", "x11"), default="wayland")
    ap.add_argument("--mouse", choices=("auto", "dotoold", "own"), default="auto",
                    help="how dotool is driven; auto: dotoold if it runs, else own")
    ap.add_argument("--yes", action="store_true", help="start without asking")
    ap.add_argument("--only", default=",".join(GROUPS), help=f"comma-separated groups: {','.join(GROUPS)}")
    ap.add_argument("--skip-human", action="store_true", help="skip the steps that need a human (NOT CHECKED)")
    ap.add_argument("--report", default="", help="JSON report path (default: ./kde-acceptance-MODE-TIME.json)")
    ap.add_argument("--inject", choices=FAULTS, default="", help="self-test: break the backend this way")
    ap.add_argument("--simulate-human", action="store_true", help="self-test: xdotool plays the human (X11 only)")
    args = ap.parse_args(argv)
    args.groups = tuple(g.strip() for g in args.only.split(",") if g.strip())
    bad = [g for g in args.groups if g not in GROUPS]
    if bad or not args.groups:
        ap.error(f"--only: unknown or empty group {', '.join(bad)}")
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    problem = prepare(args)
    if problem:
        print(f"Cannot start: {problem}", file=sys.stderr)
        return 2
    print(plan(args, args.groups))
    if args.backend == "wayland":
        print(f"\ndotoold is {'' if args.dotoold else 'not '}running; this run uses: {args.mouse}\n{HOW_TO}")
    tty = sys.stdin.isatty()
    if not args.yes:
        if not tty:
            print("\nNo terminal to confirm in: add --yes", file=sys.stderr)
            return 2
        if input("\nType yes to start: ").strip().lower() != "yes":
            print("Nothing was done.")
            return 2

    def on_term(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, on_term)
    be = win = acc = None
    stopped, code, rows, scales, mons = "", None, {}, [], []
    try:
        be = server.detect()
        if args.inject:
            be = Faulty(be, args.inject)
        if args.backend == "wayland":
            with contextlib.suppress(ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
                scales = parse_scales(json.loads(subprocess.run(["kscreen-doctor", "-j"], capture_output=True,
                                                                timeout=5).stdout))
        mons = be.monitors()[1:]
        win = TestWindow(args.backend)
        acc = Acceptance(be, Desk("kdotool" if args.backend == "wayland" else "xdotool"), win,
                         ask=tty_ask if tty and not args.skip_human else None, fault=args.inject,
                         simulate_human=args.simulate_human, scales=scales, mouse=args.mouse)
        print("\nRunning:", flush=True)
        stopped = acc.run(args.groups)
    except KeyboardInterrupt:
        stopped, code = "interrupted", 130
    except (Abort, BackendError) as e:
        stopped = str(e)
    finally:
        # nothing may stay pressed, whatever happened above; a second Ctrl+C must not cut this short
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, signal.SIG_IGN)
        if acc is not None and acc.child is not None:
            acc.child.stop()
        if be is not None:
            be.release_all()
        if win is not None:
            win.close()
    rows = acc.rows if acc else {cid: Verdict(SKIP, "", "not reached") for cid, _, _ in CHECKS}
    env = environment(args, mons, scales, acc.layout if acc else {})
    secrets = {str(Path.home()): "~", getpass.getuser(): "<user>", socket.gethostname(): "<host>"}
    rows = {cid: Verdict(*scrub(v, secrets)) for cid, v in rows.items()}
    stopped = scrub(stopped, secrets)
    result, closing = summary(rows, stopped)
    code = result if code is None else code
    print("\n" + "\n".join(f"{k}: {v}" for k, v in env.items()))
    print("\n" + table([(t, rows[cid].expected, rows[cid].got, rows[cid].status) for cid, _, t in CHECKS]))
    print("\n" + closing)
    now = time.strftime("%Y%m%d-%H%M%S")
    path = Path(args.report or f"kde-acceptance-{args.mouse or args.backend}-{now}.json")
    path.write_text(json.dumps(scrub({
        "date": now, "exit_code": code, "stopped": stopped, "injected_fault": args.inject,
        "environment": env, "summary": closing,
        "checks": [{"id": cid, "check": t, **rows[cid]._asdict()} for cid, _, t in CHECKS],
    }, secrets), ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"\nReport to send back: {path}")
    return code


if __name__ == "__main__":
    sys.exit(main())
