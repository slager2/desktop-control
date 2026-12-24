"""Shared .desktop parser: Exec parsing, real-program detection, lookup order and hiding."""
import pytest

from desktop_control import desktop_entry as de


@pytest.mark.parametrize("line, want", [
    ("/usr/bin/google-chrome-stable %U", ["/usr/bin/google-chrome-stable"]),
    ("code --new-window %F", ["code", "--new-window"]),
    ('sh -c "echo 100%%"', ["sh", "-c", "echo 100%"]),
    ("app --fmt=%%d %f", ["app", "--fmt=%d"]),
    ("app %%", ["app", "%"]),
    ("app %i %c %k %u", ["app"]),
    ("%U", []),
    ('"/opt/My App/app" --name "a b" %U', ["/opt/My App/app", "--name", "a b"]),
    ("'/opt/x y/z' --q", ["/opt/x y/z", "--q"]),
    ('broken "quote %U', ["broken", '"quote']),
    ("flatpak run --branch=stable com.visualstudio.code --file-forwarding @@ %F @@",
     ["flatpak", "run", "--branch=stable", "com.visualstudio.code", "--file-forwarding", "@@", "@@"]),
])
def test_parse_exec(line, want):
    assert de.parse_exec(line) == want


def test_parse_text_reads_only_the_main_group():
    e = de.parse_text("# comment\n[Desktop Entry]\nName=Code\nName[ru]=Код\nExec=code %F\nNoDisplay=true\n"
                      "# Exec=commented\n[Desktop Action new]\nExec=code --new-window\n")
    assert e["Exec"] == "code %F" and e["NoDisplay"] == "true" and e["Name"] == "Code" and e["Name[ru]"] == "Код"


def test_parse_entry_missing_file(tmp_path):
    assert de.parse_entry(tmp_path / "nope.desktop") == {}


@pytest.mark.parametrize("argv, want", [
    (["/usr/bin/code"], "/usr/bin/code"),
    (["env", "BAMF_DESKTOP_FILE_HINT=/x.desktop", "/snap/bin/code", "--foo"], "/snap/bin/code"),
    (["/usr/bin/env", "A=1", "-i", "slack"], "slack"),
    (["env", "-u", "DISPLAY", "GDK_BACKEND=x11", "discord"], "discord"),
    (["flatpak", "run", "com.discordapp.Discord"], "com.discordapp.Discord"),
    (["/usr/bin/flatpak", "run", "--branch=stable", "--arch=x86_64", "--command=code", "com.visualstudio.code",
      "--new-window"], "com.visualstudio.code"),
    (["sh", "-c", "exec /opt/brave/brave-browser --x"], "/opt/brave/brave-browser"),
    (["/bin/bash", "-c", "FOO=1 env BAR=2 obsidian %u"], "obsidian"),
    (["sh", "-c"], ""),
    (["flatpak", "run"], ""),
    ([], ""),
])
def test_desktop_program(argv, want):
    assert de.desktop_program(argv) == want


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    user, system = tmp_path / "user", tmp_path / "system"
    user.mkdir()
    system.mkdir()
    monkeypatch.setattr(de, "APP_DIRS", [str(user), str(tmp_path / "missing"), str(system)])

    def put(d, name, body):
        (d / f"{name}.desktop").write_text("[Desktop Entry]\n" + body)
    return user, system, put


def test_user_dir_takes_precedence(dirs):
    user, system, put = dirs
    put(system, "editor", "Exec=/usr/bin/editor %F\n")
    put(user, "editor", "Exec=/home/me/bin/editor --mine %F\n")
    assert de.exec_for("editor") == ["/home/me/bin/editor", "--mine"]
    assert de.find_ids("editor") == ["editor"]


def test_user_hidden_entry_deletes_system_one(dirs):
    user, system, put = dirs
    put(system, "spam", "Exec=spam\n")
    put(user, "spam", "Hidden=true\n")
    assert de.find_ids("spam") == []


def test_find_ids_skips_hidden_and_nodisplay_fuzzy(dirs):
    _, system, put = dirs
    put(system, "tg-url", "Exec=telegram -- %u\nNoDisplay=true\n")
    put(system, "org.telegram.desktop", "Exec=telegram %u\n")
    put(system, "tg-old", "Exec=telegram\nHidden=true\n")
    assert de.find_ids("t") == ["org.telegram.desktop"]


def test_find_ids_exact_first_and_exact_nodisplay_kept(dirs):
    _, system, put = dirs
    put(system, "helper", "Exec=helper\nNoDisplay=true\n")
    put(system, "helper-gui", "Exec=helper-gui\n")
    put(system, "org.example.helper", "Exec=helper2\n")
    assert de.find_ids("helper") == ["helper", "org.example.helper", "helper-gui"]


def test_find_ids_by_name(dirs):
    _, system, put = dirs
    put(system, "com.visualstudio.code", "Name=Visual Studio Code\nExec=code\n")
    put(system, "org.x.notes", "Name=Studio Notes\nExec=notes\n")
    assert de.find_ids("visual studio code") == ["com.visualstudio.code"]
    assert de.find_ids("studio") == ["org.x.notes", "com.visualstudio.code"]


def test_exec_for_missing(dirs):
    _, system, put = dirs
    put(system, "noexec", "Name=X\n")
    put(system, "codes", "Exec=%U\n")
    assert de.exec_for("noexec") is None and de.exec_for("codes") is None and de.exec_for("absent") is None


def test_is_hidden():
    assert de.is_hidden({"Hidden": "True"}) and de.is_hidden({"NoDisplay": "true"})
    assert not de.is_hidden({"Hidden": "false"}) and not de.is_hidden({})


def test_app_dirs_user_first():
    assert de.APP_DIRS[0].startswith("~")
    first_system = next(i for i, d in enumerate(de.APP_DIRS) if not d.startswith("~"))
    assert all(not d.startswith("~") for d in de.APP_DIRS[first_system:])
