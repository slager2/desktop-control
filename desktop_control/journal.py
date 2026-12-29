"""The journal of actions (DESKTOP_AUDIT_LOG=/path/log.jsonl, off by default) and its report.

One JSON line per tool call and per batch step: what was called, on which app, whether it worked, how long
it took. Never in it: typed text, field values, clipboard contents, search queries, OCR text and raw error
texts (they can quote a field). An argument is written only if it is a number, a flag or a known word;
of any other text only the length. Window titles and element names need DESKTOP_AUDIT_TITLES=1, pictures
before and after an action DESKTOP_AUDIT_SHOTS=1.

Nothing here raises into a tool: a journal that cannot be written costs its records and shows in doctor.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import stat
import statistics
import sys
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from .a11y import sanitize
from .keys import MODIFIERS, NAMED, canon_key

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

MAX_MB = 5.0
KEEP = 3         # rotated files next to the log: log.1 (newest) .. log.3
KEEP_SHOTS = 200
WORDS = {  # the values that may be written as they are; any other string gives its length
    "button": {"left", "right", "middle"},
    "direction": {"up", "down", "left", "right"},
    "action": {"close", "minimize", "maximize", "restore", "move", "resize", "read", "write"},
    "look": {"changed"},
    "until": {"changed", "quiet", "window"},
}
# Error text -> code. The text itself is never written. First match wins.
CODES = [(code, re.compile(rx, re.I)) for code, rx in (
    ("stopped", r"^stopped by the human"),
    ("blocked", r"^blocked by "),
    ("paused", r"^paused: the human"),
    ("stale", r"^stale"),
    ("secret", r"^password |secret field|marked as a secret"),
    ("off", r"is off: set DESKTOP_"),
    ("outside", r"^coordinates .* outside|outside the screen"),
    ("not_active", r"did not become active|could not confirm that window|is no longer active|is not active"),
    ("ambiguous", r"matches for|several windows match"),
    ("no_focus", r"did not confirm keyboard focus|the focus moved"),
    ("still_open", r"^still open"),
    ("no_effect", r"did not \w+: the system or the app ignored"),
    ("still_there", r"^.{0,300}? is still (there|open) after|^not quiet within"),
    ("not_found", r"^window .* not found|^no active window|^no .* in window|not found within|was not (present|there)|^no (change|window .*) within"),
    ("unsupported", r"not supported"),
    ("missing_tool", r"is not installed"),
    ("not_confirmed", r"not confirmed|could not confirm"),
    ("bad_arguments", r"^(give |batch|repeat must|hold_ms|button:|direction:|modifiers|action:|unknown key|wait|ui_set_text: missing)"),
)]


def error_code(e: BaseException) -> str:
    if type(e).__name__ == "Cancelled":
        return "cancelled"
    if type(e).__name__ != "BackendError":
        return f"internal:{type(e).__name__}"
    text = str(e)
    return next((code for code, rx in CODES if rx.search(text)), "error")


def safe_combo(combo: str) -> str:
    """The shortcuts and named keys of a key() call; anything that could spell a text becomes "?"."""
    out = []
    for part in combo.split()[:20]:
        *mods, k = [canon_key(p) for p in part.split("+")]
        shortcut = bool({"ctrl", "alt", "super"} & set(mods)) and len(k) == 1
        ok = all(m in MODIFIERS for m in mods) and (k in NAMED or k in MODIFIERS or shortcut)
        out.append(part if ok else "?")
    return " ".join(out)


def clean_args(args: dict) -> dict:
    """What of a call's arguments may be written down."""
    out = {}
    for k, v in args.items():
        if v is None or v == "" or v is False:
            continue
        if isinstance(v, (bool, int, float)):
            out[k] = v
        elif k == "actions" and isinstance(v, list):
            out["steps"] = len(v)
        elif not isinstance(v, str):
            out[k] = type(v).__name__
        elif v in WORDS.get(k, ()):
            out[k] = v
        elif k == "combo":
            out[k] = safe_combo(v)
        elif k == "modifiers" and all(canon_key(m) in MODIFIERS for m in v.replace("+", " ").split()):
            out[k] = v
        else:
            out[k + "_len"] = len(v)
    return out


