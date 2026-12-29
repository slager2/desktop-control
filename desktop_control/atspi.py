# AT-SPI helper for desktop-control. Run with the system python (pyatspi):
#   python3 -I atspi.py tree  PID TITLE [QUERY [ROLE]]
#   python3 -I atspi.py text  PID TITLE [PATH]
#   python3 -I atspi.py act   PID TITLE PATH ROLE NAME [REF]
#   python3 -I atspi.py focus PID TITLE PATH ROLE NAME [REF]   (ok only when focus is confirmed)
#   python3 -I atspi.py field PID TITLE [PATH ROLE NAME [REF]]  (read a field whole; no item: the focused one)
#   python3 -I atspi.py set   PID TITLE PATH ROLE NAME [REF]   < {"text": "..."}
#   python3 -I atspi.py deny  PID TITLE  < {"names": [...], "points": [[x, y]...], "hidden": bool}  (see deny())
# "ref" (from tree items) is the element's D-Bus object path: a mismatch gives {"error": "stale"}.
# set reads its text ONLY from stdin JSON, so typed text never shows in `ps`; a TEXT in argv (the
# old form PATH ROLE NAME TEXT [REF]) is refused with an error, never used. Alternatively the whole
# request may come as stdin JSON {"path", "role", "name", "ref", "text"} with no item in argv.
# stdin is read only for set or when argv has no item.
# Env ATSPI_GEOM="x,y,w,h" (window geometry) breaks ties between windows of one process;
# ATSPI_CONTENT="x,y,w,h" is that geometry minus the CSD shadow (_GTK_FRAME_EXTENTS): the origin
# added to WINDOW_COORDS for toolkits whose desktop coordinates are wrong (GTK 4).
# ATSPI_APP_ID (the window's app id) finds the window when PID is 0, see _frame_by_app().
# Prints one JSON object on stdout.
#
#   python3 -I atspi.py serve      (long-lived worker, see serve())
# reads JSON lines {"id", "argv": [MODE, PID, TITLE, ...], "stdin": {...}, "env": {"ATSPI_GEOM": ...}}
# and writes one JSON line per request: what the one-shot mode prints for that argv/stdin/env, plus
# "id". stdout carries replies only; logs go to stderr. Window lookups are cached per (pid, title,
# geometry) and dropped on a "stale" reply, on any exception and when the cached frame went away.
import json
import os
import re
import sys
import time

import pyatspi

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # run as a script under -I
from a11y import deny_item, deny_match, matcher, sanitize  # noqa: E402

ROLES = {
    "push button", "toggle button", "check box", "radio button", "menu", "menu item",
    "check menu item", "radio menu item", "link", "entry", "password text", "combo box",
    "list item", "page tab", "spin button", "slider", "tree item", "table cell", "icon",
}
TEXT_ROLES = {"entry", "password text", "text"}
LIMIT = 80      # items sent back
BUDGET = 4000   # nodes visited; big web pages are slow over D-Bus
SEARCH_BUDGET = 20000  # a search must see the whole tree (Telegram Desktop has thousands of nodes)
TEXT_LIMIT = 6000      # characters read_text returns, unless the request says {"limit": n}
# Per-window context, set in handle(): GTK 4 hides nothing about hidden-text entries (see secret_role).
CTX = {"gtk4": False, "label_origin": False, "rel": False, "origin": (0, 0)}
# The ATSPI_* settings of the request being handled: os.environ in one-shot mode, the request's
# "env" in serve mode (never the worker's own environment).
REQ_ENV = {"env": os.environ}
# Env ATSPI_COORDS=window (read in handle): report WINDOW_COORDS as is (Wayland has no global coordinates); tree
# and act replies then carry "coords": "window".
# Words that mark a secret field (GTK 4 heuristic). Short ones only as whole words: "PIN" is not in
# "Spinning" or "Shipping". Plain "код" and "ключ" are left out on purpose: they would
# hit "почтовый код" and "ключевые слова". "Секретарь" is a job, not a secret.
SECRET = re.compile(r"password|passwd|парол|\bpin\b|\bпин(?:-?код\w*)?\b|passphrase|token|токен|secret(?!ar)|секрет(?!ар)|api[_ -]?key"
                    r"|\botp\b|\btotp\b|\b2fa\b|\bcvv\b|\bcvc\b|одноразов|код подтверждения"
                    r"|private key|(?:приватн|закрыт)\w* ключ|(?:seed|recovery|mnemonic)[ -]phrase|\bсид-?\s?фраз|мнемоническ\w* фраз"
                    r"|(?:sms|verification|security|backup|recovery) code|код\w* из (?:смс|sms)|\b(?:смс|sms)-?\s?код|резервн\w* код", re.IGNORECASE)
STATES = [
    ("focused", pyatspi.STATE_FOCUSED), ("checked", pyatspi.STATE_CHECKED),
    ("selected", pyatspi.STATE_SELECTED), ("expanded", pyatspi.STATE_EXPANDED),
    ("editable", pyatspi.STATE_EDITABLE),
]


def _env_rect(name):
    try:
        x, y, w, h = map(int, REQ_ENV["env"][name].split(","))
        return x, y, w, h
    except (KeyError, ValueError, AttributeError):
        return None


def _ext(node, coords):
    e = node.queryComponent().getExtents(coords)
    return e.x, e.y, e.width, e.height


def _window_relative(w):
    """GTK 4 gives DESKTOP_COORDS as (0,0,...): only WINDOW_COORDS are right. Detected by toolkit,
    or when a frame's desktop extents equal its window extents and are not where the window is (Firefox counts
    window extents from the title bar: maximized at the corner of the screen both are equal and right)."""
    if toolkit_is_gtk4(w):
        return True
    g = _env_rect("ATSPI_GEOM")
    try:
        d = _ext(w, pyatspi.DESKTOP_COORDS)
        # a zero-size frame (Qt) says nothing about its coordinate system: keep desktop coordinates
        return g is not None and (g[0], g[1]) not in ((0, 0), d[:2]) and d[2] > 0 and d[3] > 0 and d == _ext(w, pyatspi.WINDOW_COORDS)
    except Exception:
        return False


