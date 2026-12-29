"""What an action did to a window, told in words instead of a picture (pure: no backend).

A glance is what a window shows right now: [{"r": stable id, "k": kind, "n": name, "v": value, "s": [states]}], in
reading order. Two glances give a line like: appeared: text "Saved"; changed: entry "Name" "" → "Anna"."""
from __future__ import annotations

from collections import Counter

MANY = 40  # more news than this is another page: it is described like a new window
SHOWN = 8  # entries of one sort in a reply
LISTED = 18  # entries of a window that is described whole
LONG = 90  # characters of one text
TAIL = 300  # ... of a terminal: its end
SHORT = {"push button": "button", "toggle button": "button", "page tab": "tab", "label": "text", "static": "text",
         "heading": "text", "paragraph": "text", "password text": "password field", "menu item": "menu item"}
PRESSED = {"push button", "toggle button", "link", "check box", "radio button", "combo box", "entry", "password text", "spin button"}


FIELDS = {"entry", "password text", "combo box", "editor", "spin button"}  # worth a word without a name


def cut(s: str, n: int = LONG) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[:n - 1] + "…"


def said(e: dict) -> str:
    kind = SHORT.get(e["k"], e["k"])
    out = kind + (f' "{cut(e["n"])}"' if e["n"] else "")
    if e["v"]:
        v = " ".join(e["v"].split())
        out += f' = "{cut(v) if e["k"] != "terminal" or len(v) <= TAIL else "…" + v[-TAIL:]}"'
    return out + (f' [{", ".join(e["s"])}]' if e["s"] else "") + (" (out of sight)" if e.get("h") else "")


def some(rows: list[str], n: int = SHOWN) -> str:
    rows = list(dict.fromkeys(rows))
    return ", ".join(rows[:n]) + (f" and {len(rows) - n} more" if len(rows) > n else "")


def middle(a: str, b: str) -> str:
    """How text a became b, without the parts that stayed."""
    if len(a) <= LONG and len(b) <= LONG and "\n" not in a + b:
        return f'"{a}" → "{b}"'
    i, most = 0, min(len(a), len(b))
    while i < most and a[i] == b[i]:
        i += 1
    j = 0
    while j < most - i and a[-1 - j] == b[-1 - j]:
        j += 1
    gone, new = a[i:len(a) - j].strip(), b[i:len(b) - j].strip()
    tail = new if len(new) <= 600 else "…" + new[-600:]  # the end is what a terminal has just printed
    return " and ".join([*([f'without "{cut(gone)}"'] if gone else []), *([f'now has "{tail}"'] if new else [])]) or "spaces only"


def key(e: dict) -> tuple:
    return e["k"], e["n"], e["v"], tuple(e["s"])


def distinct(rows: list[dict]) -> list[dict]:
    """Without texts that only repeat the name of something else (a heading and the text in it)."""
    names = {e["n"] for e in rows if e["k"] not in ("static", "label", "text")}
    return [e for e in rows if not (e["k"] in ("static", "label") and e["n"] in names)]


def describe(rows: list[dict]) -> str:
    """A window that the model has not seen: its texts first, then what can be pressed or filled."""
    rows = distinct([e for e in rows if not e.get("h") and (e["n"] or e["v"] or e["k"] in FIELDS)])
    act = [e for e in rows if e["k"] in PRESSED]
    rest = [e for e in rows if e["k"] not in PRESSED and (e["n"] or e["v"])]
    parts = [some([said(e) for e in rest], max(4, LISTED - len(act))) if rest else "", some([said(e) for e in act], LISTED) if act else ""]
    return "; ".join(p for p in parts if p)


def difference(a: list[dict], b: list[dict]) -> str:
    """What b shows and a did not, "" when nothing can be told. Scrolling alone is no news."""
    was, now = {e["r"]: e for e in a if e["r"]}, {e["r"]: e for e in b if e["r"]}
    changed = [(was[r], e) for r, e in now.items() if r in was and was[r]["k"] == e["k"] and key(was[r]) != key(e)]
    lost, new = [e for e in a if e["r"] not in now], [e for e in b if e["r"] not in was]
    same = Counter(map(key, lost)) & Counter(map(key, new))  # drawn anew, or moved in the tree

    def really(rows: list[dict]) -> list[dict]:
        left, out = Counter(same), []
        for e in rows:
            if left[key(e)] > 0:
                left[key(e)] -= 1
            elif e["n"] or e["v"]:
                out.append(e)
        return distinct(out)
    lost, new = really(lost), really(new)
    if len(new) + len(changed) > MANY:
        return f"much is new here: {describe(new or b)}"
    rows = []
    changed = [(x, y) for x, y in changed if y["n"] or y["v"] or x["v"] or y["k"] in FIELDS]
    for x, y in changed:
        what = f'{SHORT.get(y["k"], y["k"])}' + (f' "{cut(y["n"])}"' if y["n"] else "")
        if x["n"] != y["n"]:
            rows.append(f'{SHORT.get(y["k"], y["k"])} {middle(x["n"], y["n"])}')
        if x["v"] != y["v"]:
            rows.append(f'{what} {middle(x["v"], y["v"])}' + (" (out of sight)" if y.get("h") else ""))
        if x["s"] != y["s"]:
            on, off = [s for s in y["s"] if s not in x["s"]], [s for s in x["s"] if s not in y["s"]]
            rows.append(f'{what} ' + ", ".join([*(f"now {s}" for s in on), *(f"no longer {s}" for s in off)]))
    told = {n for x, y in changed for n in (y["n"], y["v"]) if n}
    new = [e for e in new if not (e["k"] in ("static", "label") and e["n"] in told)]  # the text inside a changed field
    return "; ".join(f"{word}: {text}" for word, text in (
        ("appeared", some([said(e) for e in new])), ("changed", some(rows)), ("gone", some([said(e) for e in lost], 4))) if text)
