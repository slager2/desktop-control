"""App classification shared by all backends."""
from __future__ import annotations

import os
import re

# Executables/app names that are Chromium or Electron: they expose web content to the
# accessibility API only when started with --force-renderer-accessibility.
CHROMIUM_LIKE = (
    "chrome", "google-chrome", "chromium", "chromium-browser", "brave", "brave-browser", "msedge",
    "microsoft-edge", "vivaldi", "opera", "yandex-browser", "arc", "electron", "code", "code-insiders",
    "codium", "cursor", "windsurf", "slack", "discord", "obsidian", "notion", "teams", "teams-for-linux",
    "spotify", "figma-linux", "figma", "postman", "signal-desktop", "element-desktop", "whatsapp",
    "1password", "bitwarden", "github-desktop", "mattermost", "zoom",
)
_WORD = re.compile(r"[a-z0-9]+")


def is_chromium_like(name_or_exec: str) -> bool:
    """True if a command line, .desktop id, exe path or app name names a Chromium/Electron app.
    Matches whole tokens of the program's basename, so "codeblocks" or "edgeville" don't match."""
    if not name_or_exec:
        return False
    first = name_or_exec.strip().split()[0] if name_or_exec.strip() else ""
    base = os.path.basename(first.strip('"')).lower()
    base = re.sub(r"\.(exe|app|desktop)$", "", base)
    candidates = {base, *base.split(".")}  # reverse-DNS ids: com.visualstudio.code -> code
    candidates |= {base.replace(" ", "-")}
    if candidates & set(CHROMIUM_LIKE):
        return True
    # "Google Chrome", "Microsoft Edge", "Visual Studio Code"
    words = set(_WORD.findall(name_or_exec.lower()))
    return bool(words & {"chrome", "chromium", "brave", "edge", "vivaldi", "electron", "slack", "discord",
                         "obsidian", "notion", "spotify", "postman", "cursor"}) or "visual studio code" in name_or_exec.lower()