def _geom_score(w):
    g = _env_rect("ATSPI_GEOM")
    if g is None:
        return 0
    try:
        d = _ext(w, pyatspi.DESKTOP_COORDS)
        if d[2] > 0 and d == _ext(w, pyatspi.WINDOW_COORDS) and (g[0], g[1]) not in ((0, 0), d[:2]):  # window-relative: sizes
            c = _env_rect("ATSPI_CONTENT") or g
            return abs(d[2] - c[2]) + abs(d[3] - c[3])
        x, y, ww, hh = g
        return abs(d[0] - x) + abs(d[1] - y) + abs(d[2] - ww) + abs(d[3] - hh)
    except Exception:
        return 10**9


def _gtk4_child_origin_fix(node, x, y, w, h):
    """GTK 4 before 4.14.6 reports a button with its own size but at its (centered) label's origin: when the
    first child starts exactly there and is smaller both ways, move back by half the difference."""
    try:
        if node.childCount < 1:
            return x, y
        cx, cy, cw, ch = _ext(node.getChildAtIndex(0), pyatspi.WINDOW_COORDS)
    except Exception:
        return x, y
    if (cx, cy) == (x, y) and 0 < cw < w and 0 < ch < h:
        return x - (w - cw) // 2, y - (h - ch) // 2
    return x, y


def extents(node):
    """Element bounds in desktop pixels: DESKTOP_COORDS, or WINDOW_COORDS plus the content origin
    (X window minus the CSD shadow, from the backend) for window-relative toolkits (GTK 4)."""
    if CTX["rel"]:
        x, y, w, h = _ext(node, pyatspi.WINDOW_COORDS)
        if CTX["label_origin"]:
            x, y = _gtk4_child_origin_fix(node, x, y, w, h)
        ox, oy = CTX["origin"]
        return x + ox, y + oy, w, h
    return _ext(node, pyatspi.DESKTOP_COORDS)


class AmbiguousWindow(Exception):
    """Several AT-SPI windows fit a window whose pid is unknown."""


_GENERIC_APP_TOKENS = frozenset({
    "com", "org", "net", "io", "app", "dev", "me", "co", "de", "ru",
    "gnome", "kde", "system76", "freedesktop", "gtk", "qt", "mozilla", "google",
})


def _norm_app_parts(name):
    """Short names an app may go by, without case and separators. A reverse-DNS id gives its last part and the
    last parts together (org.telegram.desktop: "telegramdesktop"); a last part that any app may have (desktop,
    client) gives way to the one before it. Any other name ("cosmic-files", "draw.io") is only itself."""
    raw = (name or "").strip().casefold()
    parts = [re.sub(r"[-_\s]+", "", p) for p in raw.split(".")]
    if len(parts) < 3 or " " in raw:
        out = {"".join(parts)}
    else:
        out = {"".join(parts[i:]) for i in range(1, len(parts))}
        while parts and parts[-1] in ("desktop", "client", "app", "application", "browser", "main", "gui"):
            out.discard(parts.pop())
            out.update(parts[-1:])
    return out - _GENERIC_APP_TOKENS - {""}


def _app_match(app_id, name):
    """How well an AT-SPI app name fits a window's app id: 2 the same, 1 a short name of it, 0 another app."""
    a, b = (app_id or "").strip().casefold(), (name or "").strip().casefold()
    if a == b:
        return 2 if a else 0
    if all(s.count(".") > 1 and " " not in s for s in (a, b)):  # two whole ids: org.good.Files is not org.bad.Files
        return int(re.sub(r"[-_]+", "", a) == re.sub(r"[-_]+", "", b))
    return int(bool(_norm_app_parts(a) & _norm_app_parts(b)))


def _frame_by_app(app_id, title):
    """The window of an app known only by its id (COSMIC gives no pid). Another app's window must never stand in
    for it: only the exact title counts, only in an app whose name fits the id, and only when one window is left.
    None when there is none (also when the app itself goes by a name that has nothing in common with its id)."""
    found = {2: [], 1: []}
    full = False
    title = sanitize(title)  # the window list shows titles this way
    # ids of other windows with this title: a short name that fits one of them too tells nothing
    others = REQ_ENV["env"].get("ATSPI_NAMESAKES", "").split("\n")
    shared = False
    for app in pyatspi.Registry.getDesktop(0):
        try:
            rank = _app_match(app_id, app.name)
            full = full or rank == 2
            wins = list(app) if rank else []
            either = rank == 1 and any(_app_match(o, app.name) for o in others)
        except Exception:
            continue
        for w in wins:
            try:
                if w is not None and sanitize(w.name) == title:
                    found[rank].append(w)
                    shared = shared or either
            except Exception:
                pass
    hits = found[2 if full else 1]  # the app is there under its whole id: a namesake is another app
    if not title and not full:
        return None
    if len(hits) > 1 and full:
        fits = [w for w in hits if _geom_score(w) < 80]  # decorations differ a little between WM and toolkit
        hits = fits if len(fits) == 1 else hits
    if len(hits) > 1:
        raise AmbiguousWindow(f'ambiguous window "{sanitize(title, 80)}" in AT-SPI ({len(hits)} matches)')
    if hits and shared and not full:
        raise AmbiguousWindow(f'ambiguous window "{sanitize(title, 80)}" in AT-SPI (it may belong to another app)')
    return hits[0] if hits else None


def frame(pid, title):
    app_id = REQ_ENV["env"].get("ATSPI_APP_ID", "")
    if not pid and app_id:
        return _frame_by_app(app_id, title)
    mine, others = [], []
    for app in pyatspi.Registry.getDesktop(0):
        try:
            wins = [w for w in app if w is not None]
            (mine if app.get_process_id() == pid else others).extend(wins)
        except Exception:
            continue
    if REQ_ENV["env"].get("ATSPI_GEOM") and len(mine) > 1:
        best = min(mine, key=_geom_score)
        if _geom_score(best) < 80:  # frame decorations differ a little between WM and toolkit
            return best
    tests = [lambda w: w.name == title]
    if title:  # "" is a substring of every name: no fuzzy title match then
        tests.append(lambda w: bool(w.name) and (w.name in title or title in w.name))
    pools = [(mine, tests + [lambda w: w.getState().contains(pyatspi.STATE_ACTIVE), lambda w: True])]
    if title:  # Flatpak apps report a sandbox PID to the window manager, so title-only matches go last;
        # in a foreign process only the exact title counts (a partial one could be any app's window)
        pools.append((others, tests[:1]))
    for pool, pool_tests in pools:
        for test in pool_tests:
            for w in pool:
                try:
                    if test(w):
                        return w
                except Exception:
                    pass
    return None


