"""COSMIC review fixes: AT-SPI window choice without a pid, the exact drag path check, looser app names only in DENY."""
import random
import sys
import time
import types

import pytest
import test_atspi_helper as helper
from test_atspi_helper import Node
from test_atspi_serve import serve

from desktop_control import app_rules
from desktop_control.backends.base import BackendError

atspi = helper.atspi  # the fake-pyatspi fixture
SHOWN, ACTIVE = "STATE_SHOWING", "STATE_ACTIVE"


class App(helper.App):
    def __init__(self, name, *wins, pid=7):
        super().__init__(pid, wins)
        self.name = name


@pytest.fixture
def find(atspi, monkeypatch):
    """find(app id, title, *apps, geom=...): the window frame() picks for pid 0."""
    def run(app_id, title, *apps, geom=None):
        sys.modules["pyatspi"].apps = list(apps)
        env = {"ATSPI_APP_ID": app_id} if app_id else {}
        if geom:
            env["ATSPI_GEOM"] = geom
        monkeypatch.setitem(atspi.REQ_ENV, "env", env)
        return atspi.frame(0, title)
    return run


# ---- AT-SPI window without a pid ----

@pytest.mark.parametrize("app_id, name", [
    ("org.good.Files", "org.bad.Files"), ("com.jgraph.drawio.desktop", "org.telegram.desktop"),
    ("com.acme.Client", "com.spotify.Client"), ("org.good.Files", "KeePassXC"), ("org.good.Files", ""),
    ("org.telegram.desktop", "desktop"), ("kate", "skate")])
def test_window_of_another_app_is_never_taken(find, app_id, name):
    assert find(app_id, "Holiday", App(name, Node("Private", states=(SHOWN, ACTIVE)))) is None
    assert find(app_id, "Holiday", App(name, Node("Holiday", states=(SHOWN, ACTIVE)))) is None


@pytest.mark.parametrize("app_id, name", [
    ("com.system76.CosmicFiles", "cosmic-files"), ("com.system76.CosmicFiles", "com.system76.CosmicFiles"),
    ("org.mozilla.firefox", "Firefox"), ("google-chrome", "Google Chrome"), ("org.telegram.desktop", "TelegramDesktop"),
    ("com.jgraph.drawio.desktop", "draw.io"), ("com.spotify.Client", "Spotify"), ("com.visualstudio.code", "Visual Studio Code"),
    ("org.gnome.TextEditor", "gnome-text-editor"), ("nautilus", "org.gnome.Nautilus"), ("org.kde.kate", "kate")])
def test_names_toolkits_really_use_still_match(find, app_id, name):
    w = Node("Holiday")
    assert find(app_id, "Holiday", App("zzz", Node("Holiday")), App(name, Node("Other"), w)) is w


def test_only_the_exact_title_counts(find):
    own = App("org.good.Files", Node("Holiday photos", states=(SHOWN, ACTIVE), extents=(5, 5, 800, 600)))
    for title in ("Holiday", "Holiday photos 2", "", "Else"):
        assert find("org.good.Files", title, own, geom="5,5,800,600") is None


def test_full_id_beats_a_namesake(find):
    w = Node("Holiday")
    assert find("org.good.Files", "Holiday", App("Files", Node("Holiday")), App("org.good.Files", w)) is w
    # the app is there under its full id, so its window cannot belong to the namesake
    assert find("org.good.Files", "Holiday", App("Files", Node("Holiday")), App("org.good.Files", Node("Old"))) is None


def test_several_windows_are_ambiguous(atspi, find):
    a, b = (Node("Holiday", extents=(0, 0, *size)) for size in ((800, 600), (500, 300)))
    for apps in ([App("files", a, b)], [App("Files", a), App("files", b)], [App("org.good.Files", a, b)]):
        with pytest.raises(atspi.AmbiguousWindow, match="Holiday"):
            find("org.good.Files", "Holiday", *apps)
    with pytest.raises(atspi.AmbiguousWindow):  # geometry says nothing about which app a short name means
        find("org.good.Files", "Holiday", App("files", a, b), geom="1000,9,800,600")
    assert find("org.good.Files", "Holiday", App("org.good.Files", b, a), geom="1000,9,800,600") is a
    with pytest.raises(atspi.AmbiguousWindow):  # both fit
        find("org.good.Files", "Holiday", App("org.good.Files", a, Node("Holiday", extents=(0, 0, 801, 600))),
             geom="1000,9,800,600")


