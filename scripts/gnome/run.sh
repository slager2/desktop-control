#!/bin/bash
# The live GNOME tests in a container: a headless GNOME Shell with software rendering, nothing of yours is touched.
#   scripts/gnome/run.sh                          GNOME 46 (Ubuntu 24.04)
#   BASE=ubuntu:26.04 scripts/gnome/run.sh        another release
#   MONITORS="1366x768 1024x768" scripts/gnome/run.sh -k monitors
#   CMD="bash" scripts/gnome/run.sh               any command instead of the tests
set -eu
here=$(cd "$(dirname "$0")" && pwd)
base=${BASE:-ubuntu:24.04}
image=${IMAGE:-dc-gnome:${base##*:}}
docker image inspect "$image" > /dev/null 2>&1 ||
  docker build --build-arg BASE="$base" --build-arg MIRROR="${MIRROR:-}" -t "$image" "$here"
name=dc-gnome-live-$$
trap 'docker rm -f "$name" > /dev/null 2>&1 || true' EXIT
if [ -n "${CMD:-}" ]; then cmd=(bash -c "$CMD"); else
  cmd=(/venv/bin/python -m pytest -p no:cacheprovider -rs --timeout=60 -m "live and wayland" tests/test_gnome_live.py "$@"); fi
docker run --rm --name "$name" --memory 1500m --shm-size 256m -v "$here/../..:/src:ro" -e DESKTOP_LIVE=1 -e PYTHONDONTWRITEBYTECODE=1 \
  -e MONITORS -e SOURCES -e EXTENSION -e SHOW_LOG "$image" /src/scripts/gnome/session.sh "${cmd[@]}"