def _toolkit(node):
    try:
        app = node.getApplication() if hasattr(node, "getApplication") else node.get_application()
        return (app.get_toolkit_name() or "").lower()
    except Exception:
        return ""


def toolkit_is_gtk4(w):
    """GTK 4 says toolkit "GTK" (GTK 3 says "gtk"); the version settles it when available."""
    try:
        app = w.getApplication() if hasattr(w, "getApplication") else w.get_application()
        name, ver = app.get_toolkit_name() or "", app.get_toolkit_version() or ""
    except Exception:
        return False
    return name.lower() == "gtk" and (ver.startswith("4.") or (name == "GTK" and not ver))


def _label_origin_bug(w):
    """True for GTK 4 before 4.14.6 (or of unknown version): see _gtk4_child_origin_fix."""
    try:
        app = w.getApplication() if hasattr(w, "getApplication") else w.get_application()
        ver = tuple(int(n) for n in re.findall(r"\d+", app.get_toolkit_version() or "")[:3])
    except Exception:
        return True
    return not ver or ver < (4, 14, 6)


def _single_line_field(role, st):
    return role in ("text", "entry") and st.contains(pyatspi.STATE_EDITABLE) and not st.contains(pyatspi.STATE_MULTI_LINE)


def _labels(node):
    """Texts that describe a field: name, description, labelled-by targets, nearest preceding label
    among its siblings (or its parent's siblings, for a field wrapped in its own box)."""
    out = [node.name or ""]
    try:
        out.append(node.description or "")
    except Exception:
        pass
    try:
        for rel in node.getRelationSet() or []:
            if rel.getRelationType() == pyatspi.RELATION_LABELLED_BY:
                out += [rel.getTarget(i).name or "" for i in range(rel.getNTargets())]
    except Exception:
        pass
    cur = node
    for _ in range(2):
        try:
            parent, idx = cur.parent, cur.getIndexInParent()
        except Exception:
            break
        if parent is None or idx is None or idx < 0:
            break
        for i in range(idx - 1, max(-1, idx - 8), -1):
            try:
                sib = parent.getChildAtIndex(i)
                if sib is not None and role_of(sib) == "label":
                    out.append(sib.name or "")
                    return out
            except Exception:
                continue
        cur = parent
    return out


def role_of(node) -> str:
    """The role name. at-spi2-core 2.60 renamed "push button" to "button": the tools keep the old name."""
    role = node.getRoleName()
    return "push button" if role == "button" else role


def secret_role(node, role, st):
    """The role to report. GTK 4 exposes a Gtk.Entry with hidden text as a plain "text", with no
    state, attribute or interface that differs, and gives its text to anyone: there a single-line
    field whose name/description/label/preceding label says password, PIN, token... counts as
    "password text" (refused everywhere). A heuristic: a secret field with an innocent label is
    still not flagged, but its text is never returned either (see walk/text)."""
    if CTX["gtk4"] and _single_line_field(role, st) and any(SECRET.search(t) for t in _labels(node) if t):
        return "password text"
    return role


def _hide_text(role, st):
    """GTK 4 single-line fields never return their text: a hidden one cannot be told apart."""
    return role == "password text" or (CTX["gtk4"] and _single_line_field(role, st))


# ---------------- editors without a role (contenteditable) ----------------

OBJ = "\ufffc"          # stands for a child element in the text of its parent
FIELD_ROLES = {"entry", "password text", "spin button", "combo box", "terminal"}
NO_LABEL = {"push button", "toggle button", "check box", "radio button", "menu", "menu bar", "menu item", "tool bar",
            "link", "image", "icon", "slider", "list box", "page tab", "page tab list", "status bar", "scroll bar",
            "check menu item", "radio menu item"}  # text of controls does not describe the field after them
TOP = {"frame", "window", "dialog", "application", "desktop frame"}
LABEL_NODES = 300       # nodes looked at for one label


def _takes_text(st):
    """Editable and focusable at once: a field. The cells and paragraphs inside a rich editor are
    editable too, but only the editor itself takes the focus."""
    return st.contains(pyatspi.STATE_EDITABLE) and st.contains(pyatspi.STATE_FOCUSABLE)


def _is_editor(role, st):
    return role not in ROLES and role not in ("text", "terminal") and _takes_text(st)


def _clean_label(s):
    s = " ".join(sanitize(s, 500).split()).strip(" :*")[:80]
    return s if re.search(r"\w", s) else ""


def _own_text(node):
    try:
        t = node.queryText()
        return t.getText(0, t.characterCount) or ""
    except Exception:
        return ""


def _last_text(node, left):
    """The last text inside node; "" when there is none, None when another field comes first."""
    left[0] -= 1
    if left[0] < 0:
        return None
    st, role = node.getState(), role_of(node)
    if not st.contains(pyatspi.STATE_SHOWING) or role in NO_LABEL:
        return ""
    if role in FIELD_ROLES or st.contains(pyatspi.STATE_EDITABLE):
        return None
    own, n = _own_text(node), node.childCount
    if own and OBJ not in own or not n:
        return _clean_label(own or (node.name or "" if role in ("label", "static", "heading") else ""))
    runs = own.split(OBJ) if own.count(OBJ) == n else [""] * (n + 1)
    for i in range(n, -1, -1):
        t = _clean_label(runs[i])
        if not t and i:
            child = node.getChildAtIndex(i - 1)
            t = _last_text(child, left) if child is not None else ""
        if t or t is None:
            return t
    return ""


def nearby_label(node):
    """The text right before a field on its page, "" when there is none or another field stands in
    between (then the text belongs to that one)."""
    left = [LABEL_NODES]
    try:
        cur = node
        for _ in range(20):
            parent, idx = cur.parent, cur.getIndexInParent()
            if parent is None or idx is None or idx < 0 or role_of(cur) in TOP:
                return ""
            if role_of(cur).startswith("document") and role_of(parent) != "internal frame":
                return ""  # above the page there is only the browser itself
            own, n = _own_text(parent), parent.childCount
            runs = own.split(OBJ) if own.count(OBJ) == n else [""] * (n + 1)
            for i in range(idx, -1, -1):
                t = _clean_label(runs[i])
                if not t and i:
                    sib = parent.getChildAtIndex(i - 1)
                    t = _last_text(sib, left) if sib is not None else ""
                if t is None:
                    return ""
                if t:
                    return t
            cur = parent
    except Exception:
        pass
    return ""


