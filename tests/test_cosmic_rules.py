"""COSMIC review fixes: AT-SPI window choice without a pid, the exact drag path check, looser app names only in DENY."""
import sys

import pytest
import test_atspi_helper as helper
from test_atspi_helper import Node
from test_atspi_serve import serve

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
