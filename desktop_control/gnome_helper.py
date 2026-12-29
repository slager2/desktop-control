"""Keeps one GNOME remote-control session for the server. Run by the system python (gi), not the venv:

    python3 -I gnome_helper.py        JSON lines on stdin, JSON lines on stdout; EOF on stdin ends it

It talks to Mutter directly (session bus, no portal and so no dialog): org.gnome.Mutter.RemoteDesktop for input
and the clipboard, org.gnome.Mutter.ScreenCast for the pictures (PipeWire through GStreamer's pipewiresrc),
DisplayConfig for the monitors, IdleMonitor for the human. The session starts with the first request that needs
it and lives as long as this process; GNOME shows its screen-sharing mark in the panel meanwhile.

A request is {"id": n, "op": name, ...}; the reply {"id": n, "ok": true, ...} or {"id": n, "error": text}. "bytes": n in
a request or a reply says that n raw bytes follow the line.

Requests run in a thread of their own, one at a time; D-Bus signals arrive in the main loop.
"""
import json
import os
import sys
import threading
import time

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

RD, SC = "org.gnome.Mutter.RemoteDesktop", "org.gnome.Mutter.ScreenCast"
MAX_CLIP = 64 * 1024 * 1024  # all types of a saved clipboard together
QUIET = 10.0  # s without a picture after which the stream is paused: Mutter then copies no frames for us
FIRST_FRAME = 5.0
CONFIRM = 0.5  # s in which GNOME must notice our input


class Refused(Exception):
    pass


def v(sig, value):
    return GLib.Variant(sig, value)


def geometry(state):
    """GetCurrentState -> [{"connector", "left", "top", "width", "height", "scale", "pw", "ph"}], primary first.
    left/top/width/height are in the desktop's own pixels, pw x ph is the picture of that monitor."""
    _, monitors, logical, props = state
    logical_pixels = props.get("layout-mode", 1) == 1  # 2: the desktop is counted in physical pixels
    sizes = {}
    for (connector, *_), modes, _ in monitors:
        for mode in modes:
            if mode[6].get("is-current"):
                sizes[connector] = (mode[1], mode[2])
    out = []
    for x, y, scale, transform, primary, specs, _ in logical:
        connector = specs[0][0]
        if connector not in sizes:
            raise Refused("GNOME did not say which mode %s is in" % connector)
        w, h = sizes[connector]
        if transform % 2:
            w, h = h, w
        div = scale if logical_pixels else 1
        out.append({"connector": connector, "left": x, "top": y, "width": round(w / div), "height": round(h / div),
                    "scale": div, "ui_scale": scale, "pw": w, "ph": h, "primary": bool(primary)})
    return sorted(out, key=lambda m: (not m["primary"], m["left"], m["top"]))



