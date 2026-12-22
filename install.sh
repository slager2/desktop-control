#!/usr/bin/env bash
# Install desktop-control: Python venv, MCP registration in Claude Code, and the skill.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
DIR="$PWD"

if [ "${XDG_SESSION_TYPE:-x11}" = "wayland" ]; then
  echo "Wayland session detected: desktop-control needs X11 (xdotool, XTEST)." >&2
  exit 1
fi

missing=()
for t in xdotool xclip wmctrl xprop xwininfo gtk-launch; do
  command -v "$t" >/dev/null || missing+=("$t")
done
/usr/bin/python3 -c "import pyatspi" 2>/dev/null || missing+=("python3-pyatspi")
if [ ${#missing[@]} -gt 0 ]; then
  echo "Missing: ${missing[*]}"
  echo "Debian/Ubuntu/Mint: sudo apt install xdotool xclip wmctrl x11-utils libgtk-3-bin python3-pyatspi python3-venv"
  exit 1
fi

# --system-site-packages: pyatspi comes from the distro, not pip
[ -d .venv ] || python3 -m venv --system-site-packages .venv
.venv/bin/pip install -q -r requirements.txt

if command -v claude >/dev/null; then
  claude mcp remove desktop -s user >/dev/null 2>&1 || true
  claude mcp add desktop -s user -- "$DIR/.venv/bin/python" "$DIR/server.py"
else
  echo "Claude Code not found; register manually:"
  echo "  claude mcp add desktop -s user -- $DIR/.venv/bin/python $DIR/server.py"
fi

mkdir -p ~/.claude/skills
ln -sfn "$DIR/skill" ~/.claude/skills/desktop-control

echo
.venv/bin/python -c "import server; print(server.doctor())"
echo
echo "Done. Restart Claude Code; the tools appear as mcp__desktop__*."