def _secret_editor(node, st, label):
    """A one-line editor described as a password, token...: like a single-line field."""
    return not st.contains(pyatspi.STATE_MULTI_LINE) and any(SECRET.search(t) for t in [*_labels(node), label] if t)


def walk(node, path, out, count, match=None, inside=False):
    """inside: within a rich editor, whose own cells and paragraphs are not fields."""
    if count[1] <= 0:
        return
    count[1] -= 1
    try:
        st = node.getState()
        role = role_of(node)
        if path and not st.contains(pyatspi.STATE_SHOWING):
            return
    except Exception:
        return
    editable = st.contains(pyatspi.STATE_EDITABLE)
    takes_text = _takes_text(st)
    editor = not inside and _is_editor(role, st)
    if editor or ((role in ROLES or (role == "text" and editable)) and not (inside and editable and not takes_text)):
        role = secret_role(node, role, st)
        item = {"path": ".".join(map(str, path)), "role": role, "name": sanitize(node.name, 80)}
        ref = ref_of(node)
        if ref:
            item["ref"] = ref
        item["states"] = [n for n, s in STATES if st.contains(s)]
        if not st.contains(pyatspi.STATE_SENSITIVE):
            item["states"].append("disabled")
        try:
            x, y, ww, hh = extents(node)
            item.update(x=x, y=y, w=ww, h=hh)
        except Exception:
            pass
        if role in TEXT_ROLES and not _hide_text(role, st):
            try:
                t = node.queryText()
                item["value"] = sanitize(t.getText(0, min(t.characterCount, 80)), 80)
            except Exception:
                pass
        if editor:  # role and name stay what they are: target() compares them
            item["kind"] = "editor"
            label = "" if item["name"] else nearby_label(node)
            if label:
                item["label"] = label
            if not _secret_editor(node, st, label):
                parts = []
                _field_text(node, parts, [200, 80])
                item["value"] = sanitize(" ".join(parts), 80)
        # Unnamed cells and icon buttons are noise the model cannot use.
        named = item["name"] or item.get("value") or role in TEXT_ROLES or editor
        if named and item.get("w", 1) > 0 and item.get("h", 1) > 0:
            count[0] += 1
            if match is not None:
                rank = match(item)
                if rank is not None:
                    out.append((rank, len(out), item))
            elif len(out) < LIMIT:
                out.append(item)
    try:
        n = node.childCount
    except Exception:
        return
    for i in range(min(n, 500)):
        try:
            child = node.getChildAtIndex(i)
        except Exception:
            continue
        if child is not None:
            walk(child, path + [i], out, count, match, inside or takes_text)


def text(node, out, seen, budget, limit=None):
    """Visible text of a subtree in reading order: names and Text contents.
    budget = [nodes left, characters collected so far] (a running total, not a re-sum per node)."""
    limit = limit or TEXT_LIMIT
    if budget[0] <= 0 or budget[1] >= limit:
        return
    budget[0] -= 1
    try:
        if not node.getState().contains(pyatspi.STATE_SHOWING):
            return
        parts = []
        st = node.getState()
        role = secret_role(node, role_of(node), st)
        if role != "password text":  # never read a password over D-Bus
            parts.append(node.name or "")
            if not _hide_text(role, st):
                try:
                    t = node.queryText()
                    parts.append(t.getText(0, min(t.characterCount, limit)))
                except Exception:
                    pass
        for p in parts:
            p = " ".join(sanitize(p, limit).split())
            if p and p not in seen:
                seen.add(p)
                out.append(p)
                budget[1] += len(p)
        n = node.childCount
    except Exception:
        return
    for i in range(min(n, 500)):
        try:
            child = node.getChildAtIndex(i)
        except Exception:
            continue
        if child is not None:
            text(child, out, seen, budget, limit)


def resolve(w, path):
    node = w
    for i in filter(None, path.split(".")):
        node = node.getChildAtIndex(int(i))
    return node


def _resolve_or_none(w, path):
    try:
        return resolve(w, path)
    except Exception:
        return None


def ref_of(node):
    """Stable identity of an element: its D-Bus object path (pyatspi on gi: Accessible.path).
    Unique within the application while the object lives; a deleted row's button never hands
    its path to the neighbour that slides into its index."""
    try:
        return str(getattr(node, "path", "") or "")
    except Exception:
        return ""


def target(w, req):
    """The element a request names, or None (stale): the index path must lead to an element with
    the same role and name, and, when the request carries a ref, the same object path."""
    node = _resolve_or_none(w, req.get("path", ""))
    try:
        if node is None or sanitize(node.name, 80) != req.get("name", ""):
            return None
        if secret_role(node, role_of(node), node.getState()) != req.get("role", ""):
            return None
    except Exception:
        return None
    ref = req.get("ref")
    if ref and ref_of(node) != ref:
        return None
    return node


def focus(node, wait=0.3):
    """grabFocus, then confirm STATE_FOCUSED (polled up to `wait` s): never report an unconfirmed focus."""
    try:
        node.queryComponent().grabFocus()
    except Exception as e:
        return {"ok": False, "error": f"the element cannot take focus through AT-SPI: {e}"}
    end = time.monotonic() + wait
    while True:
        try:
            if node.getState().contains(pyatspi.STATE_FOCUSED):
                return {"ok": True}
        except Exception:
            pass
        if time.monotonic() >= end:
            return {"ok": False, "error": "focus not confirmed: the element did not become focused"}
        time.sleep(0.03)


ARGV_TEXT = "text in argv rejected (visible in ps): pass it as JSON on stdin {\"text\": ...}"


