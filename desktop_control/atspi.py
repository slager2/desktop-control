# AT-SPI helper for desktop-control. Run with the system python (pyatspi):
#   python3 -I atspi.py tree PID TITLE [QUERY [ROLE]]
#   python3 -I atspi.py text PID TITLE [PATH]
#   python3 -I atspi.py act  PID TITLE   < {"path", "role", "name"}
#   python3 -I atspi.py set  PID TITLE   < {"path", "role", "name", "text"}
# act/set take the element (and the text) as JSON on stdin, so typed text never shows in `ps`;
# the old argv form (act PID TITLE PATH ROLE NAME) still works for manual runs.
# Env ATSPI_GEOM="x,y,w,h" (window geometry) breaks ties between windows of one process.
# Prints one JSON object on stdout.
import json
import os
import sys

import pyatspi

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # run as a script under -I
from a11y import matcher, sanitize  # noqa: E402

ROLES = {
    "push button", "toggle button", "check box", "radio button", "menu", "menu item",
    "check menu item", "radio menu item", "link", "entry", "password text", "combo box",
    "list item", "page tab", "spin button", "slider", "tree item", "table cell", "icon",
}
TEXT_ROLES = {"entry", "password text", "text"}
LIMIT = 80      # items sent back
BUDGET = 4000   # nodes visited; big web pages are slow over D-Bus
SEARCH_BUDGET = 20000  # a search must see the whole tree (Telegram Desktop has thousands of nodes)
TEXT_LIMIT = 6000      # characters read_text returns
STATES = [
    ("focused", pyatspi.STATE_FOCUSED), ("checked", pyatspi.STATE_CHECKED),
    ("selected", pyatspi.STATE_SELECTED), ("expanded", pyatspi.STATE_EXPANDED),
    ("editable", pyatspi.STATE_EDITABLE),
]


def _geom_score(w):
    g = os.environ.get("ATSPI_GEOM")
    if not g:
        return 0
    try:
        x, y, ww, hh = map(int, g.split(","))
        e = w.queryComponent().getExtents(pyatspi.DESKTOP_COORDS)
        return abs(e.x - x) + abs(e.y - y) + abs(e.width - ww) + abs(e.height - hh)
    except Exception:
        return 10**9


def frame(pid, title):
    mine, others = [], []
    for app in pyatspi.Registry.getDesktop(0):
        try:
            wins = [w for w in app if w is not None]
            (mine if app.get_process_id() == pid else others).extend(wins)
        except Exception:
            continue
    if os.environ.get("ATSPI_GEOM") and len(mine) > 1:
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


def walk(node, path, out, count, match=None):
    if count[1] <= 0:
        return
    count[1] -= 1
    try:
        st = node.getState()
        role = node.getRoleName()
        if path and not st.contains(pyatspi.STATE_SHOWING):
            return
    except Exception:
        return
    editable = st.contains(pyatspi.STATE_EDITABLE)
    if role in ROLES or (role == "text" and editable):
        item = {"path": ".".join(map(str, path)), "role": role, "name": sanitize(node.name, 80)}
        item["states"] = [n for n, s in STATES if st.contains(s)]
        if not st.contains(pyatspi.STATE_SENSITIVE):
            item["states"].append("disabled")
        try:
            e = node.queryComponent().getExtents(pyatspi.DESKTOP_COORDS)
            item.update(x=e.x, y=e.y, w=e.width, h=e.height)
        except Exception:
            pass
        if role in TEXT_ROLES and role != "password text":
            try:
                t = node.queryText()
                item["value"] = sanitize(t.getText(0, min(t.characterCount, 80)), 80)
            except Exception:
                pass
        # Unnamed cells and icon buttons are noise the model cannot use.
        named = item["name"] or item.get("value") or role in TEXT_ROLES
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
            walk(child, path + [i], out, count, match)


def text(node, out, seen, budget):
    """Visible text of a subtree in reading order: names and Text contents.
    budget = [nodes left, characters collected so far] (a running total, not a re-sum per node)."""
    if budget[0] <= 0 or budget[1] > TEXT_LIMIT:
        return
    budget[0] -= 1
    try:
        if not node.getState().contains(pyatspi.STATE_SHOWING):
            return
        parts = []
        if node.getRoleName() != "password text":  # never read a password over D-Bus
            parts.append(node.name or "")
            try:
                t = node.queryText()
                parts.append(t.getText(0, min(t.characterCount, 2000)))
            except Exception:
                pass
        for p in parts:
            p = " ".join(sanitize(p, 2000).split())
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
            text(child, out, seen, budget)


