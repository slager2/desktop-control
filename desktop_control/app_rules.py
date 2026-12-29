"""DESKTOP_ALLOW_APPS and DESKTOP_DENY_APPS: apps the agent may not touch, read or see. A deny beats an allow.

The rules sit on the backend instance (attach): every picture, window list, click, key and element call of the
server passes through them, so a tool cannot forget to ask. With neither variable set nothing is wrapped.

A window is judged by its app name only, never by its title: a web page picks its own title. What cannot be told
is refused: a picture without a window list, a key without a known active window.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

from PIL import Image

from . import desktop_entry
from .apps import _argv
from .backends.base import ANYWHERE, Backend, BackendError

HIDDEN = "[hidden]"
ALLOW, DENY = "DESKTOP_ALLOW_APPS", "DESKTOP_DENY_APPS"
READS = ("a11y_tree", "a11y_text", "a11y_field", "a11y_focused", "a11y_glance", "a11y_reveal", "window_maximized")
ELEMENTS = (*READS, "a11y_act", "a11y_set_text", "a11y_choose", "a11y_focus", "focus", "window_do")
WRAPPED = ("windows", "window_ids", "window_title", "covering", "grab", "move", "click", "scroll", "button", "keys",
           "hold", "type_text", "paste_html", "launch", *ELEMENTS)
# Combos that lead out of the allowed window (never complete: they can be reassigned, so the active window
# is checked before and after every key as well).
WAYS_OUT = {frozenset(c.split("+")) for c in ("alt+Tab", "alt+shift+Tab", "alt+F2", "alt+space", "alt+F3", "ctrl+Escape",
                                              "ctrl+shift+Escape")}
WAYS_OUT_MAC = {frozenset(c.split("+")) for c in ("super+Tab", "super+shift+Tab", "super+space")}
_EXT = re.compile(r"\.(exe|app|desktop|appimage)$")


def app_names(app: str) -> set[str]:
    """What an app may be called in the lists: its whole name and its parts between dots."""
    a = _EXT.sub("", app.strip().casefold())
    return {a, app.strip().casefold(), *a.split(".")} - {""}


def read_list(value: str) -> frozenset[str]:
    return frozenset(_EXT.sub("", n.strip().casefold()) for n in value.split(",")) - {""}


def loose(names) -> set[str]:
    """The names and the same without separators: denying cosmic-files also denies com.system76.CosmicFiles (but
    denying kate not skate). For DENY only, where a wrong hit merely refuses: in ALLOW it could open another app,
    and list_windows shows the exact name to put there."""
    return {*names, *(re.sub(r"[-_\s]+", "", n) for n in names)} - {""}


def way_out(combo: str, mac: bool) -> bool:
    k = frozenset(combo.split("+"))
    if mac:
        return k in WAYS_OUT_MAC or k in WAYS_OUT
    return "super" in k or {"ctrl", "alt"} <= k or k in WAYS_OUT


def opener(target: str) -> str | None:
    """The desktop id of the app that opens a URL or a file; None when that cannot be told."""
    def ask(*args: str) -> str:
        p = subprocess.run(["xdg-mime", "query", *args], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=5)
        return p.stdout.strip()
    if not sys.platform.startswith("linux"):
        return None
    try:
        scheme, sep, rest = target.partition("://")
        if not sep and re.match(r"[a-z][a-z0-9+.-]+:", target, re.IGNORECASE):
            scheme, sep = target.partition(":")[0], ":"
        if sep and scheme.casefold() != "file":
            kind = f"x-scheme-handler/{scheme.casefold()}"
        else:
            kind = ask("filetype", os.path.expanduser(rest if sep else target))
        return ask("default", kind).removesuffix(".desktop") or None if kind else None
    except (OSError, subprocess.SubprocessError):
        return None


# Run many apps: an entry that starts through one of them does not speak for it.
INTERPRETER = re.compile(r"(python|pypy|perl|ruby|node|java|gjs|bash|sh|dash|zsh|wine|electron)[\d.]*")


class AppRules:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.allow, self.deny = read_list(env.get(ALLOW, "")), read_list(env.get(DENY, ""))
        self.on = bool(self.allow or self.deny)
        self.be = self.attached = None
        self.apps: dict[str, str] = {}  # window id: app, as of the last window list

    # ---- decisions ----
    def allowed(self, app: str) -> bool:
        return not self.denied(app) and (not self.allow or bool(app_names(app) & self.allow))

    def denied(self, app: str) -> bool:
        return bool(loose(app_names(app)) & loose(self.deny))

    def refusal(self, app: str) -> BackendError:
        why = f"is in {DENY}" if self.denied(app) else f"is not in {ALLOW}"
        return BackendError(f'the app "{app or "unknown"}" {why}: the user closed it to the agent, nothing was done')

    def check_window(self, w: dict) -> None:
        if self.on and not self.allowed(w["app"]):
            raise self.refusal(w["app"])

    def _redact(self, w: dict) -> dict:
        return w if self.allowed(w["app"]) else {**w, "title": HIDDEN}

    def scene(self) -> tuple[list[tuple[tuple[int, int, int, int], str]], bool]:
        """([(box, app)] of the windows on the screen, bottom to top; whether that order is known)."""
        rows = self.be.windows()
        if not getattr(self.be, "lists_all_windows", True):
            raise BackendError(f"{ALLOW if self.allow else DENY} is set, but this system does not tell which windows are open: "
                               "nothing was done. Run doctor")
        try:
            boxes, known = self.be.on_screen(rows)
        except Exception:
            boxes, known = Backend.on_screen(self.be, rows)
        apps = {w["id"]: w["app"] for w in rows}
        return [(box, apps[i]) for i, box in boxes], known

    def check_path(self, a: tuple[int, int], b: tuple[int, int]) -> None:
        """Refuse unless the pointer may go straight from a to b: every point of the way counts, also a touched corner.

        Only crossings with window edges and the stretches between them are looked at. All in whole numbers, since
        rounding could step over a corner: positions along the way are counted in steps of 1/n, and with
        n = 2|dx||dy| every crossing and every middle between two crossings is a whole step."""
        if not self.on:
            return
        wins, known = self.scene()
        dx, dy = b[0] - a[0], b[1] - a[1]
        n = 2 * (abs(dx) or 1) * (abs(dy) or 1)
        near, placed, cuts = [], [], {0, n}
        for (x0, y0, x1, y1), app in wins:
            if x0 > max(a[0], b[0]) or x1 <= min(a[0], b[0]) or y0 > max(a[1], b[1]) or y1 <= min(a[1], b[1]):
                continue
            near.append((x0 * n, y0 * n, x1 * n, y1 * n, app))
            if (x0, y0, x1, y1) != ANYWHERE:  # that one may be anywhere, but is not known to be here
                placed.append(near[-1])
            cuts.update((x - a[0]) * (n // dx) for x in (x0, x1) if dx)
            cuts.update((y - a[1]) * (n // dy) for y in (y0, y1) if dy)
        steps = sorted(c for c in cuts if 0 <= c <= n)
        steps += [(p + q) // 2 for p, q in zip(steps, steps[1:])]
        ok = {app: self.allowed(app) for *_, app in near}
        for i in steps if a != b else (0,):
            x, y = a[0] * n + dx * i, a[1] * n + dy * i
            here = [app for x0, y0, x1, y1, app in near if x0 <= x < x1 and y0 <= y < y1]
            for app in here[-1:] if known else here:
                if not ok[app]:
                    raise self.refusal(app)
            if self.allow and not any(x0 <= x < x1 and y0 <= y < y1 for x0, y0, x1, y1, _ in placed):
                raise BackendError(f"no window of an app from {ALLOW} is known at this point: nothing was done")

    def active_app(self) -> str | None:
        """The app of the active window; None when unknown."""
        if not getattr(self.be, "active_is_known", True):
            return None
        ids = self.raw_ids(active_only=True)  # cheap where the window list is not (KDE)
        if ids is not None:
            if ids["active"] not in self.apps:
                self.be.windows()
            return self.apps.get(ids["active"])
        return next((w["app"] for w in self.be.windows() if w["active"]), None)

    def check_active(self) -> None:
        app = self.active_app()
        if app is not None:
            if not self.allowed(app):
                raise self.refusal(app)
        elif self.allow or any(not self.allowed(a) for _, a in self.scene()[0]):
            raise BackendError(f"it is not known which window is active, and {ALLOW if self.allow else DENY} is set: nothing was pressed")

    def foreign_active(self) -> str:
        """After a key: a remark when a window closed to the agent is active now."""
        if not self.on:
            return ""
        try:
            app = self.active_app()
        except Exception:
            app = None
        return "" if app is None or self.allowed(app) else (
            f'the active window now belongs to "{app}", which the user closed to the agent: keys are refused until an '
            "allowed window is active (focus_window)")

    def check_keys(self, combos: list[str]) -> None:
        if not self.allow:
            return
        for c in combos:
            if way_out(c, getattr(self.be, "name", "") == "macos"):
                raise BackendError(f"{c} is refused while {ALLOW} is set (it can lead to other apps): nothing was pressed")

    def check_launch(self, app: str) -> None:
        linux = sys.platform.startswith("linux")
        argv = _argv(app) or [app]
        said = {app, re.split(r"[\\/]", argv[0])[-1]}
        is_target = "://" in app or app.startswith(("/", "~", ".")) or re.match(r"[a-z][a-z0-9+.-]+:(?![\\/])", app, re.IGNORECASE)
        if is_target and not (os.name == "nt" and argv[0].lower().endswith(".exe")):
            i = opener(app)
            if i is None:
                raise BackendError(f"it is not known which app opens {app}, and {ALLOW if self.allow else DENY} is set: nothing was started")
            names = {i}
        else:
            i = next(iter(desktop_entry.find_ids(app)), None) if linux else None
            names = {i} if i else said - ({app} if re.search(r"\s.*[./\\]", app) else set())  # not from the arguments
            # Exec-based matches tighten DENY checks (e.g. launch("cosmic-files") vs com.system76.CosmicFiles)
            # without ever expanding ALLOW (preventing launch("python3") via an allowed Python .desktop entry).
            prog = os.path.basename(argv[0])
            deny_extra = set(desktop_entry.find_ids_by_exec(prog)) if linux and not INTERPRETER.fullmatch(prog) else set()
        if i and linux:
            names.add(os.path.basename(desktop_entry.desktop_program(desktop_entry.exec_for(i) or [])))
        names.discard("")
        for n in names | said | (deny_extra if not is_target else set()):
            if self.denied(n):
                raise self.refusal(n)
        low = app.strip().casefold()
        if not linux and any(low in d or d in low for d in self.deny if low):  # the OS searches by a part of the name
            raise self.refusal(app)
        if self.allow and not any(self.allowed(n) for n in names):
            raise self.refusal(i or app)

    # ---- pictures ----
    def _paint(self, img: Image.Image, left: int, top: int, scene) -> Image.Image:
        """Black over every closed window, except where an allowed window is known to lie on top."""
        wins, known = scene
        out, painted = img, False
        for (x0, y0, x1, y1), app in wins if known else sorted(wins, key=lambda w: not self.allowed(w[1])):
            box = max(0, x0 - left), max(0, y0 - top), min(img.width, x1 - left), min(img.height, y1 - top)
            if box[0] >= box[2] or box[1] >= box[3]:
                continue
            if not self.allowed(app):
                out = out if painted else img.copy()  # a backend may hand out a frame it keeps
                painted = True
                out.paste((0, 0, 0), box)
            elif painted:
                out.paste(img.crop(box), box)
        return out

    # ---- on the backend ----
    def attach(self, be) -> None:
        """Watch this backend instance. After the agent's cursor, so that a refused click does not animate it."""
        self.be = be
        if not self.on or be is None or self.attached is be:
            return
        self.attached = be
        raw = {name: getattr(be, name) for name in WRAPPED}
        self.raw_ids = raw["window_ids"]
        be.check_target = self.check_active

        def windows():
            rows = raw["windows"]()
            self.apps = {w["id"]: w["app"] for w in rows}
            return [self._redact(w) for w in rows]

        def hidden(wid: str) -> bool:
            if wid not in self.apps:
                be.windows()
            return not self.allowed(self.apps.get(wid, ""))

        def window_ids(active_only=False):
            r = raw["window_ids"](active_only=active_only)
            if r and r["ids"]:
                r = {**r, "ids": {i: HIDDEN if t is not None and hidden(i) else t for i, t in r["ids"].items()}}
            return r

        def window_title(wid):
            t = raw["window_title"](wid)
            return HIDDEN if t is not None and hidden(wid) else t

        def covering(window):
            over = raw["covering"](window)
            if not over:
                return over
            rows = {w["id"]: w for w in be.windows()}
            boxes, known = be.on_screen(list(rows.values()))
            at = next((n for n, (i, _) in enumerate(boxes) if i == window["id"]), None)
            if at is None or not known:
                return None
            a = boxes[at][1]
            return [rows[i]["title"] for i, b in boxes[at + 1:] if a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]]

        def grab(left, top, width, height):
            before = self.scene()
            img = raw["grab"](left, top, width, height)
            after = self.scene()
            img = self._paint(img, left, top, after)
            return img if after == before else self._paint(img, left, top, before)  # moved meanwhile: both places

        def pointer(name):
            def run(x, y, *a, **kw):
                mods = kw.get("modifiers") or (a[2] if name == "click" and len(a) > 2 else None) or []
                if self.allow and "super" in mods and be.name != "macos":
                    raise BackendError(f"super with a click is refused while {ALLOW} is set: nothing was clicked")
                self.check_path((x, y), (x, y))
                return raw[name](x, y, *a, **kw)
            return run

        def button(name, down):
            if down and be.cursor_is_real:
                at = be.cursor()
                self.check_path(at, at)
            return raw["button"](name, down)

        def keys(combos):
            self.check_keys(combos)
            for n, c in enumerate(combos):
                try:
                    self.check_active()
                except BackendError as e:
                    raise BackendError(f"pressed {n} of {len(combos)} keys, then stopped: {e}") if n else e
                raw["keys"]([c])

        def hold(combo, *a, **kw):
            self.check_keys([combo])
            self.check_active()
            return raw["hold"](combo, *a, **kw)

        def typing(name):
            def run(*a, **kw):
                self.check_active()
                return raw[name](*a, **kw)
            return run

        def element(name):
            def run(window, *a, **kw):
                self.check_window(window)
                return raw[name](window, *a, **kw)
            return run

        def launch(app, *a, **kw):
            self.check_launch(app)
            return raw["launch"](app, *a, **kw)
        for f in (windows, window_ids, window_title, covering, grab, button, keys, hold, launch):
            setattr(be, f.__name__, f)
        for name in ("move", "click", "scroll"):
            setattr(be, name, pointer(name))
        for name in ("type_text", "paste_html"):
            setattr(be, name, typing(name))
        for name in ELEMENTS:
            setattr(be, name, element(name))

    # ---- doctor ----
    def doctor(self) -> list[tuple[str, bool | None, str]]:
        if not self.on:
            return []
        what = "; ".join(f"{name}: {', '.join(sorted(v))}" for name, v in ((ALLOW, self.allow), (DENY, self.deny)) if v)
        try:
            _, known = self.scene()
        except Exception as e:
            return [("app rules", False, f"{what}; the window list cannot be read, so pictures and clicks are refused: {e}")]
        order = "known" if known else "NOT known: closed windows are blacked out whole, also where another window covers them"
        rows: list[tuple[str, bool | None, str]] = [("app rules", True, f"{what}; window order {order}")]
        if not getattr(self.be, "active_is_known", True):
            rows.append(("app rules: keyboard", False, "the active window is not known reliably here: keys may be refused"))
        return rows
