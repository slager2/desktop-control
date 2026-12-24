"""Canonical key names shared by all backends (see backends/base.py).

Contract:
- modifiers: "ctrl", "alt", "shift", "super";
- single ASCII letters are lowercase ("ctrl+L" -> "ctrl+l"), digits as is;
- punctuation uses X keysym names ("plus", "minus", "comma"...); PUNCT_CHAR maps a name back
  to its character for backends that type by character;
- named keys: "Return", "Escape", "Tab", "BackSpace", "Delete", "space", arrows, "Home", "End",
  "Prior", "Next", "Insert", "Menu", "Caps_Lock", "Print", "F1".."F24".
Anything else passes through; the backend must raise on names it cannot map.
"""
from __future__ import annotations

MODIFIERS = {"ctrl", "alt", "shift", "super"}
ALIASES = {
    "enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape", "del": "Delete",
    "delete": "Delete", "backspace": "BackSpace", "bksp": "BackSpace", "tab": "Tab", "space": "space",
    "spacebar": "space", "pgup": "Prior", "pageup": "Prior", "prior": "Prior", "pgdn": "Next",
    "pagedown": "Next", "next": "Next", "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "home": "Home", "end": "End", "ins": "Insert", "insert": "Insert", "menu": "Menu", "capslock": "Caps_Lock",
    "caps_lock": "Caps_Lock", "printscreen": "Print", "print": "Print",
    "control": "ctrl", "ctl": "ctrl", "ctrl": "ctrl", "alt": "alt", "option": "alt", "opt": "alt",
    "shift": "shift", "cmd": "super", "command": "super", "win": "super", "windows": "super",
    "meta": "super", "super": "super",
}
NAMED = {"Return", "Escape", "Tab", "BackSpace", "Delete", "space", "Up", "Down", "Left", "Right", "Home",
         "End", "Prior", "Next", "Insert", "Menu", "Caps_Lock", "Print"} | {f"F{i}" for i in range(1, 25)}

# X keysym name -> character. Keys of a combo are always these names, never the raw characters.
PUNCT_CHAR = {
    "plus": "+", "minus": "-", "equal": "=", "comma": ",", "period": ".", "slash": "/",
    "backslash": "\\", "semicolon": ";", "apostrophe": "'", "grave": "`", "bracketleft": "[",
    "bracketright": "]", "less": "<", "greater": ">", "question": "?", "exclam": "!", "at": "@",
    "numbersign": "#", "dollar": "$", "percent": "%", "asciicircum": "^", "ampersand": "&",
    "asterisk": "*", "parenleft": "(", "parenright": ")", "underscore": "_", "colon": ":",
    "quotedbl": '"', "bar": "|", "braceleft": "{", "braceright": "}", "asciitilde": "~",
}
PUNCT_NAMES = frozenset(PUNCT_CHAR)
CHAR_PUNCT = {c: n for n, c in PUNCT_CHAR.items()}


def canon_key(k: str) -> str:
    """One key name to its canonical form: 'enter' -> 'Return', 'L' -> 'l', '+' -> 'plus'."""
    if k in CHAR_PUNCT:
        return CHAR_PUNCT[k]
    low = k.lower()
    if low in ALIASES:
        return ALIASES[low]
    if low in PUNCT_NAMES:
        return low
    if k in NAMED:
        return k
    if low.startswith("f") and low[1:].isdigit() and 1 <= int(low[1:]) <= 24:
        return "F" + str(int(low[1:]))
    if len(k) == 1 and k.isascii() and k.isalpha():
        return low
    return k  # backend decides; it must raise on names it cannot map


def _split_combo(part: str) -> list[str]:
    """'ctrl+shift++' -> ['ctrl', 'shift', '+']: an empty part after a '+' is the plus key."""
    if part == "+":
        return ["+"]
    if part.endswith("++"):
        prefix = part[:-2]
        return (prefix.split("+") if prefix else []) + ["+"]
    keys = part.split("+")
    if len(keys) > 1 and keys[-1] == "":
        keys[-1] = "+"  # "ctrl+" also means ctrl+plus
    return keys


def parse(combo: str) -> list[str]:
    """'ctrl+shift+T  Down enter' -> ['ctrl+shift+t', 'Down', 'Return'].

    Whitespace separates combos, '+' joins keys of one combo. Single letters are lowercased:
    for an uppercase letter use type_text or "shift+l". Punctuation becomes X keysym names:
    'ctrl++' -> ['ctrl+plus'], 'ctrl+-' -> ['ctrl+minus'], '+' -> ['plus']."""
    out = []
    for part in combo.split():
        raw = _split_combo(part)
        if "" in raw:
            raise ValueError(f"в «{part}» пустая клавиша между «+»")
        keys = [canon_key(p) for p in raw]
        mods = [k for k in keys[:-1] if k not in MODIFIERS]
        if mods:
            raise ValueError(f"в «{part}» модификатор должен быть ctrl/alt/shift/super: {mods}")
        out.append("+".join(keys))
    return out


def split(combo: str) -> tuple[list[str], str]:
    """'ctrl+shift+t' -> (['ctrl', 'shift'], 't'). Takes a canonical combo from parse()."""
    keys = combo.split("+")
    return keys[:-1], keys[-1]
