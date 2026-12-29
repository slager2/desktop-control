"""GNOME on Wayland, through Mutter's own D-Bus interfaces (see gnome_helper.py): no portal, so no dialog.

  screenshots  org.gnome.Mutter.ScreenCast, frames over PipeWire
  mouse, keys  org.gnome.Mutter.RemoteDesktop
  text         pasted: the clipboard of the RemoteDesktop session, which also tells whether the text was read
  human        org.gnome.Mutter.IdleMonitor (it counts our input too, as every idle clock the server uses)
  windows, pointer position   our GNOME Shell extension (`desktop-control gnome-extension`), else "Window Calls"
                              (windows only), else AT-SPI, which misses windows and does not know where they are

What is missing (no gi, no Mutter interface) falls back to what WaylandBackend does on GNOME.
GNOME shows its screen-sharing mark in the panel while the session runs. Stopping it there ends the session: the
next call says so and does nothing.
"""
from __future__ import annotations

import json
import time

from PIL import Image

from .. import clipboard
from ..gnome import PACKAGES, UUID, GnomeSession, extension_dir
from ..keys import MODIFIERS, PUNCT_CHAR
from ..xkb_layout import layout_moving
from .base import ANYWHERE, SECRET_CLEARED, SECRET_HINT, BackendError
from .wayland import CHARS, CLIP_LOST, CLIP_TYPES, EVDEV, SYS_PY, WaylandBackend, _split, bbox

BUTTONS = {"left": 0x110, "right": 0x111, "middle": 0x112}
KEYSYMS = {"ctrl": 0xffe3, "shift": 0xffe1, "alt": 0xffe9, "super": 0xffeb,
           "Escape": 0xff1b, "BackSpace": 0xff08, "Tab": 0xff09, "Return": 0xff0d, "space": 0x20, "Caps_Lock": 0xffe5,
           "Print": 0xff61, "Home": 0xff50, "Left": 0xff51, "Up": 0xff52, "Right": 0xff53, "Down": 0xff54, "Prior": 0xff55,
           "Next": 0xff56, "End": 0xff57, "Insert": 0xff63, "Delete": 0xffff, "Menu": 0xff67,
           **{f"F{i}": 0xffbd + i for i in range(1, 13)}}
PASTE_WAIT = 2.0    # s for the program to ask for the pasted text
RETRY = 30.0        # s before a helper that did not start is tried again
EXTENSION_HINT = "run `desktop-control gnome-extension`, then log out and in"


