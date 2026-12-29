"""The contract every platform backend implements.

Coordinates here are always REAL screen pixels in the virtual-desktop space (the same space
`monitors()[0]` describes). Scaling to screenshot pixels happens in the server, not here.

Key names are canonical (see keys.py): lowercase letters and digits as is (a letter never
implies shift), "Return", "Escape", "Tab", "BackSpace", "Delete", "space", "Up", "Down", "Left",
"Right", "Home", "End", "Prior" (PageUp), "Next" (PageDown), "Insert", "F1".."F24", punctuation as
X keysym names ("plus", "minus", "equal", "comma", "period", "slash", ... see keys.PUNCT_NAMES and
keys.PUNCT_CHAR for the character), modifiers "ctrl", "alt", "shift", "super". A combo is
"ctrl+shift+t"; a sequence is a list of combos. Backends map these names to their native codes and
MUST raise BackendError on an unknown name instead of silently skipping it.

Window dicts: {"id": str, "title": str, "app": str, "pid": int, "x": int, "y": int, "w": int,
"h": int, "active": bool, "hidden": bool, "desk": int}. "id" is the backend's own handle as text.

Accessibility items: {"path": str, "role": str, "name": str, "states": [str], "x": int, "y": int,
"w": int, "h": int, "value": str (optional), "ref": str (optional), "kind": str and
"label": str (optional)}. "kind": "editor" marks a rich editor whose role says nothing ("section"),
"label" is text found next to a field without a name; actions compare "role" and "name", never these. "path" is an opaque string
the same backend can resolve again; "ref" is a stable identity of the element (AT-SPI object path,
UIA RuntimeId...) that actions compare before acting, so a list that changed (a row deleted or
inserted) yields {"error": "stale"} instead of acting on a neighbour; roles use AT-SPI-like lowercase names where possible ("push button", "entry",
"link", "menu item", "check box", "radio button", "combo box", "list item", "page tab",
"text", "password text").
"""
from __future__ import annotations

import os
from abc import ABC, abstractmethod

from PIL import Image

from ..a11y import deny_item, deny_match, plain_name

UNKNOWN_RESULT_MSG = "result unknown: the press may have worked, check a screenshot"


class BackendError(RuntimeError):
    """A readable failure to report to the model (Russian or English text is fine)."""


# Password managers offer this clipboard type (value "secret") so that clipboard histories (Klipper)
# do not store the content. Its presence alone counts: such content is never read or restored.
SECRET_HINT = "x-kde-passwordManagerHint"
SECRET_CLEARED = "clipboard held a secret and was cleared"
SECRET_GONE = "clipboard held a secret and was not restored"


ANYWHERE = (-(1 << 20), -(1 << 20), 1 << 20, 1 << 20)  # on_screen(): the box of a window whose place is not known


