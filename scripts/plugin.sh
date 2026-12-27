#!/usr/bin/env bash
# The Claude Code plugin: `setup DATA` puts the Python packages into DATA, `serve DATA` runs the MCP server from there,
# `run DATA ...` any other desktop-control command. DATA is the plugin's own folder, it survives updates.
# serve never installs: that takes longer than Claude Code waits for a server.
set -euo pipefail

mode="${1:-}"; data="${2:-}"
[ -n "$data" ] || { echo "usage: plugin.sh setup|serve|run DATA_DIR [ARGS]" >&2; exit 2; }
shift 2
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
py="$data/venv/bin/python"
want="$(cksum < "$root/pyproject.toml")"  # the packages it asks for may change with an update

ready() { [ -x "$py" ] && [ "$(cat "$data/installed" 2>/dev/null)" = "$want" ]; }
# The plugin's code, not the copy in the venv, and never a module of the folder Claude Code was started in.
start() { exec "$py" -c 'import sys; sys.path[0] = sys.argv.pop(1); from desktop_control.cli import main; main()' "$root" "$@"; }

case "$mode" in
  setup)
    if ! ready; then
      sys=""
      for p in python3 python3.13 python3.12 python3.11 python3.10; do
        if command -v "$p" >/dev/null && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then sys="$p"; break; fi
      done
      [ -n "$sys" ] || { echo "Python 3.10 or newer is needed" >&2; exit 1; }
      mkdir -p "$data"
      rm -f "$data/installed"
      [ -x "$py" ] || "$sys" -m venv "$data/venv" || { echo "venv failed: sudo apt install python3-venv" >&2; exit 1; }
      "$py" -m pip install -q --disable-pip-version-check "$root[all]"
      printf '%s' "$want" > "$data/installed"
    fi
    "$py" -c 'import sys; sys.path[0] = sys.argv[1]; from desktop_control.server import doctor; print(doctor())' "$root"
    ;;
  serve)
    ready || { echo "desktop-control is not set up yet: run /desktop-control:setup, then reconnect it in /mcp" >&2; exit 1; }
    start "$@"
    ;;
  run)
    ready || { echo "desktop-control is not set up yet: run /desktop-control:setup" >&2; exit 1; }
    start "$@"
    ;;
  *) echo "unknown mode $mode" >&2; exit 2 ;;
esac
