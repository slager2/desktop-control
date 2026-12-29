"""Benchmark: 20 desktop tasks done by a real model through the MCP server, checked by scripts.

Every run gets its own hidden X display, D-Bus session and home folder, so neither your desktop nor the runs of
others are touched. Linux X11 only (Xvfb or Xephyr, metacity, nemo, xed, zenity, gnome-terminal, Google Chrome, and
the `claude` command with a login).

    python benchmarks/run.py --out results.jsonl [--runs 5] [--tasks form,mask] [--jobs 2] [--model ...]
    python benchmarks/run.py --out before.jsonl --root ../old-checkout    # the server and skill of another version
    python benchmarks/run.py --report results.jsonl

A run is one line of the results file; failed ones stay there. Runs already in the file are not repeated.
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures as cf
import io
import json
import os
import re
import secrets
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SYSTEM_PYTHON = "/usr/bin/python3"
TAIL = ("\n\nРаботай только через инструменты desktop. На экране есть и другие окна, они к задаче не относятся. Когда закончишь, "
        "проверь результат. Последней строкой ответа напиши ГОТОВО, если задача сделана, или НЕ ВЫШЛО, если нет.")
LIMIT = 300  # s for one run


class World:
    """One run: display, session bus, home, programs."""

    def __init__(self, display: int):
        self.n, self.token, self.answer = display, secrets.token_hex(6), ""
        self.dir = Path(tempfile.mkdtemp(prefix="dc-bench-"))
        self.home, self.run_dir = self.dir / "home", self.dir / "run"
        self.docs = self.home / "Документы"
        self.docs.mkdir(parents=True)
        self.run_dir.mkdir(mode=0o700)
        self.procs: list[subprocess.Popen] = []
        self.named: dict[str, subprocess.Popen] = {}
        keep = {k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "LC_ALL", "LANGUAGE", "XAUTHORITY")}
        self.env = {**keep, "HOME": str(self.home), "XDG_RUNTIME_DIR": str(self.run_dir), "DISPLAY": f":{display}",
                    "XDG_SESSION_TYPE": "x11", "GSETTINGS_BACKEND": "memory", "NO_AT_BRIDGE": "0", "GVFS_DISABLE_FUSE": "1", "GTK_MODULES": "gail:atk-bridge",
                    "ACCESSIBILITY_ENABLED": "1", "GNOME_ACCESSIBILITY": "1"}

    def spawn(self, *cmd, env=None, **kw) -> subprocess.Popen:
        p = subprocess.Popen(cmd, env=env or self.env, stdin=subprocess.DEVNULL, stdout=kw.pop("stdout", subprocess.DEVNULL),
                             stderr=subprocess.DEVNULL, start_new_session=True, cwd=self.home, **kw)
        self.procs.append(p)
        return p

    def start(self) -> None:
        custom = os.environ.get("BENCH_XSERVER")  # e.g. a Xephyr command line; {n} is the display number
        cmd = custom.format(n=self.n).split() if custom else ["Xvfb", f":{self.n}", "-screen", "0", "1280x800x24", "-nolisten", "tcp"]
        self.spawn(*cmd, env={**self.env, "DISPLAY": os.environ.get("DISPLAY", "")})
        wait(lambda: self.out("xdpyinfo"), 15, "the X server")
        bus = self.spawn("dbus-daemon", "--session", "--print-address", "--nofork", stdout=subprocess.PIPE, text=True)
        self.env["DBUS_SESSION_BUS_ADDRESS"] = bus.stdout.readline().strip()
        self.spawn("/usr/libexec/at-spi-bus-launcher", "--launch-immediately")
        self.spawn("metacity", "--composite")
        wait(lambda: self.out("wmctrl", "-m"), 15, "the window manager")
        self.window("decoy", "Заметки соседа")
        self.out("wmctrl", "-r", "Заметки соседа", "-e", "0,940,560,300,180")

    def out(self, *cmd) -> str:
        r = subprocess.run(cmd, env=self.env, capture_output=True, text=True, timeout=10)
        return r.stdout if r.returncode == 0 else ""

    def windows(self) -> str:
        return self.out("wmctrl", "-l")

    def app(self, *cmd, key="") -> None:
        """Start a program and wait for its window."""
        before = len(self.windows().splitlines())
        p = self.spawn(*cmd)
        if key:
            self.named[key] = p
        wait(lambda: len(self.windows().splitlines()) > before, 30, cmd[0])
        time.sleep(1)

    def log_file(self, title: str) -> Path:
        return self.dir / f"{title}.log"

    def log(self, title: str) -> list[str]:
        p = self.log_file(title)
        return p.read_text().split("\n")[:-1] if p.exists() else []

    def window(self, kind: str, title: str, text: str = "") -> None:
        self.app(SYSTEM_PYTHON, str(HERE / "windows.py"), kind, title, str(self.log_file(title)), text)

    def page(self, variant: str) -> None:
        port = self.dir / "port"
        self.spawn(sys.executable, str(HERE / "page.py"), variant, str(self.dir / "state.json"), str(port))
        wait(lambda: port.exists() and port.read_text(), 10, "the page")
        self.app("google-chrome", f"--user-data-dir={self.dir / 'chrome'}", "--no-first-run", "--no-default-browser-check",
                 "--password-store=basic", "--force-renderer-accessibility", "--disable-features=Translate",
                 "--simulate-outdated-no-au=Tue, 31 Dec 2099 23:59:59 GMT", "--window-position=10,10", "--window-size=1100,720",
                 f"http://127.0.0.1:{port.read_text()}/")
        wait(self.state, 20, "the page in the browser")

    def state(self) -> dict:
        try:
            return json.loads((self.dir / "state.json").read_text())
        except (OSError, ValueError):
            return {}

    def exit_code(self, key: str):
        return self.named[key].poll()

    def close(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            for p in reversed(self.procs):
                try:
                    os.killpg(p.pid, sig)
                except (ProcessLookupError, PermissionError):
                    pass
            time.sleep(0.7)
        for p in self.procs:
            p.wait()
        shutil.rmtree(self.dir, ignore_errors=True)


def wait(ready, timeout: float, what: str) -> None:
    end = time.monotonic() + timeout
    while not ready():
        if time.monotonic() > end:
            raise RuntimeError(f"{what} did not start")
        time.sleep(0.15)


def picture_tokens(message: dict) -> list[int]:
    """Tokens of the pictures in a message with tool results: width * height / 750, the rule of thumb for Claude."""
    from PIL import Image
    content, out = message.get("content"), []
    for part in content if isinstance(content, list) else []:
        for c in part["content"] if isinstance(part.get("content"), list) else []:
            if c.get("type") == "image":
                width, height = Image.open(io.BytesIO(base64.b64decode(c["source"]["data"]))).size
                out.append(round(width * height / 750))
    return out


def ask_model(w: World, prompt: str, model: str, keep: Path | None, root: Path = ROOT) -> dict:
    """Let `claude` do the task with the desktop tools only; its own login, none of your settings."""
    config = w.dir / "mcp.json"
    config.write_text(json.dumps({"mcpServers": {"desktop": {
        "command": sys.executable, "args": ["-m", "desktop_control.server"],
        "env": {**w.env, "PYTHONPATH": str(root), "DESKTOP_BACKEND": "x11", "PYTHONDONTWRITEBYTECODE": "1"}}}}))
    work = w.dir / "work"
    work.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"))}
    cmd = ["claude", "-p", prompt, "--model", model, "--mcp-config", str(config), "--strict-mcp-config", "--allowedTools", "mcp__desktop",
           "--tools", "", "--setting-sources", "", "--append-system-prompt", (root / "skill" / "SKILL.md").read_text(),
           "--no-session-persistence", "--max-turns", "60", "--output-format", "stream-json", "--verbose"]
    t0 = time.monotonic()
    p = subprocess.Popen(cmd, cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    timer = threading.Timer(LIMIT, p.kill)
    timer.start()
    out, err = p.communicate()
    late = not timer.is_alive()
    timer.cancel()
    if keep:
        keep.write_text(out)
    r = {"seconds": round(time.monotonic() - t0, 1), "calls": 0, "tools": Counter(), "answer": "", "model": model, "usd": None,
         "pictures": 0, "picture_tokens": 0, "turns": None, "tokens_in": None, "tokens_out": None, "tokens_new": None, "tokens_written": None, "tokens_cached": None}
    for line in out.splitlines():
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if m.get("type") == "assistant":
            r["model"] = m["message"].get("model", model)
            for c in m["message"]["content"]:
                if c.get("type") == "tool_use" and c["name"].startswith("mcp__desktop__"):
                    r["calls"] += 1
                    r["tools"][c["name"].removeprefix("mcp__desktop__")] += 1
        elif m.get("type") == "user":
            sizes = picture_tokens(m["message"])
            r["pictures"] += len(sizes)
            r["picture_tokens"] += sum(sizes)
        elif m.get("type") == "result":
            r["answer"], r["usd"], r["turns"], u = m.get("result") or "", m.get("total_cost_usd"), m.get("num_turns"), m.get("usage") or {}
            r["tokens_new"], r["tokens_written"], r["tokens_cached"] = (
                u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            r["tokens_in"] = sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            r["tokens_out"] = u.get("output_tokens")
    if late:
        r["trouble"] = f"over {LIMIT} s"
    elif p.returncode:
        r["trouble"] = f"claude ended with {p.returncode}: {(err or r['answer']).strip()[-200:]}"
    return r


def one(task, run: int, display: int, model: str, client: str, keep: Path | None, root: Path = ROOT) -> dict:
    row = {"task": task.name, "group": task.group, "run": run, "date": time.strftime("%Y-%m-%d"), "client": client}
    w = World(display)
    try:
        w.start()
        task.setup(w)
        r = ask_model(w, task.prompt.replace("{docs}", str(w.docs)) + TAIL, model, keep and keep / f"{task.name}-{run}.jsonl", root)
        time.sleep(0.6)  # the page and the windows report a moment later
        w.answer = r["answer"]
        wrong = task.check(w)
        claimed = bool(re.search(r"ГОТОВО\W*$", r["answer"].strip()))
        row |= r | {"ok": not wrong, "wrong": wrong, "claimed": claimed, "false_success": claimed and bool(wrong),
                    "stray": len(w.log("Заметки соседа"))}
        row["answer"] = r["answer"][-300:]
    except Exception as e:  # the stand failed, not the model: kept in the file, not counted, repeated next time
        row |= {"ok": None, "wrong": f"{type(e).__name__}: {e}"}
    finally:
        w.close()
    return row


def report(rows: list[dict]) -> str:
    done = [r for r in rows if r["ok"] is not None]
    if not done:
        return "no runs"
    lines = ["| Task | Done | Median time, s | Median calls | Stray input | False success |", "|---|---|---|---|---|---|"]
    for name in dict.fromkeys(r["task"] for r in done):
        t = [r for r in done if r["task"] == name]
        lines.append(f"| {name} | {sum(r['ok'] for r in t)}/{len(t)} | {statistics.median(r['seconds'] for r in t):.0f} | "
                     f"{statistics.median(r['calls'] for r in t):g} | {sum(r['stray'] for r in t)} | {sum(r['false_success'] for r in t)} |")
    lines.append(f"\n{sum(r['ok'] for r in done)} of {len(done)} done; stray clicks and keys: {sum(r['stray'] for r in done)}; false successes: "
                 f"{sum(r['false_success'] for r in done)}. Models: {', '.join(sorted({r['model'] for r in done}))}; client: "
                 f"{', '.join(sorted({r['client'] for r in done}))}; dates: {', '.join(sorted({r['date'] for r in done}))}.")
    lines += [f"- {r['task']} #{r['run']}: {r['wrong']}" + (f" ({r['trouble']})" if r.get("trouble") else "") for r in done if not r["ok"]]
    broken = len(rows) - len(done)
    return "\n".join(lines + ([f"\nRuns where the stand itself failed (not counted): {broken}"] if broken else []))


def main() -> None:
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--out", type=Path, default=Path("results.jsonl"))
    a.add_argument("--report", type=Path)
    a.add_argument("--runs", type=int, default=5)
    a.add_argument("--tasks", default="")
    a.add_argument("--jobs", type=int, default=2)
    a.add_argument("--model", default="claude-sonnet-5-6")
    a.add_argument("--first-display", type=int, default=90)
    a.add_argument("--keep", type=Path, help="folder for the full logs of the model")
    a.add_argument("--root", type=Path, default=ROOT, help="another checkout: its server and skill are tested")
    o = a.parse_args()

    def read(p):
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []
    if o.report:
        print(report(read(o.report)))
        return
    sys.path.insert(0, str(HERE))
    from tasks import TASKS
    names = [x for x in o.tasks.split(",") if x]
    if bad := set(names) - {t.name for t in TASKS}:
        a.error(f"no such task: {', '.join(sorted(bad))}")
    done = {(r["task"], r["run"]) for r in read(o.out) if r["ok"] is not None}
    todo = [(t, i) for i in range(1, o.runs + 1) for t in TASKS if (not names or t.name in names) and (t.name, i) not in done]
    client = subprocess.run(["claude", "--version"], capture_output=True, text=True).stdout.strip()
    if o.keep:
        o.keep.mkdir(parents=True, exist_ok=True)
    free, lock = list(range(o.first_display, o.first_display + o.jobs)), threading.Lock()

    def work(item):
        with lock:
            n = free.pop()
        try:
            row = one(*item, n, o.model, client, o.keep, o.root.resolve())
        finally:
            with lock:
                free.append(n)
        with lock:
            with o.out.open("a") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
            print({True: "ok  ", False: "FAIL", None: "????"}[row["ok"]], row["task"], row["run"], row.get("seconds"), row.get("calls"),
                  row["wrong"], flush=True)
    with cf.ThreadPoolExecutor(o.jobs) as pool:
        list(pool.map(work, todo))
    print(report(read(o.out)))


if __name__ == "__main__":
    main()
