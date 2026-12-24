"""Freedesktop .desktop entries: lookup and Exec parsing shared by the X11 and Wayland backends.

Lookup follows the XDG rule that the first directory holding an id wins: a user entry overrides
(and with Hidden=true deletes) a system entry with the same id. Pure Python, no display needed.
"""
from __future__ import annotations

import os
import shlex
from pathlib import Path

# Highest priority first: user dirs, then system and flatpak/snap exports. Read at call time, so
# tests can monkeypatch it.
APP_DIRS = [
    "~/.local/share/applications",
    "~/.local/share/flatpak/exports/share/applications",
    "/usr/local/share/applications",
    "/usr/share/applications",
    "/var/lib/flatpak/exports/share/applications",
    "/var/lib/snapd/desktop/applications",
]

_SHELLS = {"sh", "bash", "dash", "zsh", "ksh"}
_ENV_ARG_OPTS = {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}


def _dirs() -> list[Path]:
    return [p for p in (Path(os.path.expanduser(d)) for d in APP_DIRS) if p.is_dir()]


def _all_entries() -> dict[str, Path]:
    """{desktop id: path of the highest-priority file with that id}."""
    found: dict[str, Path] = {}
    for d in _dirs():
        try:
            files = sorted(d.glob("*.desktop"))
        except OSError:
            continue
        for f in files:
            found.setdefault(f.stem, f)
    return found


def parse_text(content: str) -> dict[str, str]:
    """Keys of the [Desktop Entry] group (localized keys like Name[ru] kept under their own name;
    the first occurrence of a key wins)."""
    entry: dict[str, str] = {}
    in_entry = False
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            in_entry = line == "[Desktop Entry]"
        elif in_entry and "=" in line:
            k, _, v = line.partition("=")
            entry.setdefault(k.strip(), v.strip())
    return entry


def parse_entry(path: str | os.PathLike) -> dict[str, str]:
    """[Desktop Entry] keys of a .desktop file ({} if it can't be read)."""
    try:
        return parse_text(Path(path).read_text(errors="replace"))
    except OSError:
        return {}


def _true(entry: dict[str, str], key: str) -> bool:
    return entry.get(key, "").strip().lower() == "true"


def is_hidden(entry: dict[str, str]) -> bool:
    """Hidden=true (the entry is deleted) or NoDisplay=true (kept out of menus)."""
    return _true(entry, "Hidden") or _true(entry, "NoDisplay")


def find_path(desktop_id: str) -> Path | None:
    for d in _dirs():
        p = d / f"{desktop_id}.desktop"
        if p.is_file():
            return p
    return None


def find_ids(query: str) -> list[str]:
    """Desktop ids matching `query`: exact matches first (the id itself, its last reverse-DNS part,
    or the Name), then ids or Names containing it, shortest id first. Hidden=true entries are
    always skipped (that is how a user deletes a system entry); NoDisplay=true helpers are skipped
    among fuzzy matches but an exact id still finds them."""
    q = query.strip().lower()
    if not q:
        return []
    exact, fuzzy = [], []
    for did, path in _all_entries().items():
        low = did.lower()
        id_hit = q in low
        entry = None
        if not id_hit:
            entry = parse_entry(path)
            if q not in entry.get("Name", "").lower():
                continue
        entry = entry if entry is not None else parse_entry(path)
        if _true(entry, "Hidden"):
            continue
        is_exact = low == q or low.endswith("." + q) or entry.get("Name", "").strip().lower() == q
        if is_exact and (low == q or low.endswith("." + q) or not _true(entry, "NoDisplay")):
            exact.append(did)
        elif not _true(entry, "NoDisplay"):
            fuzzy.append(did)
    return sorted(exact, key=len) + sorted(fuzzy, key=lambda i: (len(i), i))


def parse_exec(line: str) -> list[str]:
    """Exec value -> argv, never through a shell: quoting undone, field codes (%f %U %i ...) dropped,
    "%%" turned into "%". Broken quoting falls back to splitting on whitespace."""
    try:
        parts = shlex.split(line)
    except ValueError:
        parts = line.split()
    return [a.replace("%%", "%") for a in parts if not (len(a) == 2 and a[0] == "%" and a != "%%")]


def desktop_program(argv: list[str]) -> str:
    """The real program an argv runs: past `env [-opts] VAR=x`, `sh -c "..."` (parsed recursively,
    `exec` skipped), and for `flatpak run [--opts] app.id` the app id."""
    i = 0
    while i < len(argv):
        a = argv[i]
        base = os.path.basename(a)
        if base == "env":
            i += 1
            while i < len(argv) and (argv[i].startswith("-") or "=" in argv[i]):
                i += 2 if argv[i] in _ENV_ARG_OPTS else 1
            continue
        if base == "exec" or ("=" in a and not a.startswith(("/", "-")) and a.split("=")[0].isidentifier()):
            i += 1  # `exec prog` or a leading VAR=x assignment
            continue
        if base in _SHELLS and "-c" in argv[i + 1:]:
            j = argv.index("-c", i + 1)
            if j + 1 < len(argv):
                return desktop_program(parse_exec(argv[j + 1]))
            return ""
        if base == "flatpak" and i + 1 < len(argv) and argv[i + 1] == "run":
            rest = [x for x in argv[i + 2:] if not x.startswith("-")]
            return rest[0] if rest else ""
        return a
    return ""


def exec_for(desktop_id: str) -> list[str] | None:
    """argv of the highest-priority entry with this id, or None (no entry, no Exec, empty Exec)."""
    path = find_path(desktop_id)
    if path is None:
        return None
    line = parse_entry(path).get("Exec")
    argv = parse_exec(line) if line else []
    return argv or None