def test_without_an_app_id_the_first_exact_title_as_before(find):
    a, b = Node("Settings"), Node("Settings")
    assert find("", "Settings", App("a", Node("x")), App("b", a), App("c", b)) is a


@pytest.mark.parametrize("argv, stdin", [
    (["tree"], {}), (["text"], {}), (["field"], {}), (["deny"], {"names": ["Delete"], "points": []}),
    (["act", "0", "push button", "Delete"], {}), (["set", "0", "entry", "x"], {"text": "t"})])
def test_every_mode_refuses_the_namesake(atspi, argv, stdin):
    btn = Node("Delete", role="push button", actions=["click"])
    sys.modules["pyatspi"].apps = [App("org.bad.Files", Node("Holiday", children=[btn]))]
    env = {"ATSPI_APP_ID": "org.good.Files"}
    got = serve(atspi, {"id": 1, "argv": [argv[0], "0", "Holiday", *argv[1:]], "stdin": stdin, "env": env})
    assert got == [{"id": 1, "error": "window not found in AT-SPI"}] and not btn.done


def test_worker_notices_a_second_window_with_the_title(atspi, monkeypatch):
    app = App("cosmic-files", Node("Home"))
    monkeypatch.setattr(sys.modules["pyatspi"], "apps", [app])
    req = {"argv": ["tree", "0", "Home"], "stdin": {}, "env": {"ATSPI_APP_ID": "com.system76.CosmicFiles"}}
    assert "error" not in serve(atspi, {"id": 1, **req})[0]
    app.append(Node("Home"))
    assert "ambiguous" in serve(atspi, {"id": 2, **req})[0]["error"]


# ---- the way of a drag ----

def verdict(wins, known, a, b, env):
    r = app_rules.AppRules(env)
    r.scene = lambda: (wins, known)
    try:
        r.check_path(a, b)
        return True
    except BackendError:
        return False