def request(mode, a, stdin):
    """The element (and text) to act on.
    argv form:  PATH ROLE NAME [REF]; for set the text comes ONLY as stdin JSON {"text": ...}.
    stdin form (no item in argv): JSON {"path", "role", "name", "ref", "text"}.
    stdin is read only when needed (set, or no item in argv): a caller of act/focus with argv
    need not give one. Returns {"error": ...} for a set that carries its text in argv.
    a: argv after MODE PID TITLE; stdin: a dict, or a callable returning the raw stdin text."""
    req = {}
    if a:
        if mode == "set" and (len(a) > 4 or (len(a) == 4 and a[3] and not a[3].startswith("/"))):
            return {"error": ARGV_TEXT}  # old form PATH ROLE NAME TEXT [REF]: never use argv text
        a = a + ["", "", "", ""]
        req = {"path": a[0], "role": a[1], "name": a[2], "ref": a[3]}
    if mode == "set" or not a:
        if callable(stdin):
            try:
                got = json.loads(stdin() or "{}")
            except ValueError:
                got = {}
        else:
            got = stdin if stdin is not None else {}
        if isinstance(got, dict):
            req = {**got, **req} if req else got
    if mode == "set" and not isinstance(req.get("text"), str):
        return {"error": "no text: pass it as JSON on stdin {\"text\": ...}"}
    return req


def handle(argv, stdin, env, find=None):
    """One request: argv = MODE PID TITLE [...], stdin = dict or callable (raw text), env = the
    ATSPI_* settings. Returns the reply object. find(pid, title) -> (window, gtk4, rel) or None
    replaces the plain frame() lookup (the serve cache)."""
    REQ_ENV["env"] = env
    try:
        return _handle(argv, stdin, env, find or _lookup)
    finally:
        REQ_ENV["env"] = os.environ


def _lookup(pid, title):
    w = frame(pid, title)
    if w is None:
        return None
    window_only = REQ_ENV["env"].get("ATSPI_COORDS") == "window"
    return w, toolkit_is_gtk4(w), None if window_only else _window_relative(w)


def _handle(argv, stdin, env, find):
    mode, pid, title = argv[0], int(argv[1]), argv[2]
    try:
        found = find(pid, title)
    except AmbiguousWindow as e:
        return {"error": str(e)}
    if found is None:
        return {"error": "window not found in AT-SPI"}
    w, CTX["gtk4"], rel = found
    CTX["label_origin"] = CTX["gtk4"] and _label_origin_bug(w)
    window_only = env.get("ATSPI_COORDS") == "window"
    if window_only:  # Wayland: no global coordinates; the caller maps window coordinates itself
        CTX["rel"], CTX["origin"] = True, (0, 0)
    else:
        CTX["rel"] = _window_relative(w) if rel is None else rel
        c = _env_rect("ATSPI_CONTENT") or _env_rect("ATSPI_GEOM") or (0, 0, 0, 0)
        CTX["origin"] = (c[0], c[1])
    tag = {"coords": "window"} if window_only else {}
    if mode == "tree":
        query, role = (list(argv[3:]) + ["", ""])[:2]
        out, count = [], [0, BUDGET]
        if query or role:
            count[1] = SEARCH_BUDGET
            walk(w, [], out, count, matcher(query, role))
            out.sort(key=lambda x: x[:2])
            count[0] = len(out)  # total = matches, not all elements
            out = [x[2] for x in out[:LIMIT]]
        else:
            walk(w, [], out, count)
        return {"window": sanitize(w.name), "items": out, "total": count[0], **tag}
    if mode == "field":
        return field(w, list(argv[3:]))
    if mode == "glance":
        return glance(w)
    if mode == "reveal":
        return reveal(w, *(list(argv[3:]) + ["", ""])[:2])
    if mode == "deny":
        return {**deny(w, stdin() if callable(stdin) else stdin or {}), **tag}
    a = list(argv[3:])
    req = request(mode, a, stdin) if mode != "text" else ({"path": a[0]} if a else request(mode, a, stdin))
    if req.get("error"):
        return {"error": req["error"]}
    if mode == "text":
        out = []
        node = target(w, req) if req.get("role") else _resolve_or_none(w, req.get("path", ""))
        if node is None:
            return {"error": "stale"}
        if req.get("role") == "password text":
            return {"error": "password"}
        limit = int(req.get("limit") or TEXT_LIMIT)
        text(node, out, set(), [SEARCH_BUDGET, 0], limit)
        return {"window": sanitize(w.name), "text": "\n".join(out)[:limit]}
    role = req.get("role", "")
    node = target(w, req)
    if node is None:
        return {"error": "stale"}
    if role == "password text":  # the server refuses too; never touch a password field from here
        return {"error": "password"}
    if mode == "focus":
        return focus(node)
    if mode == "choose":
        return choose(node, str(req.get("option", "")))
    if mode == "set":
        want = req["text"]
        try:
            writer = node.queryEditableText()
        except NotImplementedError:  # Chromium: nothing was touched, the caller may type instead
            return {"error": "the field does not accept input through AT-SPI", "code": "unsupported"}
        except Exception as e:
            return {"error": f"the field does not accept input through AT-SPI: {e}"}
        try:
            was = None
            if _toolkit(node) == "gecko":
                t = node.queryText()
                was = t.getText(0, t.characterCount)
            ok = writer.setTextContents(want)
            t = node.queryText()
            got = t.getText(0, t.characterCount)
            if was is not None and got == was != want:  # Firefox says yes and writes nothing
                return {"error": "the field did not take the text through AT-SPI", "code": "unsupported"}
            return {"ok": bool(ok), "value": got, "match": got == want}
        except Exception as e:
            return {"error": f"the field does not accept input through AT-SPI: {e}"}
    out = {"ok": False, **tag}
    if role not in TEXT_ROLES and not _takes_text(node.getState()):  # "activate" on an entry would submit it; a mouse click just focuses
        try:
            a = node.queryAction()
            names = [a.getName(i).lower() for i in range(a.nActions)]
            for want in ("click", "press", "activate", "jump", "toggle", "open"):
                if want in names:
                    out["action"] = want
                    if a.doAction(names.index(want)):
                        out["ok"] = True
                        return out
                    break  # refused: fall back to the mouse with fresh extents
        except Exception:
            pass
    try:  # fresh position for the mouse fallback, the cached one may be stale
        x, y, ww, hh = extents(node)
        out.update(x=x, y=y, w=ww, h=hh)
    except Exception:
        pass
    return out


# ---------------- field: one editable element read whole ----------------

FIELD_NODES = 30000    # nodes read below one field (a 200-row table has ~1500)
FIELD_CHARS = 400000


