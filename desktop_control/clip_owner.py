"""Own the X11 clipboard and offer several formats at once (HTML together with plain text).

xclip serves one type only: with text/html alone a rich editor takes the table but a plain textarea
silently gets nothing. Two halves live here:

  ClipOwner  the client, used by the X11 backend;
  serve()    the helper process: `python3 -I clip_owner.py` under the system python (GTK 3).

The helper reads one JSON line {"offers": {type: text}} on stdin (never argv: `ps` shows argv), takes
the CLIPBOARD selection and prints "ready", or "error: ...". It exits when another program takes the
clipboard over, or when its stdin closes (the server released it or died). So while the process is
alive, the clipboard is still ours.
"""
from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import time

INSTALL = "sudo apt install python3-gi gir1.2-gtk-3.0"
START_TIMEOUT = 8.0  # s: starting python and GTK takes ~0.3 s, more on a busy machine


class ClipOwnerError(RuntimeError):
    pass


class ClipOwner:
    """Owns the clipboard from the constructor's return until release() or until someone copies."""

    def __init__(self, offers: dict[str, str], python: str, timeout: float = START_TIMEOUT, script: str = ""):
        try:
            self.proc = subprocess.Popen([python, "-I", os.path.abspath(script or __file__)], stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
                                         start_new_session=True, env={**os.environ, "GDK_BACKEND": "x11"})
        except OSError as e:
            raise ClipOwnerError(f"cannot start {python}: {e.strerror or e}")
        try:
            self.proc.stdin.write(json.dumps({"offers": offers}).encode() + b"\n")
            self.proc.stdin.flush()
        except OSError:
            pass  # it died: its last words are read below
        reply = self._line(timeout)
        if reply != "ready":
            self.release()
            raise ClipOwnerError(reply.removeprefix("error: ") or "the clipboard helper did not start")

    def _line(self, timeout: float) -> str:
        fd, buf, end = self.proc.stdout.fileno(), b"", time.monotonic() + timeout
        while b"\n" not in buf:
            left = end - time.monotonic()
            if left <= 0 or not select.select([fd], [], [], left)[0]:
                return "error: the clipboard helper did not answer in time"
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            buf += chunk
        return buf.partition(b"\n")[0].decode(errors="replace").strip()

    def owns(self) -> bool:
        return self.proc.poll() is None

    def release(self) -> None:
        """Stop the helper; if it still owned the clipboard, the clipboard becomes empty."""
        for f in (self.proc.stdin, self.proc.stdout):
            try:
                f.close()
            except OSError:
                pass
        try:
            self.proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=2)


def serve() -> None:
    try:
        import gi
        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        from gi.repository import Gdk, GLib, Gtk
    except (ImportError, ValueError) as e:
        print(f"error: no GTK 3 for {sys.executable} ({' '.join(str(e).split())})", flush=True)
        return
    ok = Gtk.init_check(None)
    if not (ok[0] if isinstance(ok, tuple) else ok):
        print("error: GTK cannot open the display", flush=True)
        return
    offers = json.loads(sys.stdin.buffer.readline())["offers"]
    names = list(offers)
    widget = Gtk.Invisible()
    for i, name in enumerate(names):
        Gtk.selection_add_target(widget, Gdk.SELECTION_CLIPBOARD, Gdk.Atom.intern(name, False), i)
    widget.connect("selection-get", lambda w, data, info, t: data.set(data.get_target(), 8, offers[names[info]].encode()))
    widget.connect("selection-clear-event", lambda *a: Gtk.main_quit())
    # nothing more is ever sent: readable stdin means it was closed
    GLib.io_add_watch(0, GLib.PRIORITY_DEFAULT, GLib.IOCondition.IN | GLib.IOCondition.HUP | GLib.IOCondition.ERR,
                      lambda *a: Gtk.main_quit())
    if not Gtk.selection_owner_set(widget, Gdk.SELECTION_CLIPBOARD, 0):
        print("error: could not take the clipboard", flush=True)
        return
    Gdk.flush()
    print("ready", flush=True)
    Gtk.main()


if __name__ == "__main__":
    serve()
