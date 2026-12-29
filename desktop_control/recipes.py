"""Recipes: steps that worked once, kept with names for the texts that vary, to be run again in one call."""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

NAME = re.compile(r"[\w][\w .-]{0,59}", re.UNICODE)
KEY = re.compile(r"[^\W\d]\w{0,39}", re.UNICODE)
KEEP = 200  # steps remembered in one session


class RecipeError(RuntimeError):
    pass


def folder(env=os.environ) -> Path:
    if own := env.get("DESKTOP_RECIPES"):
        return Path(own).expanduser()
    base = env.get("LOCALAPPDATA") if sys.platform == "win32" else env.get("XDG_DATA_HOME")
    return Path(base or Path.home() / ".local/share") / "desktop-control" / "recipes"


def path(name: str) -> Path:
    if not NAME.fullmatch(name) or name.endswith("."):
        raise RecipeError("name: 1-60 letters, digits, spaces, dots, - or _")
    return folder() / f"{name}.json"


def walk(x, f):
    if isinstance(x, str):
        return f(x)
    if isinstance(x, list):
        return [walk(v, f) for v in x]
    return {k: v if k == "tool" else walk(v, f) for k, v in x.items()} if isinstance(x, dict) else x


def check_values(values: dict | None) -> dict[str, str]:
    values = values or {}
    for k, v in values.items():
        if not KEY.fullmatch(k) or not isinstance(v, str):
            raise RecipeError(f"values: a name made of letters and a text for each, not {k!r}: {v!r}")
    return values


def with_names(steps: list[dict], values: dict[str, str]) -> list[dict]:
    """Replace each of the texts by {its name}, longer texts first."""
    order = sorted(((v, k) for k, v in values.items() if v), key=lambda p: -len(p[0]))
    if not order:
        return steps
    rx, names = re.compile("|".join(re.escape(v) for v, _ in order)), dict(order)
    out = walk(steps, lambda s: rx.sub(lambda m: "{" + names[m[0]] + "}", s))
    unused = [k for k in values if "{" + k + "}" not in json.dumps(out, ensure_ascii=False)]
    if unused:
        raise RecipeError(f"values: no step contains the text of {', '.join(unused)}: nothing was saved")
    return out


def filled(recipe: dict, values: dict[str, str]) -> list[dict]:
    names = recipe["names"]
    missing, extra = [n for n in names if n not in values], [n for n in values if n not in names]
    if missing or extra:
        raise RecipeError("; ".join([*([f"values missing: {', '.join(missing)}"] if missing else []),
                                     *([f"unknown values: {', '.join(extra)}"] if extra else [])]) + ": nothing was done")
    if not names:
        return recipe["steps"]
    rx = re.compile("|".join(re.escape("{" + n + "}") for n in names))
    return walk(recipe["steps"], lambda s: rx.sub(lambda m: values[m[0][1:-1]], s))


def save(name: str, steps: list[dict], names: list[str]) -> Path:
    p = path(name)
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump({"version": 1, "names": names, "steps": steps}, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)
    return p


def load(name: str) -> dict:
    p = path(name)
    try:
        r = json.loads(p.read_text(encoding="utf-8"))
        if r["version"] != 1 or not all(isinstance(s, dict) for s in r["steps"]) or not all(KEY.fullmatch(n) for n in r["names"]):
            raise ValueError
        return r
    except FileNotFoundError:
        raise RecipeError(f'no recipe "{name}". There are: {", ".join(names()) or "none"}')
    except (ValueError, KeyError, TypeError, OSError):
        raise RecipeError(f"recipe {p} cannot be read")


def names() -> list[str]:
    try:
        return sorted(p.stem for p in folder().glob("*.json"))
    except OSError:
        return []


def listing() -> str:
    rows = []
    for n in names():
        try:
            r = load(n)
            rows.append(f'"{n}": {len(r["steps"])} steps' + (f", values: {', '.join(r['names'])}" if r["names"] else ""))
        except RecipeError as e:
            rows.append(f'"{n}": {e}')
    return "\n".join(rows) or "no recipes yet"


def shown(steps: list[dict]) -> str:
    return "\n".join(f"{i}. {s['tool']} " + ", ".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in s.items() if k != "tool")
                     for i, s in enumerate(steps, 1))
