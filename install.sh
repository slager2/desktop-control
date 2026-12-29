#!/usr/bin/env bash
# Install desktop-control on Linux (X11 or Wayland) or macOS:
# Python venv, MCP registration in Claude Code, and the skill. Windows: install.ps1.
#
#   ./install.sh [--screen hidden|window|mine]
#
# Where the agent works (Linux): hidden, a screen of its own that nobody sees, also on a server without a monitor; window, the
# same in a window you can watch; mine, your own screen. Without --screen: the one chosen before, at first your own.
set -euo pipefail
cd "$(dirname "$0")"
DIR="$(pwd -P)"
OS="$(uname -s)"

SCREEN=""
while [ $# -gt 0 ]; do
  case "$1" in
    --screen) SCREEN="${2:-none}"; shift; [ $# -eq 0 ] || shift ;;
    --screen=*) SCREEN="${1#*=}"; shift ;;
    *) echo "unknown argument $1; usage: install.sh [--screen hidden|window|mine]" >&2; exit 2 ;;
  esac
done
case "$SCREEN" in
  ""|mine) ;;
  hidden|window) [ "$OS" = Linux ] || { echo "--screen $SCREEN works on Linux only" >&2; exit 2; } ;;
  *) echo "--screen must be hidden, window or mine, not \"$SCREEN\"" >&2; exit 2 ;;
esac

. "$DIR/scripts/venv.sh"
find_python

# ---- settings of the server that is registered already: an update must not lose them ----
ENV_FLAGS=()
if command -v claude >/dev/null; then
  old="$(claude mcp get desktop 2>/dev/null || true)"
  if [[ "$old" == *"Scope: User config"* ]]; then
    while IFS= read -r line; do
      [[ "$line" =~ ^\ \ \ \ ([A-Za-z_][A-Za-z0-9_]*=.*)$ ]] || continue
      if [[ "${BASH_REMATCH[1]}" == DESKTOP_SCREEN=* ]]; then
        [ -n "$SCREEN" ] || SCREEN="${BASH_REMATCH[1]#*=}"
      else
        ENV_FLAGS+=(-e "${BASH_REMATCH[1]}")
      fi
    done <<< "$old"
  fi
fi
case "$SCREEN" in
  ""|mine) unset DESKTOP_SCREEN ;;
  *) export DESKTOP_SCREEN="$SCREEN"; ENV_FLAGS+=(-e "DESKTOP_SCREEN=$SCREEN") ;;
esac

# ---- platform checks and hints (warnings only: doctor at the end has the full picture) ----
VENV_FLAGS=()
if [ "$OS" = Linux ]; then
  # --system-site-packages: pyatspi comes from the distro, not pip
  VENV_FLAGS=(--system-site-packages)
  session="${XDG_SESSION_TYPE:-}"
  [ -z "$session" ] && [ -n "${WAYLAND_DISPLAY:-}" ] && session=wayland
  [ -z "$session" ] && [ -n "${DISPLAY:-}" ] && session=x11
  echo "Linux, session: ${session:-none}${SCREEN:+, screen for the agent: $SCREEN}"

  "$PY" -I "$DIR/desktop_control/deps.py" ${SCREEN:+"$SCREEN"} || true  # what is missing, and one command for all of it
  if [ -n "${DESKTOP_SCREEN:-}" ]; then
    session="$SCREEN"  # nothing below is about a screen of the agent's own
  elif [ "$session" = wayland ] && [[ "${XDG_CURRENT_DESKTOP:-}" == *[Cc][Oo][Ss][Mm][Ii][Cc]* ]] && ! command -v wl-copy >/dev/null; then
    echo "  Optional (DESKTOP_CURSOR=1): sudo apt install python3-gi-cairo gir1.2-gtk-3.0 gir1.2-gtklayershell-0.1"
    echo "  Optional (keyboard; letter shortcuts on a non-US layout need it): sudo apt install wtype"
    echo "  Note: Ubuntu/Pop!_OS 24.04 grim (1.4) and wl-clipboard (2.2) lack ext-capture/ext-data-control; built-in Wayland clients cover both."
    echo "  Note: apt ydotool on 24.04 is legacy 0.1.8 (no ydotoold); direct /dev/uinput or dotool is used instead."
    echo "  Stop/unlock hotkeys: COSMIC Settings -> Keyboard -> Custom Shortcuts ->"
    echo "    $DIR/.venv/bin/desktop-control stop   (e.g. Super+Backspace; Super+Esc locks the screen)"
    echo "    $DIR/.venv/bin/desktop-control unlock (e.g. Super+Shift+U)"
    echo
  elif [ "$session" = wayland ] && command -v ydotool >/dev/null; then
    echo "  ydotool needs its daemon and access to /dev/uinput: sudo systemctl enable --now ydotool"
  fi

  if [ "$session" = wayland ] && [[ "${XDG_CURRENT_DESKTOP:-}" == *[Cc][Oo][Ss][Mm][Ii][Cc]* ]] && [ ! -w /dev/uinput ]; then
    echo "/dev/uinput is not writable: the mouse will not work, and the keyboard only through wtype."
    command -v wtype >/dev/null || echo "  Keyboard: sudo apt install wtype"
    echo "  To give the user logged in at this machine access to /dev/uinput (and to no other input device), run:"
    cat <<'EOF'
    echo 'KERNEL=="uinput", SUBSYSTEM=="misc", TAG+="uaccess", OPTIONS+="static_node=uinput"' | sudo tee /etc/udev/rules.d/60-desktop-control-uinput.rules
    echo uinput | sudo tee /etc/modules-load.d/desktop-control-uinput.conf
    sudo modprobe uinput
    sudo udevadm control --reload
    sudo udevadm trigger --name-match=uinput
EOF
    echo "  After that any program you run can create input devices, that is, press keys and move the mouse."
    echo
  fi
elif [ "$OS" = Darwin ]; then
  echo "macOS. After installing, grant permissions in System Settings > Privacy & Security:"
  echo "  - Screen Recording: the app that runs Claude Code (Terminal, iTerm, VS Code...)"
  echo "  - Accessibility:    the same app (needed for mouse, keyboard and UI elements)"
  echo "  Restart that app after granting. doctor below tells you what is still missing."
  echo
else
  echo "Unsupported OS: $OS (on Windows run install.ps1)" >&2
  exit 1
fi

# ---- venv + package ----
make_venv .venv ${VENV_FLAGS[@]+"${VENV_FLAGS[@]}"}
.venv/bin/python -m pip install -q --upgrade pip
.venv/bin/python -m pip install -q -e ".[all]"

# ---- register with Claude Code ----
if command -v claude >/dev/null; then
  claude mcp remove desktop -s user >/dev/null 2>&1 || true
  claude mcp add desktop -s user ${ENV_FLAGS[@]+"${ENV_FLAGS[@]}"} -- "$DIR/.venv/bin/python" -m desktop_control.server
else
  echo "Claude Code not found; register manually:"
  echo "  claude mcp add desktop -s user ${ENV_FLAGS[*]+${ENV_FLAGS[*]} }-- $DIR/.venv/bin/python -m desktop_control.server"
fi

# ---- skill ----
mkdir -p "$HOME/.claude/skills"
ln -sfn "$DIR/skill" "$HOME/.claude/skills/desktop-control"

echo
.venv/bin/python -c "from desktop_control.server import doctor; print(doctor())" || true
echo
echo "Done. Restart Claude Code; the tools appear as mcp__desktop__*."
