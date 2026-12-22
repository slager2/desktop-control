"""Canonical key names shared by all backends (see backends/base.py)."""
from __future__ import annotations

MODIFIERS = {"ctrl", "alt", "shift", "super"}
ALIASES = {
    "enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape", "del": "Delete",
    "delete": "Delete", "backspace": "BackSpace", "bksp": "BackSpace", "tab": "Tab", "space": "space",
    "spacebar": "space", "pgup": "Prior", "pageup": "Prior", "prior": "Prior", "pgdn": "Next",
    "pagedown": "Next", "next": "Next", "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "home": "Home", "end": "End", "ins": "Insert", "insert": "Insert", "menu": "Menu", "capslock": "Caps_Lock",
    "printscreen": "Print", "print": "Print",
    "control": "ctrl", "ctl": "ctrl", "ctrl": "ctrl", "alt": "alt", "option": "alt", "opt": "alt",
    "shift": "shift", "cmd": "super", "command": "super", "win": "super", "windows": "super",
    "meta": "super", "super": "super",
}
NAMED = {"Return", "Escape", "Tab", "BackSpace", "Delete", "space", "Up", "Down", "Left", "Right", "Home",
         "End", "Prior", "Next", "Insert", "Menu", "Caps_Lock", "Print"} | {f"F{i}" for i in range(1, 25)}


def canon_key(k: str) -> str:
    low = k.lower()
    if low in ALIASES:
        return ALIASES[low]
    if k in NAMED:
        return k
    if low.startswith("f") and low[1:].isdigit() and 1 <= int(low[1:]) <= 24:
        return "F" + low[1:]
    if len(k) == 1:
        return k
    return k  # backend decides; it must raise on names it cannot map


def parse(combo: str) -> list[str]:
    """'ctrl+shift+T  Down enter' -> ['ctrl+shift+T', 'Down', 'Return']"""
    out = []
    for part in combo.split():
        keys = [canon_key(p) for p in part.split("+") if p]
        if not keys:
            continue
        mods = [k for k in keys[:-1] if k not in MODIFIERS]
        if mods:
            raise ValueError(f"в «{part}» модификатор должен быть ctrl/alt/shift/super: {mods}")
        out.append("+".join(keys))
    return out


def split(combo: str) -> tuple[list[str], str]:
    """'ctrl+shift+t' -> (['ctrl', 'shift'], 't')"""
    keys = combo.split("+")
    return keys[:-1], keys[-1]
