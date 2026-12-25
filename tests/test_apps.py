"""is_chromium_like: programs, command lines, ids and app names; no false positives on lookalikes."""
import pytest

from desktop_control.apps import CHROMIUM_LIKE, is_chromium_like


@pytest.mark.parametrize("s", [
    # basenames and paths
    "chrome", "google-chrome", "/usr/bin/google-chrome-stable", "google-chrome-beta", "chromium-freeworld",
    "/usr/bin/chromium-browser", "brave-browser", "msedge.exe", r"C:\Program Files (x86)\Microsoft\Edge\msedge.exe",
    "vivaldi-stable", "opera", "yandex-browser", "Arc.app", "arc", "code", "code-insiders", "code-oss", "vscode",
    "codium", "cursor", "windsurf", "Slack.exe", "discord", "obsidian", "notion", "teams", "teams-for-linux",
    "spotify", "figma", "figma-linux", "postman", "signal", "signal-desktop", "element-desktop", "whatsapp",
    "whatsapp-for-linux", "1password", "Bitwarden.exe", "mattermost", "zoom", "electron",
    # quoted paths with spaces and command lines
    '"/opt/My App/slack.exe" --x', '"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe" --flag',
    r"C:\Program Files\Google\Chrome\Application\chrome.exe --flag",
    "'/opt/Brave Browser/brave' --incognito", "/usr/share/code/code --unity-launch %F",
    "env BAMF_DESKTOP_FILE_HINT=/x.desktop /snap/bin/slack %U", "flatpak run com.discordapp.Discord",
    "flatpak run --branch=stable com.visualstudio.code", "sh -c 'exec /opt/Obsidian/obsidian'",
    # desktop / bundle ids
    "com.visualstudio.code", "com.google.Chrome", "us.zoom.Zoom", "org.signal.Signal", "com.spotify.Client.desktop",
    "md.obsidian.Obsidian",
    # app names
    "Google Chrome", "Microsoft Edge", "Visual Studio Code", "Brave Browser", "Microsoft Teams", "Yandex Browser",
    "Discord",
])
def test_matches(s):
    assert is_chromium_like(s), s


@pytest.mark.parametrize("s", [
    "", "   ", "codeblocks", "/usr/bin/codeblocks", "edgeville", "edge", "bash — ~/cursor-fix",
    "obsidian_notes.md", "/home/me/obsidian_notes.md", "zoomit", "ZoomIt64.exe", "arcade", "archive-manager",
    "zoom-player", "codelite", "signal-cli", "elementary-files", "teamspeak", "operator", "firefox", "gedit",
    "/usr/bin/gnome-terminal", "slackware-installer", "spotifyd-config", "notional", "cursorless",
    "env NAME=slack /usr/bin/gedit", "flatpak run org.gnome.Calculator", "sh -c 'notify-send discord'",
    "nautilus /home/me/chrome-profiles",
])
def test_no_false_positives(s):
    assert not is_chromium_like(s), s


def test_short_common_words_are_exact_only():
    # "arc", "zoom", "cursor" match only as the whole program name, never as a word of a longer string
    for w in ("arc", "zoom", "cursor"):
        assert w in CHROMIUM_LIKE
        assert is_chromium_like(w)
        assert not is_chromium_like(f"Photo {w} tool")
        assert not is_chromium_like(f"{w}-helper")


def test_none_safe():
    assert is_chromium_like(None) is False  # type: ignore[arg-type]


def test_underscore_and_app_bundle_paths():
    for s in ("teams_for_linux", "/snap/bin/teams_for_linux", "/Applications/Google Chrome.app"):
        assert is_chromium_like(s), s
    assert not is_chromium_like("/Applications/Photo Booth.app")