class Backend(ABC):
    name: str = "base"
    doctor_covers_screenshot: bool = False
    """True when doctor() already reports a screenshot check: the server then skips its own
    screenshot probe in doctor() (which could otherwise trigger a slow or interactive capture)."""
    # doctor() already reports whether human-takeover detection works (server adds no row of its own).
    own_screen: bool = False  # DESKTOP_SCREEN: a screen of the agent's own, see bg_screen.py
    doctor_covers_takeover: bool = False
    # cursor() returns the real pointer position (False: last position we moved to, a guess).
    cursor_is_real: bool = True
    # windows() reliably marks the active window (False: "active" may be stale or unknown).
    active_is_known: bool = True
    # windows() lists every window (False: some may be missing, so the app rules refuse what they cannot judge).
    lists_all_windows: bool = True

    # ---- screen ----
    @abstractmethod
    def monitors(self) -> list[dict]:
        """[{"left","top","width","height"}, ...]; [0] is the whole virtual desktop, [1..] each monitor."""

    @abstractmethod
    def grab(self, left: int, top: int, width: int, height: int) -> Image.Image:
        """RGB screenshot of a rectangle (already clamped to the desktop by the caller)."""

    @abstractmethod
    def cursor(self) -> tuple[int, int]:
        ...

    # ---- input ----
    @abstractmethod
    def move(self, x: int, y: int) -> None:
        ...

    @abstractmethod
    def click(self, x: int, y: int, button: str = "left", clicks: int = 1, modifiers: list[str] | None = None) -> None:
        """button: left|right|middle. Modifiers must always be released, even on error."""

    @abstractmethod
    def button(self, button: str, down: bool) -> None:
        """Press or release a mouse button at the current position (for drag)."""

    @abstractmethod
    def scroll(self, x: int, y: int, direction: str, amount: int) -> None:
        """direction: up|down|left|right; amount in wheel notches."""

    @abstractmethod
    def keys(self, combos: list[str]) -> None:
        """Press each combo in order, e.g. ["ctrl+l"], ["Down", "Down", "Return"]."""

    def hold(self, combo: str, ms: int, wait) -> None:
        """Press one combo, call wait() (it takes about ms and may raise), release. The release always happens."""
        raise BackendError(f"{self.name}: holding a key is not supported")

    @abstractmethod
    def type_text(self, text: str) -> None:
        """Type arbitrary Unicode into the focused control. May use the clipboard; if so it must
        restore the previous clipboard content afterwards."""

    def paste_html(self, html: str, text: str, confirm=None) -> str:
        """Paste html into the focused control as ONE action, with `text` as its plain-text form;
        the previous clipboard comes back as after type_text. Refuses a terminal and an unknown
        active window. confirm() is called right before the paste key: if it raises, nothing is
        pasted. Returns a warning for the reply ("" if none)."""
        raise BackendError(f"{self.name}: pasting HTML is not supported, nothing was pasted")

    def clip_read(self) -> str | None:
        """The clipboard's text, None if it is empty. Raises for a secret (SECRET_HINT) and for other content."""
        raise BackendError(f"{self.name}: the clipboard tool is not supported")

    def clip_write(self, text: str) -> None:
        """Put text on the clipboard ("" clears it) and read it back; raises if it is not there."""
        raise BackendError(f"{self.name}: the clipboard tool is not supported")

    def is_terminal(self, window: dict) -> bool:
        """Whether this window belongs to a terminal emulator."""
        return False

    # ---- windows & apps ----
    @abstractmethod
    def windows(self) -> list[dict]:
        """Normal application windows only (no docks/desktop), front-to-back order not required."""

    def window_ids(self, active_only: bool = False) -> dict | None:
        """The cheap question asked around every action: {"active": id, "" if none or unknown; "ids":
        {id: title, None if it costs extra: see window_title}}. active_only=True: only the active window
        ("ids": None). None when this backend has no cheap answer. The default suits a cheap windows()."""
        if active_only:
            return None
        rows = self.windows()
        active = next((w["id"] for w in rows if w["active"]), "") if self.active_is_known else ""
        return {"active": active, "ids": {w["id"]: w["title"] for w in rows}} if rows else None

    def window_title(self, wid: str) -> str | None:
        """The title of one window from window_ids(); None if it is gone or not an application window."""
        return next((w["title"] for w in self.windows() if w["id"] == wid), None)

    def covering(self, window: dict) -> list[str] | None:
        """Titles of the windows that lie over any part of `window`; None when the window order is
        not known. Raises BackendError if the window is not on the screen at all (another desktop)."""
        return None

    def on_screen(self, rows: list[dict]) -> tuple[list[tuple[str, tuple[int, int, int, int]]], bool]:
        """For the app rules: ([(id, (x0, y0, x1, y1))] of those windows() rows that may be on the screen now,
        title bars included and shadows not, bottom to top; True). False instead of True: the order is not known.
        A window that may be visible is never left out; one whose place is not known gets the box ANYWHERE."""
        return [(w["id"], (w["x"], w["y"], w["x"] + w["w"], w["y"] + w["h"])) for w in rows if w["hidden"] is not True], False

    @abstractmethod
    def focus(self, window: dict) -> None:
        """Raise, un-minimize and focus."""

    def window_do(self, window: dict, action: str, box: tuple[int, int] | None = None) -> None:
        """Ask for close (softly: the app may ask about unsaved work, its process is never killed), minimize,
        maximize, restore (out of minimized if the window is, else out of maximized), move (box = x, y as in
        windows()) or resize (box = w, h). The caller looks whether it happened."""
        raise BackendError(f"{self.name}: window actions are not supported")

    def window_maximized(self, window: dict) -> bool | None:
        """None: not known on this system."""
        return None

    @abstractmethod
    def launch(self, app: str, accessibility: bool = True) -> str:
        """Start an app by name/id/command, or open a URL/file with the default handler.
        Never through a shell. accessibility=True: for Chromium/Electron apps add flags that
        expose web content to the accessibility API (e.g. --force-renderer-accessibility).
        Returns a short human-readable note of what was started."""

    # ---- accessibility (optional: raise BackendError("...not supported...") if missing) ----
    def a11y_tree(self, window: dict, query: str = "", role: str = "") -> dict:
        """{"window": title, "items": [item...], "total": int}. With query/role: matches ranked
        best-first (exact name, prefix, substring, value). Without: visible interactive items."""
        raise BackendError(f"{self.name}: accessibility tree is not supported")

    def a11y_act(self, window: dict, item: dict) -> dict:
        """Perform the element's default action. {"ok": True, "action": str} or {"ok": False, "x","y","w","h"}
        (fresh bounds for a mouse fallback) or {"error": "stale"|text}."""
        raise BackendError(f"{self.name}: accessibility tree is not supported")

    def a11y_set_text(self, window: dict, item: dict, text: str) -> dict:
        """Replace a field's text and read it back: {"ok", "value", "match"} or {"error": "stale"|"password"|text}.
        With "code": "unsupported" next to the error the element has no way to be written through the
        API and was not touched: the server may type into it (that needs a11y_field)."""
        raise BackendError(f"{self.name}: accessibility tree is not supported")

    def a11y_focus(self, window: dict, item: dict) -> dict:
        """Move keyboard focus to the element and confirm it: {"ok": True} only when the element
        reports itself focused afterwards; {"ok": False, "error": text} otherwise; {"error": "stale"}
        when the element is gone. Used before pressing Enter after a11y_set_text."""
        raise BackendError(f"{self.name}: focusing an element is not supported")

    def a11y_field(self, window: dict, item: dict | None = None) -> dict:
        """The editable field `item`, or without item the one that has keyboard focus, read whole
        (parts scrolled out of view included): {"role", "name", "path", "ref", "states",
        "value", "rows": [[cell text]], "secret": bool, "multiline": bool, "truncated": bool}, or {"error":
        "stale"|"no focused field"|text}. The value of a secret field is never returned."""
        raise BackendError(f"{self.name}: reading a field is not supported")

    def a11y_focused(self, window: dict, item: dict) -> dict:
        """a11y_field for one look at "states": a backend that can leaves the text out."""
        return self.a11y_field(window, item)

    # ---- optional: None or "unsupported" and the server does without ----
    def a11y_glance(self, window: dict) -> dict | None:
        """What the window shows, for report.py: {"items": [...], "focus": item or None}. None: not possible here."""
        return None

    def a11y_reveal(self, window: dict, query: str, role: str) -> dict:
        """Scroll the only matching element that is out of sight into view: {"found": n, "shown": bool}."""
        return {"found": 0, "shown": False}

    def a11y_choose(self, window: dict, item: dict, option: str) -> dict:
        """Choose an option of drop-down list `item` by its text: {"ok": True, "value"} or {"error", "code", "options"}."""
        return {"error": "choosing from a list is not supported here", "code": "unsupported", "options": []}

    # ---- DESKTOP_DENY_BUTTONS (deny_buttons.py); not used while the list is empty ----
    types_newlines: bool = True
    """type_text sends line breaks, tabs and maybe spaces as keys (False: it pastes the text whole,
    except the final Return in a terminal)."""

    def windows_at(self, x: int, y: int) -> list[dict]:
        """The window a click at (x, y) goes to; all that may get it when the order is not known;
        [] when there is none or it cannot be told."""
        here = [w for w in self.windows() if not w.get("hidden")
                and w["x"] <= x < w["x"] + w["w"] and w["y"] <= y < w["y"] + w["h"]]
        here.sort(key=lambda w: not w.get("active"))
        if len(here) > 1 and here[0].get("active") and self.covering(here[0]) == []:
            return here[:1]
        return here

    def deny_scan(self, window: dict, names, point: tuple[int, int] | None = None, hidden: bool = False) -> dict:
        """Read the window once for DESKTOP_DENY_BUTTONS: {"items": elements whose name a11y.deny_match
        accepts, with bounds; "focus": [{"role", "name", "path", "multiline"}] of what has the keyboard
        focus, [] = not known; "silent": the tree says nothing about `point`; "truncated": not all of the
        window was read}. hidden: elements scrolled out of view too, where the backend can."""
        match, found, cut = deny_match(names), {}, False
        for n in names:
            r = self.a11y_tree(window, max(plain_name(n).replace("*", " ").split(), key=len, default=""))
            cut = cut or r.get("total", 0) > len(r["items"])
            for i in r["items"]:
                if deny_item(i["role"], i["name"], match):
                    found[i["path"]] = i
        seen = self.a11y_tree(window)["items"]
        focus = [{"role": i["role"], "name": i["name"], "path": i["path"], "multiline": bool(i.get("multiline"))}
                 for i in seen if "focused" in i.get("states", [])]
        silent = point is not None and not any(
            i.get("w", 0) > 0 and i["x"] <= point[0] < i["x"] + i["w"] and i["y"] <= point[1] < i["y"] + i["h"] for i in seen)
        return {"items": list(found.values()), "focus": focus, "silent": silent, "truncated": cut}

    def a11y_text(self, window: dict, limit: int = 6000) -> str:
        """Visible text of the window in reading order, its first `limit` characters."""
        raise BackendError(f"{self.name}: accessibility tree is not supported")

    # ---- misc ----
    # Set by the server: paste_settle(cap_s) returns as soon as the screen reacted to a paste
    # (the target app has read the clipboard), or after cap_s. Backends that paste through the
    # clipboard call wait_after_paste() instead of a blind sleep before restoring the clipboard.
    paste_settle = None

    # Set by the server: raises when the human stopped the agent. Backends call it before each step of a
    # sequence that takes long (key combos, wheel notches, chunks of text).
    check_stop = staticmethod(lambda: None)

    # Set by the app rules: raises when the active window is closed to the agent. Backends call it between the
    # pieces of a long text, because a Tab or a popup may have moved the focus.
    check_target = staticmethod(lambda: None)

    probe_allowed = True  # the server: doctor must not move the pointer now, whatever the environment says

    def may_probe(self) -> bool:
        return self.probe_allowed and os.environ.get("DESKTOP_DOCTOR_PROBE") == "1"

    # Whether grabbing a frame is fast and silent. False (XDG portal, spectacle): the server does
    # not poll frames around actions; it waits a fixed time and says the change was not checked.
    cheap_frames = True

    def wait_after_paste(self, cap_s: float = 0.6) -> None:
        """Wait until the pasted text was consumed (early) or cap_s passed; then the clipboard
        may be restored. Falls back to a plain sleep when the server installed no hook."""
        import time
        hook = self.paste_settle
        if hook is None:
            time.sleep(cap_s)
            return
        try:
            hook(cap_s)
        except Exception:
            time.sleep(cap_s)

    clip_note = ""  # what the last paste did to the user's clipboard, when they should know

    def take_clip_note(self) -> str:
        """The note about the clipboard since the last call ("" if none), forgotten once taken."""
        note, self.clip_note = self.clip_note, ""
        return note

    def release_all(self) -> None:
        """Release every mouse button and modifier this backend may hold (called on shutdown,
        e.g. SIGTERM during a drag). Must never raise."""
        return None

    def idle_ms(self) -> int | None:
        """Milliseconds since the last input from ANY source (synthetic input counts too), or None."""
        return None

    def terminal_paste_combo(self) -> str | None:
        """Paste shortcut for the focused app if it is a terminal, else None (backend-specific)."""
        return None

    @abstractmethod
    def doctor(self) -> list[tuple[str, bool, str]]:
        """[(check name, ok, detail/how to fix)]."""


