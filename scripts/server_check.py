"""Act as an MCP client of a freshly installed server and check that an agent on a machine without a screen can work:
start a GTK program, find and press its parts, type Cyrillic, take a screenshot, read the screen with OCR.

    .venv/bin/python scripts/server_check.py [--browser NAME] [--no-ocr] -- COMMAND TO START THE SERVER

It starts programs, clicks and types, so it runs on DESKTOP_SCREEN=hidden only. The proof is what the program itself
wrote, not what the tools said. scripts/clean_install.sh runs this in a clean container."""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
import tempfile
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

TEXT = "Привет, server 42"
PAGE = "<title>check page</title><h1>Browser works</h1><button onclick=\"document.title='pressed'\">Press me</button>"


class Failed(Exception):
    pass


async def call(session: ClientSession, tool: str, quiet: bool = False, **args) -> str:
    start = time.monotonic()
    r = await session.call_tool(tool, args)
    text = "\n".join(getattr(c, "text", f"<{c.type}>") for c in r.content)
    if not quiet:
        print(f"--- {tool} {args or ''} ({time.monotonic() - start:.1f} s){' ERROR' if r.isError else ''}\n{text[:3000]}", flush=True)
    if r.isError:
        raise Failed(f"{tool}: {text}")
    return text


async def until(what: str, probe, seconds: float = 20):
    """The first true result of probe(); a tool error counts as "not yet"."""
    end, last = time.monotonic() + seconds, None
    while time.monotonic() < end:
        try:
            if got := await probe():
                return got
        except Failed as e:
            last = e
        await asyncio.sleep(0.3)
    raise Failed(f"{what}: not within {seconds:.0f} s" + (f" ({last})" if last else ""))


def need(ok, what: str) -> None:
    if not ok:
        raise Failed(what)


async def check_doctor(s: ClientSession) -> None:
    rows = (await call(s, "doctor")).splitlines()
    need(any(r.startswith("✓ own screen") for r in rows), "doctor does not confirm the own screen")
    bad = [r for r in rows if r.startswith("✗")]
    need(not bad, f"doctor: {bad}")


async def check_gtk(s: ClientSession, folder: Path, ocr: bool) -> None:
    out = folder / "answer"
    script = folder / "install-check"  # its folder is in the server's PATH: `launch` takes a program's name
    script.write_text(f"#!/bin/sh\nexec zenity --entry --title='Install check' --text='Type here please' > {out}\n")
    script.chmod(0o755)
    await call(s, "launch", app=script.name)

    async def field():
        return ("Install check" in await call(s, "list_windows", quiet=True)
                and "found 1" in await call(s, "ui_find", quiet=True, role="text", window="Install check"))
    await until("the GTK window", field)
    shot = await s.call_tool("screenshot", {})
    need(any(c.type == "image" and len(c.data) > 2000 for c in shot.content), "no picture in the screenshot")
    if ocr:
        need("Type here" in await call(s, "find_text", query="Type here please"), "OCR did not find the text")
    await call(s, "type_text", text=TEXT, window="Install check")
    await call(s, "ui_click", query="OK", window="Install check")

    async def answered():
        return out.exists() and out.read_text().strip()
    got = await until("the program's own output", answered)
    need(got == TEXT, f"the program got {got!r} instead of {TEXT!r}")


async def check_browser(s: ClientSession, folder: Path, browser: str) -> None:
    page = folder / "page.html"
    page.write_text(PAGE)
    await call(s, "launch", app=browser)

    async def window():
        return re.search(r"chrom|firefox", await call(s, "list_windows", quiet=True), re.I)
    await until("the browser's window", window, 40)

    async def opened():
        """Typed again if need be: a browser that is still starting puts its own first page over ours."""
        await call(s, "key", combo="ctrl+l")
        await call(s, "type_text", text=page.as_uri(), enter=True)
        await asyncio.sleep(2)
        return "check page" in await call(s, "list_windows")
    await until("the page in the browser", opened, 40)

    async def button():
        return "found 1" in await call(s, "ui_find", quiet=True, query="Press me")
    await until("the button of the page", button)
    await call(s, "ui_click", query="Press me")

    async def pressed():
        return "pressed" in await call(s, "list_windows", quiet=True)
    await until("the page's reaction to the click", pressed)


def zombies(parent: int) -> list[str]:
    """Dead children the server has not collected."""
    out = []
    for d in Path("/proc").glob("[0-9]*"):
        try:
            name, rest = (d / "stat").read_text().rsplit(")", 1)
        except OSError:
            continue
        if rest.split()[0] == "Z" and int(rest.split()[1]) == parent:
            out.append(name.split("(", 1)[1])
    return out


def servers() -> set[int]:
    """Processes that are a child of ours."""
    me = os.getpid()
    return {int(d.name) for d in Path("/proc").glob("[0-9]*")
            if re.search(rf"^PPid:\s+{me}$", _read(d / "status"), re.M)}


def _read(p: Path) -> str:
    try:
        return p.read_text()
    except OSError:
        return ""


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--browser", default="")
    ap.add_argument("--no-ocr", action="store_true")
    ap.add_argument("command", nargs="+")
    a = ap.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "DESKTOP_SCREEN": "hidden", "PATH": f"{tmp}:{os.environ['PATH']}"}
        async with stdio_client(StdioServerParameters(command=a.command[0], args=a.command[1:], env=env)) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                await check_doctor(s)
                await check_gtk(s, Path(tmp), not a.no_ocr)
                if a.browser:
                    await check_browser(s, Path(tmp), a.browser)
                await call(s, "doctor")  # starts programs: Python collects dead children then
                left = [z for pid in servers() for z in zombies(pid)]
                need(not left, f"the server left zombies: {left}")
    print("\nOK: " + ("GTK program" + ("" if a.no_ocr else ", OCR") + (f", {a.browser}" if a.browser else "")))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as e:
        while inner := getattr(e, "exceptions", None):  # anyio wraps what happens in its contexts, once per context
            e = inner[0]
        print(f"\nFAILED: {e or type(e).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