def _field_text(node, out, left):
    """Text of a field in reading order, parts scrolled out of view too (they lack STATE_SHOWING).
    left = [nodes, characters] still allowed; negative = truncated."""
    left[0] -= 1
    if left[0] < 0 or left[1] < 0:
        return
    try:
        t = node.queryText()
        own = t.getText(0, t.characterCount)
    except Exception:
        own = None
    try:
        n = node.childCount
    except Exception:
        n = 0
    if own and OBJ not in own or not n:
        s = own if own is not None else (node.name or "")
        s = s.replace(OBJ, "")
        if s:
            out.append(s)
            left[1] -= len(s)
        return
    # Firefox: text with one mark per child. Chromium: the text runs are children themselves.
    own = own or ""
    runs = own.split(OBJ) if own.count(OBJ) == n else [""] * (n + 1)
    for i in range(n):
        if runs[i].strip():
            out.append(runs[i])
        try:
            child = node.getChildAtIndex(i)
        except Exception:
            child = None
        if child is None:
            left[1] = -1  # changed while being read: not the whole text
        else:
            _field_text(child, out, left)
    if runs[n].strip():
        out.append(runs[n])


def _field_rows(node, rows, left):
    """[[cell text]] of every table row below node."""
    left[0] -= 1
    if left[0] < 0:
        return
    for i in range(node.childCount):
        child = node.getChildAtIndex(i)
        if child is None:
            continue
        if role_of(child) != "table row":
            _field_rows(child, rows, left)
            continue
        cells = []
        for j in range(child.childCount):
            cell = child.getChildAtIndex(j)
            if cell is not None and ("cell" in role_of(cell) or "header" in role_of(cell)):
                out = []
                _field_text(cell, out, left)
                cells.append(" ".join(out))
        rows.append(cells)


def _focused(node, path, left):
    """(node, path) of the element with keyboard focus that takes text (or is a terminal)."""
    left[0] -= 1
    if left[0] < 0:
        return None
    try:
        st, role = node.getState(), role_of(node)
        if path and not st.contains(pyatspi.STATE_SHOWING):
            return None
        if st.contains(pyatspi.STATE_FOCUSED) and (
                st.contains(pyatspi.STATE_EDITABLE) or role in ("password text", "terminal")):
            return node, path
        n = min(node.childCount, 500)
    except Exception:
        return None
    for i in range(n):
        try:
            child = node.getChildAtIndex(i)
        except Exception:
            continue
        hit = _focused(child, path + [i], left) if child is not None else None
        if hit:
            return hit
    return None


def field(w, a):
    if a:
        a = a + ["", "", "", ""]
        node, path = target(w, {"path": a[0], "role": a[1], "name": a[2], "ref": a[3]}), a[0]
        if node is None:
            return {"error": "stale"}
    else:
        hit = _focused(w, [], [SEARCH_BUDGET])
        if hit is None:
            return {"error": "no focused field"}
        node, path = hit[0], ".".join(map(str, hit[1]))
    st = node.getState()
    role = secret_role(node, role_of(node), st)
    # wider than secret_role: on every toolkit a single-line field labelled "token", "PIN"... counts
    secret = role == "password text" or (
        _single_line_field(role, st) and any(SECRET.search(t) for t in _labels(node) if t)) or (
        _is_editor(role, st) and _secret_editor(node, st, nearby_label(node)))
    states = [n for n, s in STATES if st.contains(s)]
    if not st.contains(pyatspi.STATE_SENSITIVE):
        states.append("disabled")
    out = {"role": role, "name": sanitize(node.name, 80), "path": path, "ref": ref_of(node), "states": states,
           "secret": secret, "multiline": st.contains(pyatspi.STATE_MULTI_LINE), "value": "", "rows": [], "truncated": False}
    if secret or role == "terminal" or a[4:5] == ["brief"]:
        return out
    if _hide_text(role, st):
        return {**out, "truncated": True}  # GTK 4: cannot be told from a password, never read
    parts, left = [], [FIELD_NODES, FIELD_CHARS]
    _field_text(node, parts, left)
    if node.childCount:
        try:
            _field_rows(node, out["rows"], left)
        except Exception:
            out["rows"] = []  # changed while being read: the structure counts as not verified
    out["value"] = "\n".join(parts)
    out["truncated"] = min(left) < 0
    return out


# ---------------- glance: what a window shows, for a comparison before and after an action ----------------

GLANCE_NODES, GLANCE_TIME = 3000, 0.35  # a bigger window is not compared: the reply is a picture then
GLANCE_TEXT = 4000  # characters of one text
SAYS = {"label", "static", "heading", "paragraph", "text", "status bar", "alert", "notification", "info bar", "dialog",
        "tool tip", "terminal", "document text", "list item", "progress bar"}
GLANCE_STATES = [s for s in STATES if s[0] in ("checked", "selected", "expanded")]


def glance(w):
    """{"items": [{"r", "k", "n", "v", "s"}], "focus": the entry with the focus or None, "whole"}, or {"error"} when the window
    is too big. whole: what a web page has out of sight is there too, marked "h"."""
    return _glance(w, True) or _glance(w, False) or {"error": "too much in this window"}


def _glance(w, whole):
    out, end, stack, left = [], time.monotonic() + GLANCE_TIME, [(w, False)], GLANCE_NODES
    focused = None
    while stack:
        node, page = stack.pop()
        left -= 1
        if left < 0 or time.monotonic() > end:
            return None
        try:
            st = node.getState()
            hidden = node is not w and not st.contains(pyatspi.STATE_SHOWING)
            if hidden and not (page and whole and st.contains(pyatspi.STATE_VISIBLE)):
                continue
            role = role_of(node)
            page = page or role == "document web"
            if role in ROLES or role in SAYS or _takes_text(st):
                shown = secret_role(node, role, st)
                e = {"r": ref_of(node), "k": "editor" if _is_editor(role, st) else shown, "n": sanitize(node.name, 300), "v": "",
                     "s": [n for n, s in GLANCE_STATES if st.contains(s)]}
                if role in ROLES and not st.contains(pyatspi.STATE_SENSITIVE):
                    e["s"].append("disabled")
                if shown != "password text" and not _hide_text(role, st) and (role in SAYS or _takes_text(st)):
                    try:
                        t = node.queryText()
                        n = t.characterCount
                        if role == "terminal":
                            v = t.getText(max(0, n - GLANCE_TEXT), n).rstrip()
                        else:
                            v = t.getText(0, min(n, GLANCE_TEXT))
                        v = "\n".join(sanitize(x, GLANCE_TEXT).rstrip() for x in v.split("\n"))
                        if OBJ not in v and v.strip() != e["n"].strip():
                            e["v"] = v
                    except Exception:
                        pass
                if e["v"] and _takes_text(st) and (any(SECRET.search(t) for t in _labels(node) if t) or (
                        e["k"] == "editor" and _secret_editor(node, st, nearby_label(node)))):
                    e["v"] = ""  # as in field(): never read back
                if hidden:
                    e["h"] = 1
                if st.contains(pyatspi.STATE_FOCUSED) and node is not w:
                    focused = e
                out.append(e)
            for i in range(min(node.childCount, 500) - 1, -1, -1):
                child = node.getChildAtIndex(i)
                if child is not None:
                    stack.append((child, page))
        except Exception:
            continue  # it went away meanwhile
    return {"items": out, "focus": focused, "whole": whole}


