# AT-SPI helper for the local agent. Run as: python3 -I -c <this> tree PID TITLE [QUERY [ROLE]]
#                                         or: python3 -I -c <this> text PID TITLE [PATH]
#                                         or: python3 -I -c <this> act PID TITLE PATH ROLE NAME
# Prints one JSON object on stdout.
import json
import sys

import pyatspi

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


def frame(pid, title):
    mine, others = [], []
    for app in pyatspi.Registry.getDesktop(0):
        try:
            wins = [w for w in app if w is not None]
            (mine if app.get_process_id() == pid else others).extend(wins)
        except Exception:
            continue
    tests = [
        lambda w: w.name == title,
        lambda w: bool(w.name) and (w.name in title or title in w.name),
    ]
    # Flatpak apps report a sandbox PID to the window manager, so title-only matches go last.
    for pool, extra in ((mine, [lambda w: w.getState().contains(pyatspi.STATE_ACTIVE), lambda w: True]), (others, [])):
        for test in tests + extra:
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
        item = {"path": ".".join(map(str, path)), "role": role, "name": (node.name or "")[:80]}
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
                item["value"] = t.getText(0, min(t.characterCount, 80))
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


def matcher(query, role):
    q, r = query.casefold(), role.casefold()

    def rank(item):
        if r and r not in item["role"]:
            return None
        if not q:
            return 0
        name, value = item["name"].casefold(), item.get("value", "").casefold()
        for score, ok in enumerate((name == q, name.startswith(q), q in name, q in value)):
            if ok:
                return score
        return None
    return rank


def text(node, out, seen, budget):
    """Visible text of a subtree in reading order: names and Text contents."""
    if budget[0] <= 0 or sum(map(len, out)) > TEXT_LIMIT:
        return
    budget[0] -= 1
    try:
        if not node.getState().contains(pyatspi.STATE_SHOWING):
            return
        parts = [node.name or ""]
        try:
            t = node.queryText()
            parts.append(t.getText(0, min(t.characterCount, 2000)))
        except Exception:
            pass
        if node.getRoleName() == "password text":
            parts = []
        for p in parts:
            p = " ".join(p.split())
            if p and p not in seen:
                seen.add(p)
                out.append(p)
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
        print(json.dumps({"window": w.name or "", "items": out, "total": count[0]}, ensure_ascii=False))
        return
    if mode == "text":
        out = []
        try:
            node = resolve(w, sys.argv[4] if len(sys.argv) > 4 else "")
        except Exception:
            print(json.dumps({"error": "stale"}))
            return
        text(node, out, set(), [SEARCH_BUDGET])
        print(json.dumps({"window": w.name or "", "text": "\n".join(out)[:TEXT_LIMIT]}, ensure_ascii=False))
        return
    path, role, name = sys.argv[4], sys.argv[5], sys.argv[6]
    try:
        node = resolve(w, path)
        same = node is not None and node.getRoleName() == role and (node.name or "")[:80] == name
    except Exception:
        same = False
    if not same:
        print(json.dumps({"error": "stale"}))
        return
    if role not in TEXT_ROLES:  # "activate" on an entry would submit it; a mouse click just focuses
        try:
            a = node.queryAction()
            names = [a.getName(i).lower() for i in range(a.nActions)]
            for want in ("click", "press", "activate", "jump", "toggle", "open"):
                if want in names:
                    print(json.dumps({"ok": bool(a.doAction(names.index(want))), "action": want}))
                    return
        except Exception:
            pass
    print(json.dumps({"ok": False}))


main()
