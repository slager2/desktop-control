"""The command line. Without arguments the program is the MCP server; `stop`, `unlock` and `view` are for the human.
The server is imported only when it is needed: a stop has to be quick."""
from __future__ import annotations

import sys

from . import stop

USAGE = """usage: desktop-control [--read-only]   run the MCP server (stdio); --read-only: it can only look
       desktop-control stop            stop the agent at once, until unlock
       desktop-control unlock          let the agent work again
       desktop-control view            how to watch the agent's own screen (DESKTOP_VIEW); --password prints the password
       desktop-control report LOG      sum up a journal of actions
       desktop-control gnome-extension GNOME only: install the shell extension for windows and the pointer position"""


def read_only(args: list[str], env) -> bool:
    """Whether the server may only look. A value that means neither yes nor no counts as yes."""
    return "--read-only" in args or env.get("DESKTOP_READ_ONLY", "").strip().lower() not in ("", "0", "false", "no", "off")


def command(args: list[str]) -> None:
    """Run a command and exit; return if the server is to start."""
    if args == ["stop"]:
        raise SystemExit(stop.stop_command())
    if args == ["unlock"]:
        raise SystemExit(stop.unlock_command())
    if args[:1] == ["view"]:
        from .view import view_command
        raise SystemExit(view_command(args[1:]))
    if args[:1] == ["report"]:
        from .journal import report
        raise SystemExit(report(args[1:]))
    if args == ["gnome-extension"]:
        from .gnome import install_extension
        raise SystemExit(install_extension())
    if args in (["-h"], ["--help"]):
        print(USAGE)
        raise SystemExit(0)
    if args and args != ["--read-only"]:
        print(f"unknown arguments: {' '.join(args)}\n{USAGE}", file=sys.stderr)
        raise SystemExit(2)


def main() -> None:
    command(sys.argv[1:])
    from .server import main as serve
    serve()


if __name__ == "__main__":
    main()
