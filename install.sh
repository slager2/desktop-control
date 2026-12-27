#!/usr/bin/env bash
# Install desktop-control on Linux (X11 or Wayland) or macOS:
# Python venv, MCP registration in Claude Code, and the skill. Windows: install.ps1.
set -euo pipefail
cd "$(dirname "$0")"
DIR="$(pwd -P)"
OS="$(uname -s)"

# ---- Python >= 3.10 ----
PY=""
for p in python3.13 python3.12 python3.11 python3.10 python3; do
  if command -v "$p" >/dev/null && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
    PY="$p"; break
  fi
done
if [ -z "$PY" ]; then
  echo "Python 3.10+ not found." >&2
  [ "$OS" = Darwin ] && echo "  brew install python@3.12   (or https://www.python.org/downloads/)" >&2
  exit 1
fi

# ---- platform checks and hints (warnings only: doctor at the end has the full picture) ----
VENV_FLAGS=()
if [ "$OS" = Linux ]; then
  # --system-site-packages: pyatspi comes from the distro, not pip
  VENV_FLAGS=(--system-site-packages)
  session="${XDG_SESSION_TYPE:-}"
  [ -z "$session" ] && [ -n "${WAYLAND_DISPLAY:-}" ] && session=wayland
  [ -z "$session" ] && [ -n "${DISPLAY:-}" ] && session=x11
  echo "Linux, session: ${session:-unknown}"

  if [ "$session" = wayland ]; then
    tools=(wl-copy wl-paste gtk-launch xdg-open)
    # COSMIC goes through /dev/uinput directly (checked below); apt's ydotool 0.1.8 is no use there
    if [[ "${XDG_CURRENT_DESKTOP:-}" != *[Cc][Oo][Ss][Mm][Ii][Cc]* ]]; then
      command -v ydotool >/dev/null || command -v wtype >/dev/null || tools+=(ydotool)
    fi
  else
    tools=(xdotool xclip wmctrl xprop xwininfo gtk-launch xdg-open)
  fi
  missing=()
  for t in "${tools[@]}"; do command -v "$t" >/dev/null || missing+=("$t"); done
  "$PY" -c "import pyatspi" 2>/dev/null || /usr/bin/python3 -c "import pyatspi" 2>/dev/null || missing+=(pyatspi)
  "$PY" -c "import venv, ensurepip" 2>/dev/null || missing+=(python3-venv)

  if [ ${#missing[@]} -gt 0 ]; then
    echo "Missing: ${missing[*]}"
    echo "Install the system packages for your distro, then re-run:"
    if [ "$session" = wayland ] && [[ "${XDG_CURRENT_DESKTOP:-}" == *[Cc][Oo][Ss][Mm][Ii][Cc]* ]]; then
      echo "  Pop!_OS/COSMIC: sudo apt install wl-clipboard python3-pyatspi at-spi2-core libgtk-3-bin python3-venv"
      echo "  Optional (DESKTOP_CURSOR=1): sudo apt install python3-gi-cairo gir1.2-gtk-3.0 gir1.2-gtklayershell-0.1"
      echo "  Optional (keyboard; letter shortcuts on a non-US layout need it): sudo apt install wtype"
      echo "  Note: Ubuntu/Pop!_OS 24.04 grim (1.4) and wl-clipboard (2.2) lack ext-capture/ext-data-control; built-in Wayland clients cover both."
      echo "  Note: apt ydotool on 24.04 is legacy 0.1.8 (no ydotoold); direct /dev/uinput or dotool is used instead."
      echo "  Stop/unlock hotkeys: COSMIC Settings -> Keyboard -> Custom Shortcuts ->"
      echo "    $DIR/.venv/bin/desktop-control stop   (e.g. Super+Backspace; Super+Esc locks the screen)"
      echo "    $DIR/.venv/bin/desktop-control unlock (e.g. Super+Shift+U)"
    elif [ "$session" = wayland ]; then
      echo "  Debian/Ubuntu/Mint: sudo apt install grim wtype wl-clipboard ydotool python3-pyatspi at-spi2-core libgtk-3-bin python3-venv   # KDE: also kdotool"
      echo "  Fedora:             sudo dnf install grim wtype wl-clipboard ydotool python3-pyatspi at-spi2-core gtk3"
      echo "  Arch:               sudo pacman -S grim wtype wl-clipboard ydotool python-atspi at-spi2-core gtk3"
      echo "  ydotool needs its daemon and access to /dev/uinput: sudo systemctl enable --now ydotool"
    else
      echo "  Debian/Ubuntu/Mint: sudo apt install xdotool xclip wmctrl x11-utils libgtk-3-bin libxss1 python3-pyatspi at-spi2-core python3-venv"
      echo "  Fedora:             sudo dnf install xdotool xclip wmctrl xprop xwininfo gtk3 libXScrnSaver python3-pyatspi at-spi2-core"
      echo "  Arch:               sudo pacman -S xdotool xclip wmctrl xorg-xprop xorg-xwininfo gtk3 libxss python-atspi at-spi2-core"
    fi
    echo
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
[ -x .venv/bin/python ] || "$PY" -m venv ${VENV_FLAGS[@]+"${VENV_FLAGS[@]}"} .venv
.venv/bin/python -m pip install -q --upgrade pip
.venv/bin/python -m pip install -q -e ".[all]"

# ---- register with Claude Code ----
if command -v claude >/dev/null; then
  claude mcp remove desktop -s user >/dev/null 2>&1 || true
  claude mcp add desktop -s user -- "$DIR/.venv/bin/python" -m desktop_control.server
else
  echo "Claude Code not found; register manually:"
  echo "  claude mcp add desktop -s user -- $DIR/.venv/bin/python -m desktop_control.server"
fi

# ---- skill ----
mkdir -p "$HOME/.claude/skills"
ln -sfn "$DIR/skill" "$HOME/.claude/skills/desktop-control"

echo
.venv/bin/python -c "from desktop_control.server import doctor; print(doctor())" || true
echo
echo "Done. Restart Claude Code; the tools appear as mcp__desktop__*."