class Call:
    """One record in the making."""

    def __init__(self, n: int, tool: str, args: dict, batch: str | None):
        self.n, self.tool, self.args, self.batch = n, tool, clean_args(args), batch
        self.t0, self.at = time.perf_counter(), datetime.now(timezone.utc)
        self.app = self.role = self.title = self.name = self.error = None
        self.changed, self.area = None, None
        self.shots: list[str] = []


class Journal:
    def __init__(self, env=None):
        env = os.environ if env is None else env

        def flag(name):
            return env.get(name, "").strip().lower() in ("1", "true", "yes", "on")
        raw = env.get("DESKTOP_AUDIT_LOG", "").strip()
        self.path = Path(raw).expanduser() if raw else None
        self.on = self.path is not None
        self.titles, self.with_shots = flag("DESKTOP_AUDIT_TITLES"), flag("DESKTOP_AUDIT_SHOTS")
        self.note = ""
        try:
            self.max_bytes = int(float(env.get("DESKTOP_AUDIT_MAX_MB") or MAX_MB) * 1024 * 1024)
            if self.max_bytes <= 0:
                raise ValueError
        except (ValueError, OverflowError):
            self.max_bytes = int(MAX_MB * 1024 * 1024)
            self.note = f"DESKTOP_AUDIT_MAX_MB must be a number above 0, using {MAX_MB:g}"
        self.session = uuid.uuid4().hex[:8]
        self.n = self.written = self.lost = 0
        self.error = ""
        self.stack: list[Call] = []
        self.apps: dict[str, tuple[str, str]] = {}  # window id -> (app, title)
        self.torn = False  # the last write was cut: the next record starts a line of its own

    # ---------------- during a call ----------------
    @contextlib.contextmanager
    def call(self, tool: str, args: dict):
        """Around a tool call or a batch step. Tools that tools call for themselves are not recorded."""
        if not self.on or (self.stack and self.stack[-1].tool != "batch"):
            yield
            return
        self.n += 1
        parent = f"{self.session}-{self.stack[-1].n}" if self.stack else None
        c = Call(self.n, tool, args, parent)
        self.stack.append(c)
        try:
            yield
        except BaseException as e:
            c.error = error_code(e)
            raise
        finally:
            self.stack.pop()
            with contextlib.suppress(Exception):
                self.write(self.record(c))

    @property
    def now(self) -> Call | None:
        return self.stack[-1] if self.on and self.stack else None

    def fail(self, e: BaseException | str) -> None:
        """The call answers normally, but it did not do what was asked."""
        if self.now:
            self.now.error = e if isinstance(e, str) else error_code(e)

    def target(self, window: dict | None = None, item: dict | None = None) -> None:
        """The window, and the element if there is one, that the call works on."""
        c = self.now
        if c is None:
            return
        if window and (item or c.app is None):
            if window.get("app"):  # recognized text has no window of its own
                c.app, c.title = window["app"], window.get("title")
        if item:
            c.role = "text (OCR)" if item.get("ocr") else item.get("kind") or item.get("role")
            c.name = None if item.get("ocr") else item.get("name") or item.get("label")

    def begin(self, be, wins: dict | None, point: tuple[int, int] | None = None) -> None:
        """Start of an action without a named window: the app under the point, else the active one."""
        c = self.now
        if c is None or c.app is not None:
            return
        with contextlib.suppress(Exception):
            if point:
                self.target(window_at(be.windows(), *point))
                return
            wid = (wins or {}).get("active", "")
            if wid not in self.apps:
                rows = be.windows()
                self.apps = {w["id"]: (w["app"], w["title"]) for w in rows}
                wid = wid or next((w["id"] for w in rows if w["active"]), "")
            if wid in self.apps:
                self.target(dict(zip(("app", "title"), self.apps[wid])))

    def change(self, changed: bool | None, area: tuple | None) -> None:
        if self.now:
            self.now.changed, self.now.area = changed, area

    def shot(self, when: str, picture) -> None:
        """Keep a picture (a function that returns it) when DESKTOP_AUDIT_SHOTS=1."""
        c = self.now
        if c is None or not self.with_shots:
            return
        try:
            d = self.path.with_name(self.path.name + ".shots")
            d.mkdir(mode=0o700, exist_ok=True)
            name = f"{int(time.time() * 1000):013d}-{self.session}-{c.n}-{when}.jpg"
            with os.fdopen(os.open(d / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
                picture().save(f, format="JPEG", quality=80)
            c.shots.append(name)
            for old in sorted(p.name for p in d.iterdir() if re.fullmatch(r"\d{13}-[0-9a-f]{8}-\d+-\w+\.jpg", p.name))[:-KEEP_SHOTS]:
                (d / old).unlink(missing_ok=True)
        except Exception as e:
            self.error = f"picture not saved ({reason(e)})"

    # ---------------- the file ----------------
    def record(self, c: Call) -> dict:
        r = {"time": c.at.isoformat(timespec="milliseconds"), "session": self.session, "n": c.n, "tool": c.tool,
             "app": sanitize(c.app or "") or None, "role": c.role, "ok": c.error is None, "error": c.error,
             "ms": round((time.perf_counter() - c.t0) * 1000), "changed": c.changed,
             "area": list(c.area) if c.area else None, "batch_id": c.batch, "args": c.args}
        if self.titles:
            r["title"], r["name"] = sanitize(c.title or "") or None, sanitize(c.name or "") or None
        if c.shots:
            r["shots"] = c.shots
        return r

    def write(self, record: dict) -> None:
        line = json.dumps(record, ensure_ascii=False).encode("utf-8", "replace") + b"\n"
        try:
            self.append(b"\n" + line if self.torn else line)
            self.written, self.error, self.torn = self.written + 1, "", False
        except Exception as e:
            self.lost, self.error = self.lost + 1, reason(e)

    def append(self, data: bytes) -> None:
        fd = self.open()
        try:
            if data and (size := os.fstat(fd).st_size) and size + len(data) > self.max_bytes:
                if fcntl is None:  # Windows renames no open file; elsewhere the open one holds the lock
                    os.close(fd)
                    fd = -1
                self.rotate()
                if fd >= 0:
                    os.close(fd)
                    fd = -1
                fd = self.open()
            sent = os.write(fd, data) if data else 0
            if sent != len(data):
                self.torn = True
                raise OSError("the disk is full")
        finally:
            if fd >= 0:
                os.close(fd)

    def open(self) -> int:
        """The log, locked against other servers that write to it, with nobody else allowed to read it."""
        for _ in range(5):
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NONBLOCK", 0)
                         | getattr(os, "O_CLOEXEC", 0), 0o600)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise OSError("not a regular file")
                if fcntl:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                    if not self.path.exists() or not os.path.samestat(os.fstat(fd), os.stat(self.path)):
                        os.close(fd)  # another server rotated it while we waited
                        fd = -1
                        continue
                    if stat.S_IMODE(st.st_mode) != 0o600:
                        os.fchmod(fd, 0o600)
                return fd
            except BaseException:
                if fd >= 0:
                    os.close(fd)
                raise
        raise OSError("the file keeps changing")

    def rotate(self) -> None:
        def numbered(i):
            return self.path.with_name(f"{self.path.name}.{i}") if i else self.path
        for i in range(KEEP, 0, -1):
            if numbered(i - 1).exists():
                os.replace(numbered(i - 1), numbered(i))

    def doctor(self) -> list[tuple[str, bool | None, str]]:
        if not self.on:
            return []
        try:
            self.append(b"")
            broken = ""
        except Exception as e:
            broken = reason(e)
        extra = "".join([", with titles" if self.titles else "", ", with pictures" if self.with_shots else ""])
        rows: list[tuple[str, bool | None, str]] = []
        if broken:
            rows.append(("action journal", False, f"{self.path}: {broken}; {self.lost} records lost"))
        elif self.lost or self.error:
            rows.append(("action journal", None, f"{self.path}: writable now, but {self.lost} records were lost"
                         + (f"; {self.error}" if self.error else "")))
        else:
            rows.append(("action journal", True, f"{self.path}, {self.written} records in this session{extra}"))
        return rows + ([("action journal setting", False, self.note)] if self.note else [])


def reason(e: Exception) -> str:
    return (e.strerror or str(e) or type(e).__name__) if isinstance(e, OSError) else type(e).__name__


def window_at(rows: list[dict], x: int, y: int) -> dict | None:
    """The window under a point: the only one there, or the active one of several. None if that leaves a doubt."""
    there = [w for w in rows if not w["hidden"] and w["x"] <= x < w["x"] + w["w"] and w["y"] <= y < w["y"] + w["h"]]
    return there[0] if len(there) == 1 else next((w for w in there if w["active"]), None)


# ---------------- desktop-control report log.jsonl ----------------

def read_log(paths: list[str]) -> tuple[list[dict], int]:
    """(records, lines that are not records)."""
    rows, bad = [], 0
    for p in paths:
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    r = json.loads(line)
                    rows.append({"tool": str(r["tool"]), "ok": r["ok"] is True, "ms": float(r["ms"]), "time": str(r["time"]),
                                 "error": str(r.get("error") or ""), "session": str(r.get("session")),
                                 "batch_id": r.get("batch_id")})
                except (ValueError, KeyError, TypeError):
                    bad += 1
    return rows, bad


def summary(rows: list[dict], bad: int = 0) -> str:
    if not rows:
        return "no records" + (f", {bad} unreadable lines" if bad else "")
    failed = [r for r in rows if not r["ok"]]
    times = sorted(r["time"] for r in rows)
    total = sum(r["ms"] for r in rows if not r["batch_id"])  # a batch already contains its steps
    out = [f"{len(rows)} records, {len({r['session'] for r in rows})} sessions, {times[0][:19]} to {times[-1][:19]} UTC",
           f"failed: {len(failed)} ({100 * len(failed) / len(rows):.0f}%), time in tools: {total / 1000:.1f} s"]
    if bad:
        out.append(f"unreadable lines: {bad}")
    out += ["", f"{'tool':<18}{'calls':>7}{'failed':>8}{'median ms':>11}{'p95 ms':>9}{'max ms':>9}{'total s':>9}"]
    tools = Counter(r["tool"] for r in rows)
    for tool, n in sorted(tools.items(), key=lambda kv: (-kv[1], kv[0])):
        ms = sorted(r["ms"] for r in rows if r["tool"] == tool)
        bad_n = sum(r["tool"] == tool for r in failed)
        p95 = ms[max(0, -(-len(ms) * 95 // 100) - 1)]
        out.append(f"{tool:<18}{n:>7}{bad_n:>8}{statistics.median(ms):>11.0f}{p95:>9.0f}{ms[-1]:>9.0f}{sum(ms) / 1000:>9.1f}")
    if failed:
        out += ["", "errors:"]
        out += [f"{n:>7}  {tool}: {code or 'error'}"
                for (tool, code), n in Counter((r["tool"], r["error"]) for r in failed).most_common(20)]
    return "\n".join(sanitize(line) for line in out)


def report(args: list[str]) -> int:
    if not args or args[0].startswith("-"):
        print("usage: desktop-control report LOG.jsonl [LOG.jsonl.1 ...]", file=sys.stderr)
        return 2
    try:
        print(summary(*read_log(args)))
    except OSError as e:
        print(f"desktop-control report: {e.filename}: {e.strerror}", file=sys.stderr)
        return 1
    return 0
