#!/usr/bin/env bash
# The Claude Code plugin: `setup DATA [--screen hidden|window|mine]` puts the Python packages into DATA and remembers where the
# agent works, `serve DATA` runs the MCP server from there (a DESKTOP_SCREEN in the environment wins over what is remembered),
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
screen() {
  local kept; kept="$(cat "$data/screen" 2>/dev/null || true)"
  if [ -z "${DESKTOP_SCREEN:-}" ] && [ -n "$kept" ]; then export DESKTOP_SCREEN="$kept"; fi
}
# The plugin's code, not the copy in the venv, and never a module of the folder Claude Code was started in.
start() { exec "$py" -c 'import sys; sys.path[0] = sys.argv.pop(1); from desktop_control.cli import main; main()' "$root" "$@"; }

case "$mode" in
  setup)
    want_screen="${1:-}"
    if [ "$want_screen" = --screen ]; then
      case "${2:-}" in
        hidden|window|mine) ;;
        *) echo "--screen must be hidden, window or mine" >&2; exit 2 ;;
      esac
      mkdir -p "$data"
      if [ "$2" = mine ]; then rm -f "$data/screen"; else printf '%s' "$2" > "$data/screen"; fi
    elif [ -n "$want_screen" ]; then
      echo "unknown argument $want_screen" >&2; exit 2
    fi
    screen
    . "$root/scripts/venv.sh"
    if ! ready; then
      find_python
      [ "$(uname -s)" != Linux ] || "$PY" -I "$root/desktop_control/deps.py" || true
      mkdir -p "$data"
      rm -f "$data/installed"
      make_venv "$data/venv"
      "$py" -m pip install -q --disable-pip-version-check "$root[all]"
      printf '%s' "$want" > "$data/installed"
    fi
    "$py" -c 'import sys; sys.path[0] = sys.argv[1]; from desktop_control.server import doctor; print(doctor())' "$root"
    ;;
  serve)
    ready || { echo "desktop-control is not set up yet: run /desktop-control:setup, then reconnect it in /mcp" >&2; exit 1; }
    screen
    start "$@"
    ;;
  run)
    ready || { echo "desktop-control is not set up yet: run /desktop-control:setup" >&2; exit 1; }
    start "$@"
    ;;
  *) echo "unknown mode $mode" >&2; exit 2 ;;
esac
