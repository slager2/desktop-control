#!/bin/bash
# Inside the container: a headless GNOME Shell on its own buses, then the command given as arguments.
#   MONITORS    "1366x768" (default), or several: "1366x768 1024x768"
#   EXTENSION   1: with our shell extension
#   FRACTIONAL  1: with fractional scaling switched on
set -eu
export XDG_RUNTIME_DIR=/run/user/1000 XDG_SESSION_TYPE=wayland XDG_CURRENT_DESKTOP=GNOME XDG_SESSION_CLASS=user
export LIBGL_ALWAYS_SOFTWARE=1 GTK_A11Y=atspi NO_AT_BRIDGE=0 XDG_DATA_DIRS=/usr/local/share:/usr/share
if [ -z "${DC_INNER:-}" ]; then
  export DC_INNER=1
  exec dbus-run-session -- "$0" "$@" 2> >(grep -v "^dbus-daemon\|^SpiRegistry" >&2)
fi
# the shell will not start without a system bus; an empty one of our own is enough
export DBUS_SYSTEM_BUS_ADDRESS=unix:path=/tmp/system-bus
dbus-daemon --session --address="$DBUS_SYSTEM_BUS_ADDRESS" --fork --nopidfile 2>/dev/null
LOG=${LOG:-/tmp/gnome-shell.log}
gsettings set org.gnome.desktop.interface toolkit-accessibility true
gsettings set org.gnome.desktop.interface enable-animations false
gsettings set org.gnome.desktop.interface cursor-blink false
gsettings set org.gnome.desktop.interface enable-hot-corners false
gsettings set org.gnome.shell welcome-dialog-last-shown-version 999
gsettings set org.gnome.desktop.session idle-delay 0
gsettings set org.gnome.desktop.input-sources sources "${SOURCES:-[('xkb', 'us'), ('xkb', 'ru')]}"
[ -z "${FRACTIONAL:-}" ] || gsettings set org.gnome.mutter experimental-features "['scale-monitor-framebuffer']"
[ -z "${EXTENSION:-}" ] || PYTHONPATH=/src /venv/bin/python -m desktop_control.cli gnome-extension
pipewire > /tmp/pipewire.log 2>&1 &
wireplumber > /tmp/wireplumber.log 2>&1 &
args=()
for m in ${MONITORS:-1366x768}; do args+=(--virtual-monitor "$m"); done
gnome-shell --headless --wayland --no-x11 --wayland-display wayland-dc "${args[@]}" > "$LOG" 2>&1 &
shell=$!
prop() { gdbus call --session --dest org.gnome.Shell --object-path /org/gnome/Shell --method "org.freedesktop.DBus.Properties.$1" \
  org.gnome.Shell OverviewActive "${@:2}" 2>/dev/null || true; }
# The shell opens the overview once it is up, and clicks would go there: close it, but only after the start is over,
# or it comes back.
closed=0
for _ in $(seq 300); do
  kill -0 $shell 2>/dev/null || { echo "gnome-shell died"; head -60 "$LOG"; exit 1; }
  grep -q "GNOME Shell started" "$LOG" || { sleep 0.2; continue; }
  case "$(prop Get)" in
    *true*) opened=1 closed=0; prop Set "<false>" > /dev/null ;;
    *false*) [ -z "${opened:-}" ] || closed=$((closed + 1)) ;;
  esac
  [ $closed -lt 5 ] || break
  sleep 0.2
done
[ $closed -ge 5 ] || { echo "gnome-shell did not get ready"; head -60 "$LOG"; exit 1; }
export WAYLAND_DISPLAY=wayland-dc
unset DISPLAY
rc=0
"$@" || rc=$?
[ $rc = 0 ] || [ -z "${SHOW_LOG:-}" ] || tail -40 "$LOG"
exit $rc