class GnomeBackend(WaylandBackend):
    def __init__(self) -> None:
        super().__init__()
        self._session = GnomeSession(SYS_PY)
        self._ping: dict | None = None
        self._why, self._ask_again = "", 0.0
        self._ext_ok: bool | None = None

    def _cleanup_helpers(self) -> None:
        super()._cleanup_helpers()
        self._session.close()

    # ---------------- what is there ----------------
    def _mutter(self) -> bool:
        """Do Mutter's interfaces answer? A "no" is asked again later."""
        if self._ping is None and time.monotonic() >= self._ask_again:
            try:
                self._ping, self._why = self._session.ask("ping"), ""
            except BackendError as e:
                self._why, self._ask_again = str(e), time.monotonic() + RETRY
        return self._ping is not None

    def _pictures(self) -> bool:
        return self._mutter() and not self._ping["gst"]

    def _state(self) -> dict | None:
        """The extension's view of the desktop, None without it."""
        if self._ext_ok is False or not self._mutter():
            return None
        try:
            state = json.loads(self._session.ask("shell", method="State", sig="", args=[])["value"])
        except BackendError:
            if self._ext_ok:  # it was there: an AT-SPI list in its place would hide windows
                raise
            self._ext_ok = False  # GNOME loads extensions only at login
            return None
        self._ext_ok = True
        return state

    def _has_state(self) -> bool:
        if self._ext_ok is None:
            self._state()
        return bool(self._ext_ok)

    # ---------------- screen ----------------
    def _probe_monitors(self) -> list[dict]:
        if not self._mutter():
            return super()._probe_monitors()
        return [{k: m[k] for k in ("left", "top", "width", "height")} for m in self._session.ask("monitors")["monitors"]]

    def monitors(self) -> list[dict]:
        if self._mutter() and (mons := self._probe_monitors()):
            return bbox(mons)
        return super().monitors()

    def grab(self, left: int, top: int, width: int, height: int) -> Image.Image:
        if not self._pictures():
            return super().grab(left, top, width, height)
        r = self._session.ask("grab", left=left, top=top, width=width, height=height)
        if not r["parts"]:
            raise BackendError(f"({left},{top}) {width}x{height} is outside every monitor: nothing to show there")
        out, at = Image.new("RGB", (width, height)), 0
        for p in r["parts"]:
            x0, y0, x1, y1 = p["box"]
            img = Image.frombuffer("RGB", tuple(p["size"]), r["payload"][at:at + p["len"]], "raw", "BGRX", p["stride"], 1)
            at += p["len"]
            size = x1 - x0, y1 - y0
            if img.size != size:
                img = img.resize(size, Image.LANCZOS, box=p["src"])
            out.paste(img, (x0 - left, y0 - top))
        return out

    @property
    def cheap_frames(self) -> bool:
        return self._pictures() or super().cheap_frames

    @property
    def cursor_is_real(self) -> bool:
        return self._has_state()

    @cursor_is_real.setter
    def cursor_is_real(self, value: bool) -> None:
        self._ext_ok = bool(value)

    def _real_cursor(self) -> tuple[int, int]:
        state = self._state()
        if state is None:
            raise BackendError("the GNOME extension does not answer")
        return tuple(state["pointer"])

    # ---------------- input ----------------
    def _send(self, *events: list) -> None:
        self._session.ask("input", events=list(events))

    def _let_go(self) -> None:
        try:
            self._session.release()
        except BackendError:
            pass

    def _move(self, x: int, y: int) -> None:
        if not self._mutter():
            return super()._move(x, y)
        self._send(["move", x, y])
        self._last, self._moved = (x, y), True
        if self.cursor_is_real:
            try:
                self._verify_pointer(x, y)
            except BackendError:
                self._let_go()  # a drag that lost its way ends here
                raise

    def _button(self, button: str, down: bool, idx: int) -> None:
        if not self._mutter():
            return super()._button(button, down, idx)
        self._send(["button", BUTTONS[button], down])

    def click(self, x: int, y: int, button: str = "left", clicks: int = 1, modifiers: list[str] | None = None) -> None:
        if not self._mutter():
            return super().click(x, y, button, clicks, modifiers)
        if button not in BUTTONS:
            raise BackendError("button: left, right or middle")
        mods = list(modifiers or [])
        if bad := [m for m in mods if m not in MODIFIERS]:
            raise BackendError(f"unknown modifiers: {bad}")
        self.move(x, y)
        code = BUTTONS[button]
        try:
            if mods:
                self._send(*[["sym", KEYSYMS[m], True] for m in mods])
            for i in range(max(1, min(clicks, 3))):
                if i:
                    time.sleep(0.05)
                self.check_stop()
                self._send(["button", code, True], ["sleep", 0.01], ["button", code, False])
            if mods:
                self._send(*[["sym", KEYSYMS[m], False] for m in reversed(mods)])
        except BaseException:
            self._let_go()
            raise

    def scroll(self, x: int, y: int, direction: str, amount: int) -> None:
        if not self._mutter():
            return super().scroll(x, y, direction, amount)
        if direction not in ("up", "down", "left", "right"):
            raise BackendError("direction: up, down, left or right")
        self.move(x, y)
        axis, step = {"up": (0, -1), "down": (0, 1), "left": (1, -1), "right": (1, 1)}[direction]
        for i in range(max(1, min(amount, 30))):
            if i:
                time.sleep(0.01)
            self.check_stop()
            self._send(["wheel", axis, step])

    def _key(self, combo: str) -> tuple[list[int], list]:
        """'ctrl+shift+t' -> (modifier keysyms, [["sym"|"key", code]...] for the key itself). A keysym follows the
        layout in use, and when that layout lacks it nothing is pressed (the helper notices). Only a shortcut whose
        letter every Latin layout of the user has in its US place goes by position, as a hand on the keyboard
        would press it: under a Russian layout too."""
        mods, key = _split(combo)
        if bad := [m for m in mods if m not in MODIFIERS]:
            raise BackendError(f'unknown modifier "{bad[0]}"')
        syms = [KEYSYMS[m] for m in mods]
        if key in KEYSYMS:
            return syms, ["sym", KEYSYMS[key]]
        if key in EVDEV:  # F13..F24: layouts put other names on them
            return syms, ["key", EVDEV[key]]
        char = PUNCT_CHAR.get(key, key)
        if char not in CHARS:
            raise BackendError(f'unknown key "{key}": type it with type_text')
        code, shifted = CHARS[char]
        if set(mods) & {"ctrl", "alt", "super"} and not layout_moving(self._layouts(), char):
            return syms + ([KEYSYMS["shift"]] if shifted and "shift" not in mods else []), ["key", code]
        return syms, ["sym", ord(char)]

    def _layouts(self) -> list[str]:
        """The user's layouts as xkb_layout.py names them; an input method (ibus) types on a US keyboard."""
        out = []
        for kind, name in self._session.ask("layouts")["sources"]:
            base, _, variant = name.partition("+")
            out.append("us" if kind != "xkb" else f"{base}({variant})" if variant else base)
        return out or ["us"]

    def _press(self, combo: str, wait=None) -> None:
        syms, key = self._key(combo)
        try:
            self._send(*[["sym", s, True] for s in syms])
            try:
                self._send([*key, True])
            except BackendError as e:
                if key[0] == "sym" and key[1] < 0x7f and "did not take" in str(e):
                    raise BackendError(f'"{combo}" not pressed: the keyboard layout in use has no such key. '
                                       "Type text with type_text, or switch the layout (super+space)")
                raise
            if wait:
                wait()
            self._send([*key, False], *[["sym", s, False] for s in reversed(syms)])
        except BaseException:
            self._let_go()
            raise

    def keys(self, combos: list[str]) -> None:
        if not self._mutter():
            return super().keys(combos)
        for c in combos:
            self._key(c)  # an unknown name refuses the whole sequence before anything is pressed
        for i, combo in enumerate(combos):
            if i:
                time.sleep(0.06)
            self.check_stop()
            self._press(combo)

    def hold(self, combo: str, ms: int, wait) -> None:
        if not self._mutter():
            return super().hold(combo, ms, wait)
        self._press(combo, wait)

    def release_all(self) -> None:
        self._let_go()
        self._buttons_down.clear()
        if not self._ping:
            super().release_all()

    # ---------------- text and clipboard ----------------
    def _can_paste(self) -> bool:
        return self._mutter() or super()._can_paste()

    def _offer(self, offers: dict[str, bytes]) -> int:
        return self._session.ask("clip_set", b"".join(offers.values()), offers=[[t, len(d)] for t, d in offers.items()])["turn"]

    def _clip_types(self) -> tuple[list[str], int]:
        r = self._session.ask("clip_types")
        return r["types"], r["turn"]

    def _save_clip(self) -> tuple[dict[str, bytes], list[str]]:
        """(what to put back, types that could not be read); {SECRET_HINT: b""} for a secret, which is not read."""
        types, turn = self._clip_types()
        types = [t for t in types if t not in clipboard.NOT_CONTENT]
        if SECRET_HINT in types:
            return {SECRET_HINT: b""}, []
        if not types:
            return {}, []
        main = next((t for t in CLIP_TYPES if t in types), types[0])
        got, lost = {}, []
        for t in [main, *(t for t in types if t != main)]:
            if main == "image/png" and t != main and t.startswith("image/"):
                continue  # the same picture again, often huge
            try:
                got[t] = self._session.ask("clip_read", mime=t)["payload"]
            except BackendError as e:
                if t == main:
                    raise BackendError(f"nothing pasted: the clipboard could not be saved ({e}) and would be lost")
                lost.append(t)
        if self._clip_types()[1] != turn:
            raise BackendError("nothing pasted: the clipboard changed while it was being saved")
        return got, lost

    def _paste(self, offers: dict[str, bytes], combo: str, saved: tuple[dict, list], confirm=None) -> None:
        """Offer, press the paste keys, see that the program asked for it, put the user's clipboard back."""
        turn = self._offer({**offers, SECRET_HINT: b"secret"})
        try:
            time.sleep(0.05)  # GNOME's own clipboard keeper reads it at once; what comes later is the program
            if confirm:
                confirm()
            t0 = time.monotonic()
            self.keys([combo])
            if not self._session.ask("clip_wait", since=time.monotonic() - t0, wait=PASTE_WAIT)["read"]:
                raise BackendError("the program did not ask for the pasted text: it was NOT typed. Is a text field focused?")
            self.wait_after_paste(0.3)
        finally:
            self._put_back(turn, *saved)

    def _put_back(self, turn: int, offers: dict[str, bytes], lost: list[str]) -> None:
        try:
            if self._clip_types()[1] != turn:
                return  # somebody copied meanwhile
            secret = SECRET_HINT in offers
            self._offer({} if secret else offers)
            if secret:
                self.clip_note = SECRET_CLEARED
            elif lost:
                self.clip_note = "the clipboard was restored without " + ", ".join(lost[:5])
        except BackendError as e:
            self.clip_note = f"{CLIP_LOST} ({e})"

    def _paste_plan(self, plan: list[tuple[str, str]], combo: str) -> None:
        if not self._mutter() or combo == "shift+Insert":  # an old terminal takes the other clipboard: wl-copy
            return super()._paste_plan(plan, combo)
        saved = self._save_clip() if any(kind == "text" for kind, _ in plan) else ({}, [])
        for kind, chunk in plan:
            self.check_stop()
            if kind == "text":
                data = chunk.encode()
                self._paste(dict.fromkeys(("text/plain;charset=utf-8", "text/plain", "UTF8_STRING"), data), combo, saved)
            else:
                self.keys([{"newline": "shift+Return", "tab": "Tab", "return": "Return"}[kind]])

    def paste_html(self, html: str, text: str, confirm=None) -> str:
        if not self._mutter():
            return super().paste_html(html, text, confirm)
        app = self._active_app()
        if not app:
            raise BackendError("could not tell which window is active: nothing pasted")
        if self._paste_combo_for(app):
            raise BackendError("a terminal does not take HTML: nothing pasted, use type_text without html")
        plain = text.encode()
        self._paste({"text/html": html.encode(), "text/plain;charset=utf-8": plain, "UTF8_STRING": plain}, "ctrl+v",
                    self._save_clip(), confirm)
        return ""

    def clip_read(self) -> str | None:
        if not self._mutter():
            return super().clip_read()
        return clipboard.read(lambda: self._clip_types()[0], lambda t: self._session.ask("clip_read", mime=t)["payload"])

    def clip_write(self, text: str) -> None:
        if not self._mutter():
            return super().clip_write(text)
        data = text.encode("utf-8", "replace")
        self._offer(dict.fromkeys(("text/plain;charset=utf-8", "text/plain", "UTF8_STRING"), data) if data else {})
        if (self.clip_read() or "") != data.decode():
            raise BackendError("copying is NOT confirmed: the clipboard holds something else now")

    # ---------------- windows ----------------
    @property
    def lists_all_windows(self) -> bool:
        return self.active_is_known  # an AT-SPI list lacks every program without accessibility

    @property
    def active_is_known(self) -> bool:
        return self._has_state() or WaylandBackend.active_is_known.fget(self)

    def _rows(self, state: dict) -> list[dict]:
        # with the desktop counted in physical pixels a program at 200 % still counts in its own, see _atspi
        physical = all(m["scale"] == 1 for m in self._session.ask("monitors")["monitors"])
        rows = []
        for w in state["windows"]:
            if not w["kind"]:
                x, y, width, height = w["frame"]
                rows.append({"id": w["id"], "title": w["title"], "app": w["app"], "pid": w["pid"], "x": x, "y": y, "w": width,
                             "h": height, "cx": w["buffer"][0], "cy": w["buffer"][1], "active": w["active"],
                             "desk": w["desk"], "hidden": w["minimized"] or not w["here"],
                             "zoom": w["scale"] if physical else 1})
        return rows

    def _windows(self) -> list[dict]:
        if (state := self._state()) is not None:
            return self._rows(state)
        rows = super()._windows()
        if any(str(w["id"]).startswith("atspi:") for w in rows):  # AT-SPI does not know where a Wayland window is
            rows = [{**w, "unplaced": True} for w in rows]
        return rows

    def window_ids(self, active_only: bool = False) -> dict | None:
        if (state := self._state()) is None:
            return super().window_ids(active_only)
        rows = [w for w in state["windows"] if not w["kind"]]
        return {"active": next((w["id"] for w in rows if w["active"]), ""),
                "ids": None if active_only else {w["id"]: w["title"] for w in rows}}

    def window_title(self, wid: str) -> str | None:
        return next((w["title"] for w in self.windows() if w["id"] == wid), None)

    def on_screen(self, rows):
        """With the extension: bottom to top, menus and tooltips count for their program. While the overview or
        the alt+Tab list shows previews, every window may be anywhere."""
        try:
            state = self._state()
            previews = state["previews"] if state else self._mutter() and self._session.ask("overview")["open"]
        except BackendError:
            previews = True  # not known
        if previews:
            return [(w["id"], ANYWHERE) for w in rows], False
        if state is None:
            return super().on_screen(rows)
        ids = {w["id"] for w in rows}
        by_pid = {w["pid"]: w["id"] for w in rows}
        out = []
        for w in state["windows"]:
            wid = w["id"] if w["id"] in ids else by_pid.get(w["pid"])
            if wid is not None and w["here"] and not w["minimized"]:
                x, y, width, height = w["frame"]
                out.append((wid, (x, y, x + width, y + height)))
        return out, True

    def covering(self, window: dict) -> list[str] | None:
        if (state := self._state()) is None:
            return None
        rows = [w for w in state["windows"] if w["here"] and not w["minimized"]]
        at = next((n for n, w in enumerate(rows) if w["id"] == window["id"]), None)
        if at is None:
            raise BackendError("the window is minimized or on another workspace")
        x, y, w, h = rows[at]["frame"]
        return [o["title"] for o in rows[at + 1:] if o["frame"][0] < x + w and x < o["frame"][0] + o["frame"][2]
                and o["frame"][1] < y + h and y < o["frame"][1] + o["frame"][3]]

    def _do(self, window: dict, action: str, a: int = 0, b: int = 0) -> None:
        why = self._session.ask("shell", method="Do", sig="tsii", args=[int(window["id"]), action, a, b])["value"]
        if why:
            raise BackendError(f"{why}: nothing was done")

    def focus(self, window: dict) -> None:
        if str(window["id"]).startswith("atspi:") or not self._has_state():
            return super().focus(window)
        self._do(window, "activate")

    def window_do(self, window: dict, action: str, box: tuple[int, int] | None = None) -> None:
        if self._has_state():
            return self._do(window, action, *(box or (0, 0)))
        method, args = {"close": "Close", "minimize": "Minimize", "maximize": "Maximize", "move": "Move", "resize": "MoveResize",
                        "restore": "Unminimize" if window["hidden"] else "Unmaximize"}[action], box or ()
        if action == "resize":  # its Resize also moves the window by the width of its shadow
            args = (window["x"], window["y"], *args)
        if str(window["id"]).startswith("atspi:") or self._gnome_ext(method, "--", str(window["id"]), *map(str, args)) is None:
            raise BackendError(f"GNOME gives other programs no way to {action} a window without an extension: nothing was "
                               f"done; {EXTENSION_HINT}")

    def window_maximized(self, window: dict) -> bool | None:
        state = self._state()
        return next((w["maximized"] for w in state["windows"] if w["id"] == window["id"]), None) if state else None

    def _atspi(self, w: dict, *args: str, stdin: dict | None = None) -> dict:
        """Where the desktop is counted in physical pixels, a window at 200 % counts its own in halves."""
        zoom = w.get("zoom", 1)
        if zoom != 1 and stdin and "points" in stdin:
            stdin = {**stdin, "points": [[p / zoom for p in point] for point in stdin["points"]]}
        r = super()._atspi(w, *args, stdin=stdin)
        if zoom != 1 and r.get("coords") == "window":
            for i in (r, *r.get("items", [])):
                for k in ("x", "y", "w", "h"):
                    if isinstance(i.get(k), (int, float)):
                        i[k] = round(i[k] * zoom)
        return r

    # ---------------- misc ----------------
    def idle_ms(self) -> int | None:
        if not self._mutter():
            return super().idle_ms()
        return self._session.ask("idle")["idle"]

    def doctor(self) -> list[tuple[str, bool | None, str]]:
        if not self._mutter():
            return [("GNOME remote control", False, f"{self._why}: no screenshots without a dialog, no input without dotool. "
                     f"Install what is missing: {PACKAGES}"), *super().doctor()]
        rows: list[tuple[str, bool | None, str]] = [
            ("Wayland session", True, "compositor: gnome, through Mutter's D-Bus interfaces; the panel shows the "
             "screen-sharing mark while the server uses them")]
        try:
            mons = self._session.ask("monitors")["monitors"]
            rows.append(("monitors", True, ", ".join(
                f"{m['connector']} {m['width']}x{m['height']} at ({m['left']}, {m['top']}), scale {m['ui_scale']:g}" for m in mons)))
            m = mons[0]
        except BackendError as e:
            m = None
            rows.append(("monitors", False, str(e)))
        if self._ping["gst"]:
            rows.append(("screenshot", False, f"{self._ping['gst']}: {PACKAGES}"))
        elif m:
            try:
                img = self.grab(m["left"], m["top"], m["width"], m["height"])
                rows.append(("screenshot", True, f"org.gnome.Mutter.ScreenCast, test capture {img.width}x{img.height}"))
            except BackendError as e:
                rows.append(("screenshot", False, str(e)))
        ext = self._has_state()
        read_back = "each move is read back" if ext else "GNOME's idle clock confirms that input arrived, not where"
        rows.append(("mouse", True if ext else None, f"org.gnome.Mutter.RemoteDesktop: movement, clicks, scroll, drag; {read_back}"))
        if self.may_probe():
            rows.append(("mouse probe", *self._doctor_probe()))
        try:
            rows.append(("keyboard", True, f"org.gnome.Mutter.RemoteDesktop; layouts: {', '.join(self._layouts())}"))
        except BackendError as e:
            rows.append(("keyboard", None, f"shortcuts with letters are refused: {e}"))
        rows.append(("text input", True, "pasted through GNOME's own clipboard interface, the clipboard is restored"))
        rows.append(("cursor position", ext, "our GNOME extension" if ext else f"cannot be read: {EXTENSION_HINT}"))
        if ext:
            rows.append(("windows", True, "our GNOME extension: list, order, focus, close, move, resize"))
        elif self.active_is_known:
            rows.append(("windows", True, "the Window Calls extension; no window order and no pointer position"))
        else:
            wait = extension_dir().exists()
            rows.append(("windows", False, "GNOME tells other programs nothing about its windows. " + (
                f"Our extension is installed but not running: log out and in (or: gnome-extensions enable {UUID})" if wait else
                f"For a sure list, focus, close, move: {EXTENSION_HINT}")
                + ". Until then the list comes from AT-SPI and may lack windows, and with DESKTOP_DENY_APPS or "
                "DESKTOP_ALLOW_APPS pictures, clicks and keys are refused"))
        rows.append(self._doctor_atspi())
        rows.append(("human detector", True, "org.gnome.Mutter.IdleMonitor (mouse and keyboard)"))
        rows.append(self._doctor_launch())
        return rows