class Helper:
    def __init__(self, bus):
        self.bus = bus
        self.cond = threading.Condition()
        self.session = self.cast = ""
        self.streams = {}  # connector: {"path", "node", "mon", "pipe", "sink", "sample"}
        self.key = None  # the monitors the session was made for
        self.closed = self.moved = False
        self.subs = []
        self.last_grab = 0.0
        self.down = []  # what we hold, to let go of it
        self.clip_on = False
        self.offer, self.clip_types, self.clip_ours, self.clip_turn = {}, [], False, 0
        self.reads = []  # (time, type) somebody read of what we offer

    # ---- D-Bus ----
    def call(self, dest, path, iface, method, args=None, timeout=5000):
        try:
            r = self.bus.call_sync(dest, path, iface, method, args, None, 0, timeout, None)
        except GLib.Error as e:
            Gio.DBusError.strip_remote_error(e)
            raise Refused("%s: %s" % (method, e.message))
        return r.unpack() if r is not None else ()

    def rd(self, method, args=None):
        return self.call(RD, self.session, RD + ".Session", method, args)

    def on(self, dest, path, iface, signal, fn):
        def run(conn, sender, obj, ifc, sig, params, *a):
            fn(*params.unpack())
        self.subs.append(self.bus.signal_subscribe(dest, iface, signal, path, None, 0, run))

    def monitors(self):
        return geometry(self.call("org.gnome.Mutter.DisplayConfig", "/org/gnome/Mutter/DisplayConfig",
                                  "org.gnome.Mutter.DisplayConfig", "GetCurrentState"))

    def idle(self):
        return self.call("org.gnome.Mutter.IdleMonitor", "/org/gnome/Mutter/IdleMonitor/Core",
                         "org.gnome.Mutter.IdleMonitor", "GetIdletime")[0]

    # ---- the session ----
    def ensure(self):
        """A running session that fits the monitors as they are now; returns those monitors."""
        if self.closed:
            self.closed = False
            self.drop()
            raise Refused("GNOME ended the remote-control session: the human may have pressed Stop in the panel or locked "
                          "the screen. Nothing was done; ask them before going on, the next call starts a new one")
        mons = self.monitors()
        if not mons:
            raise Refused("GNOME has no monitor switched on")
        if self.session and self.key != mons:
            self.drop()  # a monitor came, went or changed: positions would be wrong
        if not self.session:
            try:
                self.start(mons)
            except Exception:
                self.drop()
                raise
        return mons

    def start(self, mons):
        self.session = self.call(RD, "/org/gnome/Mutter/RemoteDesktop", RD, "CreateSession")[0]
        self.on(RD, self.session, RD + ".Session", "Closed", self.on_closed)
        self.on(RD, self.session, RD + ".Session", "SelectionOwnerChanged", self.on_owner)
        self.on(RD, self.session, RD + ".Session", "SelectionTransfer", self.on_transfer)
        sid = self.call(RD, self.session, "org.freedesktop.DBus.Properties", "Get",
                        v("(ss)", (RD + ".Session", "SessionId")))[0]
        self.cast = self.call(SC, "/org/gnome/Mutter/ScreenCast", SC, "CreateSession",
                              v("(a{sv})", ({"remote-desktop-session-id": v("s", sid)},)))[0]
        for m in mons:
            path = self.call(SC, self.cast, SC + ".Session", "RecordMonitor",
                             v("(sa{sv})", (m["connector"], {"cursor-mode": v("u", 0)})))[0]
            st = self.streams[m["connector"]] = {"path": path, "node": None, "mon": m, "pipe": None, "sample": None}
            self.on(SC, path, SC + ".Stream", "PipeWireStreamAdded", lambda node, st=st: self.on_node(st, node))
        self.rd("Start")
        with self.cond:
            if not self.cond.wait_for(lambda: self.closed or all(s["node"] is not None for s in self.streams.values()), 5):
                raise Refused("GNOME started no picture stream (is PipeWire running?)")
        for s in self.streams.values():
            p, m = self.call(SC, s["path"], "org.freedesktop.DBus.Properties", "Get",
                             v("(ss)", (SC + ".Stream", "Parameters")))[0], s["mon"]
            if tuple(p.get("position", ())) != (m["left"], m["top"]) or tuple(p.get("size", ())) != (m["width"], m["height"]):
                raise Refused("GNOME places %s at %s, size %s, in one interface and at (%s, %s), size (%s, %s), in another: "
                              "positions cannot be trusted" % (m["connector"], p.get("position"), p.get("size"), m["left"],
                                                               m["top"], m["width"], m["height"]))
        self.key = mons

    def drop(self):
        for s in self.streams.values():
            if s["pipe"] is not None:
                s["pipe"].set_state(self.gst().State.NULL)
        for i in self.subs:
            self.bus.signal_unsubscribe(i)
        if self.session:
            try:
                self.rd("Stop")
            except Refused:
                pass
        self.session = self.cast = ""
        self.streams, self.subs, self.key, self.down, self.clip_on = {}, [], None, [], False
        self.moved = False
        self.offer, self.clip_types, self.clip_ours = {}, [], False

    def on_closed(self, *a):
        with self.cond:
            self.closed = True
            self.cond.notify_all()

    def on_node(self, st, node):
        with self.cond:
            st["node"] = node
            self.cond.notify_all()

    # ---- pictures ----
    _gst = None

    def gst(self):
        if self._gst is None:
            try:
                gi.require_version("Gst", "1.0")
                from gi.repository import Gst
            except (ImportError, ValueError):
                raise Refused("pictures need GStreamer for the system python (gir1.2-gstreamer-1.0)")
            Gst.init(None)
            if not Gst.ElementFactory.find("pipewiresrc") or not Gst.ElementFactory.find("appsink"):
                raise Refused("pictures need the GStreamer plugins pipewiresrc (gstreamer1.0-pipewire) and appsink "
                              "(gstreamer1.0-plugins-base)")
            Helper._gst = Gst
        return self._gst

    def frame(self, st):
        """The newest picture of a monitor. Mutter sends one when something changed, so the last one is what is
        on the screen now, unless the stream was paused: then only one made after the restart counts."""
        Gst = self.gst()
        if st["pipe"] is None:
            # Mutter drops a frame when it has no free buffer, and we keep one: without these two settings
            # half of the pictures on GNOME 46 were one change behind
            st["pipe"] = Gst.parse_launch("pipewiresrc path=%d min-buffers=4 always-copy=true ! video/x-raw,format=BGRx ! appsink name=s "
                                          "max-buffers=1 drop=true sync=false" % st["node"])
            st["sink"] = st["pipe"].get_by_name("s")
        if not st.get("playing"):
            st["sample"] = None
            st["pipe"].set_state(Gst.State.PLAYING)
            st["playing"] = True
        s = st["sink"].emit("try-pull-sample", 0 if st["sample"] else int(FIRST_FRAME * Gst.SECOND))
        if s is not None:
            st["sample"] = s
        msg = st["pipe"].get_bus().pop_filtered(Gst.MessageType.ERROR)
        if msg is not None or st["sample"] is None:
            why = msg.parse_error()[0].message if msg is not None else "no picture came within %g s" % FIRST_FRAME
            st["pipe"].set_state(Gst.State.NULL)
            st["pipe"], st["sample"], st["playing"] = None, None, False
            raise Refused("the picture stream of %s failed: %s" % (st["mon"]["connector"], why))
        info = st["sample"].get_caps().get_structure(0)
        size = info.get_int("width")[1], info.get_int("height")[1]
        if size != (st["mon"]["pw"], st["mon"]["ph"]):
            raise Refused("the picture of %s is %dx%d, expected %dx%d" % (
                st["mon"]["connector"], *size, st["mon"]["pw"], st["mon"]["ph"]))
        return st["sample"].get_buffer()

    def quiet(self):
        """Called while no request comes: stop the copying of frames nobody looks at."""
        if time.monotonic() - self.last_grab > QUIET:
            for s in self.streams.values():
                if s.get("playing"):
                    s["pipe"].set_state(self.gst().State.NULL)
                    s["pipe"], s["playing"], s["sample"] = None, False, None

    def op_grab(self, r):
        """Pieces of the asked rectangle, one per monitor: [{"box": in desktop pixels, "src": the same in pixels of
        the piece (with fractions), "size", "stride"}], their BGRx rows one after another."""
        self.ensure()
        l, t, w, h = (int(r[k]) for k in ("left", "top", "width", "height"))
        parts, data = [], b""
        Gst = self.gst()
        for st in self.streams.values():
            m = st["mon"]
            x0, y0 = max(l, m["left"]), max(t, m["top"])
            x1, y1 = min(l + w, m["left"] + m["width"]), min(t + h, m["top"] + m["height"])
            if x0 >= x1 or y0 >= y1:
                continue
            fx, fy = m["pw"] / m["width"], m["ph"] / m["height"]
            sx0, sy0, sx1, sy1 = ((x0 - m["left"]) * fx, (y0 - m["top"]) * fy, (x1 - m["left"]) * fx, (y1 - m["top"]) * fy)
            px0, py0, px1, py1 = int(sx0), int(sy0), min(m["pw"], int(-(-sx1 // 1))), min(m["ph"], int(-(-sy1 // 1)))
            buf = self.frame(st)
            ok, mapped = buf.map(Gst.MapFlags.READ)
            if not ok:
                raise Refused("the picture of %s could not be read" % m["connector"])
            try:
                stride = mapped.size // m["ph"]
                raw = memoryview(mapped.data)
                if px0 == 0 and px1 == m["pw"]:
                    piece = bytes(raw[py0 * stride:py1 * stride])
                else:
                    piece = b"".join(raw[y * stride + px0 * 4:y * stride + px1 * 4] for y in range(py0, py1))
                    stride = (px1 - px0) * 4
            finally:
                buf.unmap(mapped)
            parts.append({"box": [x0, y0, x1, y1], "src": [sx0 - px0, sy0 - py0, sx1 - px0, sy1 - py0],
                          "size": [px1 - px0, py1 - py0], "stride": stride, "len": len(piece)})
            data += piece
        self.last_grab = time.monotonic()
        return {"parts": parts, "payload": data}

    # ---- input ----
    def op_input(self, r):
        """events: ["move", x, y] | ["button", code, down] | ["key", evdev code, down] | ["sym", keysym, down] |
        ["wheel", 0 vertical / 1 horizontal, steps] | ["sleep", s]. After each move and each press GNOME's idle
        clock must have noticed it: Mutter answers "done" also when it drops an event."""
        self.ensure()
        try:
            self.play(r["events"])
        except Exception:
            self.op_release({})
            raise
        return {}

    def play(self, events):
        for kind, *a in events:
            if kind == "sleep":
                time.sleep(a[0])
                continue
            t0 = time.monotonic()
            if kind == "move":
                st = next((s for s in self.streams.values() if s["mon"]["left"] <= a[0] < s["mon"]["left"] + s["mon"]["width"]
                           and s["mon"]["top"] <= a[1] < s["mon"]["top"] + s["mon"]["height"]), None)
                if st is None:
                    raise Refused("(%s, %s) is on no monitor: nothing was pressed" % (a[0], a[1]))
                m = st["mon"]
                # the middle of the pixel: a position between two of them would be rounded either way
                x = (a[0] - m["left"] + 0.5) * m["pw"] / m["width"]
                y = (a[1] - m["top"] + 0.5) * m["ph"] / m["height"]
                if not self.moved:  # a computer without a mouse gets one here: programs need a moment to take
                    self.moved = True  # notice, and a click before that reaches nobody
                    self.rd("NotifyPointerMotionAbsolute", v("(sdd)", (st["path"], x + (1 if x < 2 else -1), y)))
                    time.sleep(0.15)
                    t0 = time.monotonic()
                self.rd("NotifyPointerMotionAbsolute", v("(sdd)", (st["path"], x, y)))
            elif kind == "wheel":
                self.rd("NotifyPointerAxisDiscrete", v("(ui)", (a[0], a[1])))
            else:
                method, sig = {"button": ("NotifyPointerButton", "(ib)"), "key": ("NotifyKeyboardKeycode", "(ub)"),
                               "sym": ("NotifyKeyboardKeysym", "(ub)")}[kind]
                if a[1]:
                    self.down.append((kind, a[0]))
                self.rd(method, v(sig, (a[0], bool(a[1]))))
                if not a[1]:
                    self.down = [d for d in self.down if d != (kind, a[0])]
            if kind == "move" or kind == "wheel" or a[1]:
                self.confirm(t0, kind)

    def confirm(self, t0, what):
        while True:
            if self.idle() / 1000 <= time.monotonic() - t0:
                return
            if time.monotonic() - t0 > CONFIRM:
                raise Refused("GNOME did not take the %s: it was not carried out" % {
                    "move": "pointer move", "wheel": "scroll", "button": "mouse button"}.get(what, "key press"))
            time.sleep(0.002)

    def op_release(self, r):
        held, self.down = self.down, []
        for kind, code in reversed(held):
            if self.session and not self.closed:
                self.rd({"button": "NotifyPointerButton", "key": "NotifyKeyboardKeycode", "sym": "NotifyKeyboardKeysym"}[kind],
                        v("(ib)" if kind == "button" else "(ub)", (code, False)))
        return {"released": len(held)}

    # ---- clipboard ----
    def on_owner(self, options):
        with self.cond:
            self.clip_types = list(options.get("mime-types", ([],))[0]) if options.get("mime-types") else []
            self.clip_ours = bool(options.get("session-is-owner"))
            self.clip_turn += 1
            self.cond.notify_all()

    def on_transfer(self, mime, serial):
        data = self.offer.get(mime)
        with self.cond:
            self.reads.append((time.monotonic(), mime))
            self.cond.notify_all()
        threading.Thread(target=self.serve, args=(mime, serial, data), daemon=True).start()

    def serve(self, mime, serial, data):
        ok = False
        try:
            if data is not None:
                r, fds = self.bus.call_with_unix_fd_list_sync(RD, self.session, RD + ".Session", "SelectionWrite",
                                                              v("(u)", (serial,)), None, 0, 5000, None, None)
                with os.fdopen(fds.get(r.unpack()[0]), "wb") as f:
                    f.write(data)
                ok = True
        except (GLib.Error, OSError):
            pass
        try:
            self.rd("SelectionWriteDone", v("(ub)", (serial, ok)))
        except Refused:
            pass

    def clip(self):
        self.ensure()
        if not self.clip_on:
            with self.cond:
                turn = self.clip_turn
            self.rd("EnableClipboard", v("(a{sv})", ({},)))
            self.clip_on = True
            with self.cond:  # Mutter tells the present owner, and nothing at all when there is none
                self.cond.wait_for(lambda: self.clip_turn != turn, 0.3)

    def op_clip_types(self, r):
        self.clip()
        return {"types": self.clip_types, "turn": self.clip_turn}

    def read(self, mime, limit=MAX_CLIP):
        if self.clip_ours:
            return self.offer.get(mime, b"")
        try:
            r, fds = self.bus.call_with_unix_fd_list_sync(RD, self.session, RD + ".Session", "SelectionRead",
                                                          v("(s)", (mime,)), None, 0, 5000, None, None)
        except GLib.Error as e:
            Gio.DBusError.strip_remote_error(e)
            raise Refused("the clipboard could not be read: " + e.message)
        fd, out, end = fds.get(r.unpack()[0]), b"", time.monotonic() + 5
        try:
            os.set_blocking(fd, False)
            while True:
                try:
                    chunk = os.read(fd, 1 << 20)
                except BlockingIOError:
                    if time.monotonic() > end:
                        raise Refused("the program that owns the clipboard sent nothing within 5 s")
                    time.sleep(0.005)
                    continue
                if not chunk:
                    return out
                out += chunk
                if len(out) > limit:
                    raise Refused("the clipboard is too large")
        finally:
            os.close(fd)

    def op_clip_read(self, r):
        self.clip()
        return {"payload": self.read(r["mime"])}

    def op_clip_set(self, r):
        """offers: [[type, length]...], their bytes in the payload; none: the clipboard is cleared."""
        self.clip()
        if not r["offers"]:
            # GNOME keeps a copy of the last text and puts it back when its owner goes: let the last thing be no text
            self.op_clip_set({"offers": [["application/x-desktop-control-nothing", 0]], "payload": b""})
        offer, at = {}, 0
        for mime, n in r["offers"]:
            offer[mime] = r["payload"][at:at + n]
            at += n
        with self.cond:
            turn, self.offer, self.reads = self.clip_turn, offer, []
        self.rd("SetSelection", v("(a{sv})", ({"mime-types": v("as", list(offer))} if offer else {},)))
        with self.cond:
            if offer and not self.cond.wait_for(lambda: self.clip_turn != turn and self.clip_ours, 2):
                raise Refused("GNOME did not hand the clipboard over")
            return {"turn": self.clip_turn}

    def op_clip_wait(self, r):
        """Was what we offer read after `since` (seconds ago)? Waits up to `wait` for it."""
        t0 = time.monotonic() - r["since"]
        with self.cond:
            return {"read": self.cond.wait_for(lambda: any(t >= t0 for t, _ in self.reads), r["wait"])}

    # ---- the rest ----
    def op_monitors(self, r):
        return {"monitors": self.monitors()}

    def op_idle(self, r):
        return {"idle": self.idle()}

    def op_ping(self, r):
        """What is there, without starting a session."""
        out = {"session": bool(self.session)}
        for name, iface in (("remote", RD), ("cast", SC)):
            out[name] = self.call(iface, "/" + iface.replace(".", "/"), "org.freedesktop.DBus.Properties", "Get",
                                  v("(ss)", (iface, "Version")))[0]
        try:
            self.gst()
            out["gst"] = ""
        except Refused as e:
            out["gst"] = str(e)
        return out

    def op_layouts(self, r):
        """The keyboard layouts of the user and the one in use, from the settings."""
        src = Gio.SettingsSchemaSource.get_default()
        if src is None or src.lookup("org.gnome.desktop.input-sources", True) is None:
            raise Refused("the keyboard settings of GNOME cannot be read")
        s = Gio.Settings.new("org.gnome.desktop.input-sources")
        return {"sources": s.get_value("sources").unpack(), "used": s.get_value("mru-sources").unpack(),
                "per_window": s.get_boolean("per-window")}

    def op_overview(self, r):
        return {"open": self.call("org.gnome.Shell", "/org/gnome/Shell", "org.freedesktop.DBus.Properties", "Get",
                                  v("(ss)", ("org.gnome.Shell", "OverviewActive")))[0]}

    def op_shell(self, r):
        """A method of our GNOME Shell extension; its answer is one string."""
        return {"value": self.call("org.gnome.Shell", "/org/desktop_control/Shell", "org.desktop_control.Shell", r["method"],
                                   v("(%s)" % r["sig"], tuple(r["args"])) if r["args"] else None)[0]}


def serve(helper, loop):
    out = sys.stdout.buffer
    inp = sys.stdin.buffer
    while True:
        line = inp.readline()
        if not line:
            break
        r = json.loads(line)
        if r.get("bytes"):
            r["payload"] = inp.read(r["bytes"])
        try:
            with helper.lock:
                a = {"ok": True, **getattr(helper, "op_" + r["op"])(r)}
        except Refused as e:
            a = {"error": str(e)}
        except Exception as e:
            a = {"error": "%s: %s" % (type(e).__name__, e)}
        data = a.pop("payload", b"")
        out.write(json.dumps({"id": r["id"], **a, "bytes": len(data)}).encode() + b"\n" + data)
        out.flush()
    try:
        helper.op_release({})
        helper.drop()
    except Exception:
        pass
    loop.quit()


def main():
    helper, loop = Helper(Gio.bus_get_sync(Gio.BusType.SESSION, None)), GLib.MainLoop()
    helper.lock = threading.Lock()

    def tick():
        if helper.lock.acquire(blocking=False):
            try:
                helper.quiet()
            finally:
                helper.lock.release()
        return True
    GLib.timeout_add_seconds(2, tick)
    threading.Thread(target=serve, args=(helper, loop), daemon=True).start()
    loop.run()


if __name__ == "__main__":
    main()