# ---- newline contract helpers (pure) ----
# The same on every backend: "\n" in type_text is Shift+Enter (a new line that does not submit in
# chats), "\t" is a Tab key press, "\r\n" and "\r" count as one "\n". Backends that paste into a
# terminal use terminal_line() instead, since a newline there runs the command.

def text_plan(text: str) -> list[tuple[str, str]]:
    """Text -> [("text", chunk) | ("newline", "") | ("tab", "")] in order, empty chunks dropped."""
    plan: list[tuple[str, str]] = []
    buf = ""
    for ch in text.replace("\r\n", "\n").replace("\r", "\n"):
        if ch in "\n\t":
            if buf:
                plan.append(("text", buf))
            buf = ""
            plan.append(("newline" if ch == "\n" else "tab", ""))
        else:
            buf += ch
    if buf:
        plan.append(("text", buf))
    return plan


def terminal_line(text: str) -> tuple[str, bool]:
    """Text for a terminal -> (text to paste, press Return after it). A pasted newline would run
    the line, so only one trailing "\\n" is allowed, and it becomes an explicit Return."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if "\n" not in text:
        return text, False
    if text.endswith("\n") and text.count("\n") == 1:
        return text[:-1], True
    raise BackendError("in a terminal a newline would run a command: send one line at a time and press Return with key")