def brute(wins, known, a, b, allow):
    """Every crossing lies on a multiple of 1/(|dx||dy|): look at all of them and between them, in integers."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    n = 2 * max(1, abs(dx)) * max(1, abs(dy))
    for k in range(n + 1):
        x, y = a[0] * n + dx * k, a[1] * n + dy * k
        here = [app for (x0, y0, x1, y1), app in wins if x0 * n <= x < x1 * n and y0 * n <= y < y1 * n]
        if any(app == "bad" for app in (here[-1:] if known else here)) or (allow and not here):
            return False
    return True


def test_corner_pixel_is_not_lost_to_rounding():
    wins = [((0, 0, 4000, 4000), "ok"), ((483, 1511, 783, 1811), "bad")]
    for known in (True, False):
        assert not verdict(wins, known, (99, 1703), (851, 1327), {"DESKTOP_DENY_APPS": "bad"})


def test_random_corner_touches_are_refused():
    rnd = random.Random(1)
    for _ in range(1500):
        n = rnd.randrange(2, 60)
        k, ux, uy = rnd.randrange(1, n), rnd.randrange(1, 20), -rnd.randrange(1, 20)
        a = (rnd.randrange(0, 1500), rnd.randrange(1200, 2300))
        x, y = a[0] + ux * k, a[1] + uy * k
        wins = [((0, 0, 4000, 4000), "ok"), ((x, y, x + 300, y + 300), "bad")]
        assert not verdict(wins, True, a, (a[0] + ux * n, a[1] + uy * n), {"DESKTOP_DENY_APPS": "bad"})


def test_path_agrees_with_brute_force():
    rnd = random.Random(20261227)
    seen = set()
    for _ in range(3000):
        def point():
            return rnd.randrange(-9, 10), rnd.randrange(-9, 10)
        wins = [((x, y, x + rnd.randrange(0, 14), y + rnd.randrange(0, 14)), rnd.choice(("ok", "ok", "bad")))
                for x, y in (point() for _ in range(rnd.randrange(0, 6)))]
        if rnd.random() < 0.7:
            wins.insert(0, ((-10, -10, 10, 10), "ok"))
        a, b, known, allow = point(), point(), rnd.random() < 0.5, rnd.random() < 0.5
        want = brute(wins, known, a, b, allow)
        assert verdict(wins, known, a, b, {"DESKTOP_ALLOW_APPS": "ok"} if allow else {"DESKTOP_DENY_APPS": "bad"}) is want, \
            (wins, known, a, b, allow)
        seen.add((want, allow, known))
    assert len(seen) == 8


def test_long_drag_stays_fast():
    rnd = random.Random(3)
    wins = [((0, 0, 4000, 4000), "ok")] + [((x, y, x + 900, y + 700), "ok") for x, y in
                                            ((rnd.randrange(3000), rnd.randrange(3000)) for _ in range(30))]
    pts = [(rnd.randrange(4000), rnd.randrange(4000)) for _ in range(500)]
    r = app_rules.AppRules({"DESKTOP_DENY_APPS": "bad"})
    r.scene = lambda: (wins, True)
    t = time.process_time()
    for p, q in zip(pts, pts[1:]):
        r.check_path(p, q)
    assert time.process_time() - t < 5  # well under a second here; slow CI machines


# ---- names equal only without their separators ----

@pytest.mark.parametrize("listed, app", [
    ("cosmic-files", "com.system76.CosmicFiles"), ("visual studio code", "VisualStudioCode"),
    ("com.system76.CosmicFiles", "com.system76.cosmic-files"), ("my_app", "my-app"), ("re-mote", "remote")])
def test_separators_are_ignored_for_deny_only(listed, app):
    assert not app_rules.AppRules({"DESKTOP_DENY_APPS": listed}).allowed(app)
    r = app_rules.AppRules({"DESKTOP_ALLOW_APPS": listed})
    assert not r.allowed(app)
    assert "DESKTOP_ALLOW_APPS" in str(r.refusal(app))
    assert app_rules.AppRules({"DESKTOP_ALLOW_APPS": app}).allowed(app)


def test_names_list_windows_shows_work_in_allow():
    for name in ("com.system76.CosmicFiles", "CosmicFiles", "cosmicfiles"):
        assert app_rules.AppRules({"DESKTOP_ALLOW_APPS": name}).allowed("com.system76.CosmicFiles")


def test_loose_deny_reaches_launch(monkeypatch):
    monkeypatch.setattr(app_rules.sys, "platform", "linux")
    monkeypatch.setattr(app_rules.desktop_entry, "APP_DIRS", [])
    with pytest.raises(BackendError, match="DESKTOP_DENY_APPS"):
        app_rules.AppRules({"DESKTOP_DENY_APPS": "cosmic-files"}).check_launch("com.system76.CosmicFiles")


def test_doctor_shows_the_list_as_written():
    r = app_rules.AppRules({"DESKTOP_DENY_APPS": "cosmic-files"})
    r.scene = lambda: ([], True)
    r.be = types.SimpleNamespace()
    assert "DESKTOP_DENY_APPS: cosmic-files;" in r.doctor()[0][2]


def test_a_namesake_that_fits_two_open_windows_is_refused(find, atspi, monkeypatch):
    """"Files" may be org.good.Files or org.bad.Files: with both windows open under one title, nobody can tell."""
    home = Node("Home")
    assert find("org.good.Files", "Home", App("Files", home)) is home
    env = {"ATSPI_APP_ID": "org.good.Files", "ATSPI_NAMESAKES": "org.kde.kate\norg.bad.Files"}
    monkeypatch.setitem(atspi.REQ_ENV, "env", env)
    with pytest.raises(atspi.AmbiguousWindow):
        atspi.frame(0, "Home")
    monkeypatch.setitem(atspi.REQ_ENV, "env", {**env, "ATSPI_NAMESAKES": "org.kde.kate"})
    assert atspi.frame(0, "Home") is home


@pytest.mark.parametrize("raw", ["x" * 300, "one\ttwo", "line\nbreak"])
def test_long_and_odd_titles_are_compared_as_the_window_list_shows_them(find, raw):
    from desktop_control.a11y import sanitize
    w = Node(raw)
    assert find("org.good.Files", sanitize(raw), App("Files", w)) is w