def reveal(w, query, role):
    """Scroll the only element that fits query and role, and is there but out of sight, into view.
    {"found": how many there are, "shown": whether it is on the screen now}."""
    match, found, stack, left = matcher(query, role), [], [w], SEARCH_BUDGET
    while stack and left > 0:
        node = stack.pop()
        left -= 1
        try:
            st = node.getState()
            if node is not w and not st.contains(pyatspi.STATE_VISIBLE):
                continue  # an item of a closed list, a hidden panel
            r = role_of(node)
            hidden = not st.contains(pyatspi.STATE_SHOWING)
            if hidden and (r in ROLES or r == "text" or _takes_text(st)):
                item = {"name": sanitize(node.name, 80), "role": secret_role(node, r, st), "states": []}
                if _is_editor(r, st):
                    item.update(kind="editor", label="" if item["name"] else nearby_label(node))
                if match(item) is not None:
                    found.append((node, item["name"] or item.get("label", "")))
            for i in range(min(node.childCount, 500)):
                child = node.getChildAtIndex(i)
                if child is not None:
                    stack.append(child)
        except Exception:
            continue
    exact = [f for f in found if f[1].casefold() == query.casefold()]
    found = exact or found
    if len(found) != 1 or left <= 0:
        return {"found": len(found), "shown": False}
    node = found[0][0]
    try:
        node.queryComponent().scrollTo(getattr(pyatspi, "SCROLL_ANYWHERE", 6))
    except Exception:
        return {"found": 1, "shown": False}
    for _ in range(20):
        if node.getState().contains(pyatspi.STATE_SHOWING):
            time.sleep(0.05)  # a page that scrolls smoothly
            return {"found": 1, "shown": True}
        time.sleep(0.05)
    return {"found": 1, "shown": False}


OPTION_ROLES = {"menu item", "check menu item", "radio menu item", "list item", "table cell"}


def choose(box, want):
    """Choose an option of a drop-down list by its text, without opening it. {"ok", "value"}, or {"error"}; code
    "unsupported": nothing was touched, "options" says what there is to choose from."""
    options, stack = [], [(box, 0)]
    while stack and len(options) < 2000:
        node, depth = stack.pop()
        try:
            if depth and role_of(node) in OPTION_ROLES:
                options.append((node, " ".join((node.name or _own_text(node)).split())))
                continue
            if depth < 4:
                stack += [(c, depth + 1) for c in (node.getChildAtIndex(i) for i in range(min(node.childCount, 2000) - 1, -1, -1)) if c is not None]
        except Exception:
            continue
    names = [sanitize(n, 80) for _, n in options]
    fold = " ".join(want.split()).casefold()
    hits = [o for o in options if o[1].casefold() == fold] or [o for o in options if fold and fold in o[1].casefold()]
    if not options:
        return {"error": "the list does not tell its options while it is closed", "code": "unsupported", "options": []}
    if len(hits) != 1:
        return {"error": f"{len(hits) or 'no'} options fit", "code": "option", "options": names[:40], "total": len(names)}
    node, name = hits[0]

    def taken():
        try:
            if node.getState().contains(pyatspi.STATE_SELECTED) or " ".join((box.name or "").split()) == name:
                return True
            if " ".join(_own_text(box).split()) == name:
                return True
        except Exception:
            pass
        try:  # GTK says it only here
            sel = box.querySelection()
            return sel.nSelectedChildren == 1 and " ".join((sel.getSelectedChild(0).name or "").split()) == name
        except Exception:
            return False
    if taken():
        return {"ok": True, "value": sanitize(name, 80)}
    try:
        a = node.queryAction()
        acts = [a.getName(i).lower() for i in range(a.nActions)]
        act = next(i for want_ in ("select", "click", "press", "activate") for i, n in enumerate(acts) if n == want_)
    except Exception:
        return {"error": "its options cannot be chosen directly", "code": "unsupported", "options": names[:40]}
    def pick(looks):
        try:
            a.doAction(act)
        except Exception:
            pass  # what counts is read below
        for _ in range(looks):
            if taken():
                return True
            time.sleep(0.05)
        return False
    if pick(8):
        return {"ok": True, "value": sanitize(name, 80)}
    try:  # GTK: an item can be pressed only while the list is open
        opener = box.queryAction()
        opener.doAction(0)
        for _ in range(20):
            if node.getState().contains(pyatspi.STATE_SHOWING):
                break
            time.sleep(0.05)
    except Exception:
        pass
    if pick(20):
        return {"ok": True, "value": sanitize(name, 80)}
    return {"error": "the choice is NOT confirmed, and the list may be open: look"}


# ---------------- deny: what DESKTOP_DENY_BUTTONS asks about a window ----------------

# Nothing can be said about a point where the deepest element is one of these: the app draws there itself.
SILENT = {"canvas", "drawing area", "unknown", "application"} | TOP
HOLDERS = {"panel", "filler", "layered pane", "scroll pane", "viewport", "root pane"}
HIT_NODES = 3000


