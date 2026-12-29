#!/usr/bin/env bash
# Install desktop-control in a clean container the way a stranger with a server does, and let an MCP client work there:
#
#   scripts/clean_install.sh [IMAGE] [--browser PACKAGE]      IMAGE: ubuntu:24.04, debian:13, fedora:43...
#
# Nothing is prepared but a normal user. The scripts are run as they are, and the package command THEY print is what gets
# installed, so a package that is missing from their list fails here. First the plugin's way as that user, then install.sh as
# root; after each, scripts/server_check.py drives a program on the hidden screen. Needs Docker, about 5 minutes and 1.5 GB of disk.
# More arguments for `docker run`: DOCKER_ARGS="-v cache:/root/.cache".
set -euo pipefail
cd "$(dirname "$0")/.."

image=ubuntu:24.04; browser=""
while [ $# -gt 0 ]; do
  case "$1" in
    --browser) browser="$2"; shift 2 ;;
    -*) echo "unknown argument $1" >&2; exit 2 ;;
    *) image="$1"; shift ;;
  esac
done

# --init: something has to collect the dead processes, as on a real server
box="$(docker run -d --init --memory 1500m ${DOCKER_ARGS:-} "$image" sleep infinity)"
trap 'docker rm -f "$box" >/dev/null' EXIT
as() { local who="$1"; shift; docker exec -u "$who" -e HOME="$(home "$who")" -w "$(home "$who")" "$box" "$@"; }
home() { [ "$1" = root ] && echo /root || echo "/home/$1"; }
step() { printf '\n=== %s (%s s)\n' "$1" "$SECONDS"; }

# setup WHO COMMAND...: run it; as long as it asks for system packages, install exactly those and run it again
setup() {
  local who="$1" out line round; shift
  for round in 1 2 3; do
    out="$(as "$who" "$@" 2>&1)" && ok=1 || ok=0
    printf '%s\n' "$out"
    line="$(grep -m1 -E "^  (su -c '|sudo |apt |dnf |pacman )" <<< "$out" || true)"
    [ -n "$line" ] || break
    step "round $round, as printed:$line"
    line="${line//sudo /}"; line="${line#"${line%%[! ]*}"}"
    if [[ "$line" == "su -c '"* ]]; then line="${line#su -c \'}"; line="${line%\'}"; fi
    as root sh -c "$line" > /tmp/clean-install.log 2>&1 || { tail -20 /tmp/clean-install.log; exit 1; }
  done
  [ "$ok" = 1 ] && [ -z "$line" ] || { echo "FAILED: $* did not succeed" >&2; exit 1; }
}

step "$image"
docker exec "$box" sh -c 'useradd -m agent && mkdir -p /home/agent/plugin /root/desktop-control'
git ls-files -z --cached --others --exclude-standard | tar --null -T - -cf - | docker exec -i "$box" sh -c '
  cat > /tmp/src.tar; for d in /home/agent/plugin /root/desktop-control; do tar xf /tmp/src.tar -C "$d" --no-same-owner; done; chown -R agent /home/agent'

step "the plugin, as a normal user"
setup agent bash plugin/scripts/plugin.sh setup /home/agent/data --screen hidden
[ -z "$browser" ] || { step "$browser"; as root sh -c "(apt install -y $browser || dnf install -y $browser || pacman -S --noconfirm $browser)" 2>&1 | tail -1; }
step "an MCP client"
check=()
[ -z "$browser" ] || check=(--browser "$browser")
as agent data/venv/bin/python plugin/scripts/server_check.py ${check[@]+"${check[@]}"} -- bash plugin/scripts/plugin.sh serve /home/agent/data

step "install.sh, as root"
setup root desktop-control/install.sh --screen hidden
step "an MCP client"
as root desktop-control/.venv/bin/python desktop-control/scripts/server_check.py -- desktop-control/.venv/bin/python -m desktop_control.server

step "done: $image"