def resolve(w, path):
    node = w
    for i in filter(None, path.split(".")):
        node = node.getChildAtIndex(int(i))
    return node


def request():
    """The element (and text) to act on: JSON on stdin, or the old argv form PATH ROLE NAME [TEXT]."""
    if len(sys.argv) > 4:
        a = sys.argv[4:] + ["", "", ""]
        return {"path": a[0], "role": a[1], "name": a[2], "text": sys.argv[7] if len(sys.argv) > 7 else None}
    try:
        req = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        req = {}
    return req if isinstance(req, dict) else {}


def main():
    mode, pid, title = sys.argv[1], int(sys.argv[2]), sys.argv[3]
    w = frame(pid, title)
    if w is None:
        print(json.dumps({"error": "окно не найдено в AT-SPI"}))
        return
    if mode == "tree":
        query, role = (sys.argv[4:] + ["", ""])[:2]
        out, count = [], [0, BUDGET]
        if query or role:
            count[1] = SEARCH_BUDGET
            walk(w, [], out, count, matcher(query, role))
            out.sort(key=lambda x: x[:2])
            count[0] = len(out)  # total = matches, not all elements
            out = [x[2] for x in out[:LIMIT]]
        else:
            walk(w, [], out, count)
        print(json.dumps({"window": sanitize(w.name), "items": out, "total": count[0]}, ensure_ascii=False))
        return
    if mode == "text":
        out = []
        try:
            node = resolve(w, sys.argv[4] if len(sys.argv) > 4 else "")
        except Exception:
            print(json.dumps({"error": "stale"}))
            return
        text(node, out, set(), [SEARCH_BUDGET, 0])
        print(json.dumps({"window": sanitize(w.name), "text": "\n".join(out)[:TEXT_LIMIT]}, ensure_ascii=False))
        return
    req = request()
    path, role, name = req.get("path", ""), req.get("role", ""), req.get("name", "")
    if mode == "set":
        try:
            node = resolve(w, path)
            assert node.getRoleName() == role and sanitize(node.name, 80) == name
        except Exception:
            print(json.dumps({"error": "stale"}))
            return
        if role == "password text":
            print(json.dumps({"error": "password"}))
            return
        want = req.get("text") or ""
        try:
            ok = node.queryEditableText().setTextContents(want)
            t = node.queryText()
            got = t.getText(0, t.characterCount)
            print(json.dumps({"ok": bool(ok), "value": got, "match": got == want}, ensure_ascii=False))
        except Exception as e:
            print(json.dumps({"error": f"поле не поддерживает ввод через AT-SPI: {e}"}, ensure_ascii=False))
        return
    try:
        node = resolve(w, path)
        same = node is not None and node.getRoleName() == role and sanitize(node.name, 80) == name
    except Exception:
        same = False
    if not same:
        print(json.dumps({"error": "stale"}))
        return
    if role == "password text":  # the server refuses too; never touch a password field from here
        print(json.dumps({"error": "password"}))
        return
    out = {"ok": False}
    if role not in TEXT_ROLES:  # "activate" on an entry would submit it; a mouse click just focuses
        try:
            a = node.queryAction()
            names = [a.getName(i).lower() for i in range(a.nActions)]
            for want in ("click", "press", "activate", "jump", "toggle", "open"):
                if want in names:
                    out["action"] = want
                    if a.doAction(names.index(want)):
                        out["ok"] = True
                        print(json.dumps(out))
                        return
                    break  # refused: fall back to the mouse with fresh extents
        except Exception:
            pass
    try:  # fresh position for the mouse fallback, the cached one may be stale
        e = node.queryComponent().getExtents(pyatspi.DESKTOP_COORDS)
        out.update(x=e.x, y=e.y, w=e.width, h=e.height)
    except Exception:
        pass
    print(json.dumps(out))


if __name__ == "__main__":
    main()
