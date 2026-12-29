# Sourced by install.sh and plugin.sh: find a Python and make a venv.

# Sets PY to a Python 3.10 or newer, or says how to get one. Without Python deps.py cannot run, so these two packages are named here.
find_python() {
  local p as=""
  for p in python3 python3.13 python3.12 python3.11 python3.10; do
    if command -v "$p" >/dev/null && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then PY="$p"; return; fi
  done
  echo "Python 3.10 or newer is needed." >&2
  [ "$(id -u)" = 0 ] || as="sudo "
  if [ "$(uname -s)" = Darwin ]; then echo "  brew install python@3.12   (or https://www.python.org/downloads/)" >&2
  elif command -v apt >/dev/null; then echo "  ${as}apt update && ${as}apt install -y python3 python3-venv" >&2
  elif command -v dnf >/dev/null; then echo "  ${as}dnf install -y python3" >&2
  elif command -v pacman >/dev/null; then echo "  ${as}pacman -Syu --needed python" >&2
  fi
  exit 1
}

# make_venv FOLDER [FLAGS]: a venv with pip in it. One that was left half-made (Debian without python3-venv) is made again.
make_venv() {
  "$1/bin/python" -m pip --version >/dev/null 2>&1 && return
  "$PY" -c 'import ensurepip, venv' 2>/dev/null || { echo "Not installed yet: run the command above, then this again." >&2; exit 1; }
  "$PY" -m venv --clear "${@:2}" "$1"
}