def _hit_role(w, x, y):
    """(role, number of children) of the deepest showing element at the point."""
    best, stack, left = (-1, "", 0), [(w, 0)], HIT_NODES
    while stack and left > 0:
        node, depth = stack.pop()
        left -= 1
        try:
            role, n = role_of(node), node.childCount
            if depth > best[0]:
                best = (depth, role, n)
            for i in range(min(n, 500)):
                child = node.getChildAtIndex(i)
                if child is None or not child.getState().contains(pyatspi.STATE_SHOWING):
                    continue
                cx, cy, cw, ch = extents(child)
                if cw <= 0 or ch <= 0 or (cx <= x < cx + cw and cy <= y < cy + ch):
                    if cw > 0 and ch > 0:
                        stack.append((child, depth + 1))
                    elif child.childCount:  # a wrapper without a size of its own
                        stack.append((child, depth))
        except Exception:
            continue
    return best[1], best[2]


def _silent(w, x, y):
    role, children = _hit_role(w, x, y)
    return role in SILENT or (not children and (role in HOLDERS or role.startswith("document")))


def deny(w, req):
    """One walk over the window and the menus of its app: elements whose name is on the list, what has
    the focus, and whether the tree says anything about any of the points."""
    if isinstance(req, str):
        req = json.loads(req or "{}")
    match, hidden = deny_match(req.get("names", [])), bool(req.get("hidden"))
    out = {"items": [], "focus": [], "silent": False, "truncated": False}
    stack = [(w, "")]
    try:  # open menus are windows of their own
        app = w.getApplication() if hasattr(w, "getApplication") else w.get_application()
        stack += [(t, f"@{i}") for i, t in enumerate(app) if t is not None and role_of(t) not in ("frame", "dialog") and t != w
                  and t.getState().contains(pyatspi.STATE_SHOWING)]
    except Exception:
        pass
    left = SEARCH_BUDGET
    while stack:
        node, path = stack.pop()
        left -= 1
        if left < 0:
            out["truncated"] = True
            break
        try:
            st, role, name = node.getState(), role_of(node), node.name or ""
            if path and not st.contains(pyatspi.STATE_SHOWING) and (not hidden or role.startswith("document")):
                continue
            if deny_item(role, name, match):
                item = {"path": path, "role": role, "name": sanitize(name, 80), "ref": ref_of(node)}
                try:
                    x, y, ww, hh = extents(node)
                    item.update(x=x, y=y, w=ww, h=hh)
                except Exception:
                    pass
                out["items"].append(item)
            if st.contains(pyatspi.STATE_FOCUSED):
                out["focus"].append({"path": path, "role": role, "name": sanitize(name, 80),
                                     "multiline": st.contains(pyatspi.STATE_MULTI_LINE)})
            for i in range(node.childCount - 1, -1, -1):
                child = node.getChildAtIndex(i)
                if child is not None:
                    stack.append((child, f"{path}.{i}" if path else str(i)))
        except Exception:
            continue
    points = req.get("points") or []
    try:
        out["box"] = extents(w)
    except Exception:
        pass
    out["silent"] = any(_silent(w, x, y) for x, y in points)
    return out


def main():
    out = handle(sys.argv[1:], sys.stdin.read, os.environ)  # stdin is read only when the mode needs it
    print(json.dumps(out, ensure_ascii=False))


# ---------------- serve: one long-lived worker ----------------

ENV_KEYS = ("ATSPI_GEOM", "ATSPI_CONTENT", "ATSPI_COORDS", "ATSPI_APP_ID", "ATSPI_NAMESAKES")


class FrameCache:
    """Window lookups of the worker, per (pid, title, geometry). An entry is reused only while its
    frame still answers with the name it had (a closed window raises or is renamed); a failed
    resolve is never stored."""

    def __init__(self):
        self.entries = {}

    @staticmethod
    def key(pid, title, env):
        return (pid, title) + tuple(env.get(k) or "" for k in ENV_KEYS)

    def find(self, env):
        def find(pid, title):
            if not pid and env.get("ATSPI_APP_ID"):  # known by its title only: a second such window must be noticed
                return _lookup(pid, title)
            k = self.key(pid, title, env)
            hit = self.entries.get(k)
            if hit is not None:
                found, name = hit
                try:
                    if found[0].name == name and not found[0].getState().contains(pyatspi.STATE_DEFUNCT):
                        return found
                except Exception:
                    pass
                del self.entries[k]
            found = _lookup(pid, title)
            if found is not None:
                self.entries[k] = (found, found[0].name)
            return found
        return find

    def clear(self):
        self.entries.clear()


CACHE = FrameCache()  # one per worker process


def _drain_events():
    """Let pending D-Bus signals update libatspi's property cache (no main loop runs here)."""
    try:
        from gi.repository import GLib
        ctx = GLib.MainContext.default()
        for _ in range(10000):
            if not ctx.pending():
                break
            ctx.iteration(False)
    except Exception:
        pass


def _serve_one(line, cache):
    try:
        msg = json.loads(line)
        if not isinstance(msg, dict):
            raise ValueError
    except ValueError:
        return {"id": None, "error": "bad request"}
    rid = msg.get("id")
    argv, stdin, env = msg.get("argv"), msg.get("stdin") or {}, msg.get("env") or {}
    if not (isinstance(argv, list) and len(argv) >= 3 and all(isinstance(x, str) for x in argv)) \
            or not isinstance(stdin, dict) or not isinstance(env, dict):
        return {"id": rid, "error": "bad request: argv MODE PID TITLE ..., stdin and env objects"}
    env = {k: str(v) for k, v in env.items() if k in ENV_KEYS and v is not None}
    try:
        out = handle(argv, stdin, env, cache.find(env))
    except Exception as e:
        cache.clear()
        import traceback
        traceback.print_exc(file=sys.stderr)
        return {"error": f"AT-SPI: {type(e).__name__}: {e}"[:500], "id": rid}
    if out.get("error"):  # stale, window not found...: resolve afresh next time
        cache.clear()
    return {**out, "id": rid}


def serve(inp=None, out=None):
    """JSON-lines loop: one request per line on inp, one reply line per request on out."""
    inp = inp or sys.stdin.buffer
    out = out or sys.stdout.buffer
    real_stdout, sys.stdout = sys.stdout, sys.stderr  # a stray print must never corrupt the stream
    cache = CACHE
    try:
        for raw in iter(inp.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            _drain_events()
            reply = _serve_one(line, cache)
            out.write((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
            out.flush()
    finally:
        sys.stdout = real_stdout


if __name__ == "__main__":
    if sys.argv[1:2] == ["serve"]:
        serve()
    else:
        main()
