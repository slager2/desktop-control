"""Wait until the screen has reacted to an action and stopped moving (pure: no backend).

Replaces a fixed settle sleep. Two phases on small grayscale frames (~480x270: one pixel is a
4x4 box average on a 1920 px screen, fine enough to see a digit of a label change, which a
120x68 frame averages away):

1. first change: poll every POLL_S until the frame differs from the before-frame (sensitive:
   one grid cell with mean |delta| > CELL_MEAN or with CELL_PIXELS changed pixels, or more than
   PIXEL_FRACTION of all pixels), up to first_ms. No change at all: the action did nothing
   visible (changed=False).
2. quiet: poll until quiet_ms pass with no movement between consecutive frames (soft: at most
   NOISY_CELLS cells, ~32x32 px each, may flicker, e.g. a caret), capped at max_ms since the start.

Cells that already changed between two before-frames (video, spinner, clock), and their
neighbours (anti-aliased edges), are masked out of
both phases and of the changed area. The clock, sleep and frame source are injected (tests use a
fake clock and fake frames). Diffs use PIL only (ImageChops, reduce, histogram): no Python
per-pixel loops.
"""
from __future__ import annotations

import functools
import threading
import time
import weakref
from dataclasses import dataclass, replace
from typing import Callable

from PIL import Image, ImageChops

SMALL_W, SMALL_H = 480, 270  # target size of the comparison frame
CELL = 8  # grid cell, in small-frame pixels
POLL_S = 0.02  # poll period
CELL_MEAN = 10  # a cell whose mean |delta| is above this changed
PIXEL_DELTA = 16  # a small-frame pixel whose |delta| is above this changed
PIXEL_FRACTION = 0.0005  # phase 1: more than this share of changed pixels means "changed"
CELL_PIXELS = 1  # phase 1: ... as does a cell with this many changed pixels (a digit of a label)
FIRST_PIXEL_DELTA = 6  # phase 1 counts a pixel as changed above this |delta| (sensitive: screens
# have no sensor noise, and a label digit 1 -> 2 at 11-14 px averages to deltas of 6-23 here)
MOVE_CELL_MEAN = 6  # phase 2: a cell is moving above this mean |delta| ...
MOVE_CELL_SHARE = 26  # ... or when more than ~10% of its pixels changed (255 = all)
NOISY_CELLS = 4  # phase 2 ignores up to this many moving cells (a caret spans 1-3)
CARET_W = 2  # mask: a change this narrow (small-frame pixels) is a blinking caret, not noise
NOISE_CELL_MEAN = 3  # mask: a cell that moved this much between the two before-frames

_BIN = [0] * (PIXEL_DELTA + 1) + [255] * (255 - PIXEL_DELTA)
_BIN_FIRST = [0] * (FIRST_PIXEL_DELTA + 1) + [255] * (255 - FIRST_PIXEL_DELTA)


@dataclass(frozen=True)
class Profile:
    first_ms: int
    quiet_ms: int
    max_ms: int
    skip_first: bool = False


# key and drag start work in the program: Nemo shows a new folder 210-236 ms after the key on an idle machine, and an
# answer "nothing happened" that comes too early makes the model do it twice. After a drop the screen stands still
# before the file leaves its old place: with 75 ms of quiet 5 pictures of 5 showed it unmoved, with 400 ms none did.
PROFILES = {
    "click": Profile(180, 70, 600),
    "ui_click": Profile(180, 70, 600),
    "key": Profile(400, 50, 800),
    "type_text": Profile(100, 50, 250),
    "scroll": Profile(120, 75, 550),
    "focus_window": Profile(250, 80, 800),
    "drag": Profile(400, 400, 2000),
}
BATCH_QUIET_MS, BATCH_MAX_MS = 50, 250
SKIP_FIRST_IN_BATCH = {"click", "ui_click"}


def in_batch(p: Profile, kind: str) -> Profile:
    """The shorter profile used between batch steps; clicks skip the first-change phase."""
    return replace(p, quiet_ms=min(p.quiet_ms, BATCH_QUIET_MS), max_ms=min(p.max_ms, BATCH_MAX_MS),
                   skip_first=p.skip_first or kind in SKIP_FIRST_IN_BATCH)


@dataclass
class Result:
    changed: bool  # the screen differs from the before-frame (outside masked cells)
    settled: bool  # quiet reached before max_ms (True as well when nothing changed)
    elapsed_ms: float
    bbox: tuple[int, int, int, int] | None  # changed area in pixels of the full frame (x0, y0, x1, y1)
    frame: Image.Image | None  # the last full frame grabbed (reuse it for a picture)


_last_small: tuple = (None, None)  # (weakref to the last full frame, its small copy)
_last_small_lock = threading.Lock()


def factors(size: tuple[int, int]) -> tuple[int, int]:
    """Box size (real pixels per small-frame pixel) for a full frame of `size`."""
    return max(1, size[0] // SMALL_W), max(1, size[1] // SMALL_H)


def small(img: Image.Image) -> Image.Image:
    """A ~480x270 grayscale copy (box-averaged, so a small change still shows). The same frame
    object twice in a row (a before-frame reused) is reduced once."""
    global _last_small
    with _last_small_lock:
        ref, cached = _last_small
        if ref is not None and ref() is img:
            return cached
    fx, fy = factors(img.size)
    r = img.reduce((fx, fy)) if (fx, fy) != (1, 1) else img
    r = r if r.mode == "L" else r.convert("L")
    try:
        with _last_small_lock:
            _last_small = (weakref.ref(img), r)
    except TypeError:
        pass
    return r


class _Diff:
    """Cell statistics of |a - b| with masked cells zeroed."""

    def __init__(self, a: Image.Image, b: Image.Image, keep: Image.Image | None):
        self.size = a.size
        if a.size != b.size:
            self.all = True
            return
        self.all = False
        d = ImageChops.difference(a, b)
        if keep is not None:
            d = ImageChops.multiply(d, keep)
        self.cw, self.ch = -(-a.width // CELL), -(-a.height // CELL)
        self.d = d
        self.mean = d.reduce(CELL).tobytes()
        bins = d.point(_BIN)
        self.share = bins.reduce(CELL).tobytes()

    def changed(self) -> bool:  # phase 1, sensitive
        if self.all:
            return True
        if max(self.mean, default=0) > CELL_MEAN:
            return True
        if self.first_npix > PIXEL_FRACTION * self.size[0] * self.size[1]:
            return True
        return max(self.first_share, default=0) >= self.FIRST_SHARE

    FIRST_SHARE = CELL_PIXELS * 255 / (CELL * CELL) - 0.5  # reduce() rounds a cell's share

    @functools.cached_property
    def _first(self) -> tuple[int, bytes]:
        bins = self.d.point(_BIN_FIRST)
        return bins.histogram()[255], bins.reduce(CELL).tobytes()

    @property
    def first_npix(self) -> int:
        return self._first[0]

    @property
    def first_share(self) -> bytes:
        return self._first[1]

    def moving(self) -> bool:  # phase 2, soft
        if self.all:
            return True
        n = sum(1 for m, s in zip(self.mean, self.share) if m > MOVE_CELL_MEAN or s >= MOVE_CELL_SHARE)
        return n > NOISY_CELLS

    def cells(self) -> list[int]:
        """Cells changed by the phase 1 measure (the changed area)."""
        return [i for i, (m, s) in enumerate(zip(self.mean, self.first_share))
                if m > CELL_MEAN or s >= self.FIRST_SHARE]


def _is_caret(d: _Diff, i: int) -> bool:
    """Whether everything that changed in cell i and its neighbours is one thin vertical bar."""
    x, y = (i % d.cw) * CELL, (i // d.cw) * CELL
    box = d.d.crop((x - CELL, y - CELL, x + 2 * CELL, y + 2 * CELL)).point(_BIN_FIRST).getbbox()
    return box is not None and box[2] - box[0] <= CARET_W and box[3] - box[1] > box[2] - box[0]


def noise_mask(a: Image.Image, b: Image.Image) -> Image.Image | None:
    """Multiplier image (255 keep, 0 ignore) over cells that differ between two before-frames
    (small frames); None when nothing moved. A blinking text caret is left alone: masking it with its
    neighbours would hide the letters typed there (phase 2 tolerates a caret anyway)."""
    if a.size != b.size:
        return None
    d = _Diff(a, b, None)
    bad = [i for i, (m, s) in enumerate(zip(d.mean, d.first_share)) if m > NOISE_CELL_MEAN or s >= d.FIRST_SHARE]
    bad = [i for i in bad if not _is_caret(d, i)]
    if not bad:
        return None
    cells = Image.new("L", (d.cw, d.ch), 255)
    px = cells.load()
    for i in bad:
        cx, cy = i % d.cw, i // d.cw
        for nx in range(max(0, cx - 1), min(d.cw, cx + 2)):
            for ny in range(max(0, cy - 1), min(d.ch, cy + 2)):
                px[nx, ny] = 0
    return cells.resize((d.cw * CELL, d.ch * CELL), Image.NEAREST).crop((0, 0, a.width, a.height))


def _bbox(d: _Diff, full: tuple[int, int]) -> tuple[int, int, int, int] | None:
    if d.all:
        return 0, 0, full[0], full[1]
    idx = d.cells()
    if not idx:
        return None
    xs, ys = [i % d.cw for i in idx], [i // d.cw for i in idx]
    sx, sy = factors(full)
    return (round(min(xs) * CELL * sx), round(min(ys) * CELL * sy),
            min(full[0], round((max(xs) + 1) * CELL * sx)), min(full[1], round((max(ys) + 1) * CELL * sy)))


def wait_for_settle(grab: Callable[[], Image.Image], before: Image.Image, profile: Profile,
                    noise_frame: Image.Image | None = None,
                    clock: Callable[[], float] = time.monotonic,
                    sleep: Callable[[float], None] = time.sleep) -> Result:
    """Wait for the screen to react to an action and settle. `before`: full frame taken before
    the action; `noise_frame`: another full frame taken just before or after it (for the mask)."""
    t0 = clock()
    b = small(before)
    keep = noise_mask(b, small(noise_frame)) if noise_frame is not None else None
    last_grab = t0
    frame: Image.Image | None = None

    def tick() -> Image.Image:
        nonlocal last_grab, frame
        sleep(max(0.005, POLL_S - (clock() - last_grab)))
        last_grab = clock()
        frame = grab()
        return small(frame)

    def ms() -> float:
        return (clock() - t0) * 1000

    changed = False
    prev = b
    last_move = t0
    if not profile.skip_first:
        while ms() < profile.first_ms and ms() < profile.max_ms:
            cur = tick()
            if _Diff(b, cur, keep).changed():
                changed, prev, last_move = True, cur, clock()
                break
        if not changed:
            return Result(False, True, ms(), None, frame)
    settled = False
    while True:
        if (clock() - last_move) * 1000 >= profile.quiet_ms:
            settled = True
            break
        if ms() >= profile.max_ms:
            break
        cur = tick()
        if _Diff(prev, cur, keep).moving():
            last_move = clock()
        prev = cur
    final = _Diff(b, prev, keep)
    bbox = _bbox(final, before.size) if frame is not None else None
    if not changed:
        changed = bbox is not None or final.changed()
    return Result(changed, settled, ms(), bbox, frame)


# ---------------- wait_for(until="changed" | "quiet"): longer than one action ----------------

NEAR_PX = 48  # movements this close belong together (the dots of a spinner, the digits of a clock)
BIG_PX = 150 * 150  # changed cells above this area are news at once: no clock or spinner
AGAIN_S = 0.5  # a small place that moves again after this long is noise: caret, clock, spinner
CONFIRM_S = 1.3  # ... and one that does not until then has changed (a clock ticks every second)
STOPPED_S = 1.5  # noise that stops for this long is news too: the spinner is done
QUIET_S = 1.0  # no movement for this long is quiet
CARET_PX = (4, 100)  # a blinking caret is at most this wide and high (full-frame pixels)

Box = tuple[int, int, int, int]


def union(boxes: list[Box]) -> Box | None:
    if not boxes:
        return None
    return min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)


class _Spot:
    """A small place where something moved."""

    def __init__(self, cells: set[int], t: float):
        self.cells, self.first, self.last, self.noise, self.thin = cells, t, t, False, True


class ChangeWatch:
    """Has the screen changed since `first`? feed() frames with their time (seconds); it returns True once something
    changed that is not a caret, a clock or a spinner, and box is where. ignored() is what was taken for those."""

    def __init__(self, first: Image.Image):
        self.full, self.box = first.size, None
        self.base = self.prev = small(first)
        fx, fy = factors(first.size)
        self.cw = -(-self.base.width // CELL)
        self.cell = CELL * fx, CELL * fy
        self.near = -(-NEAR_PX // self.cell[0]), -(-NEAR_PX // self.cell[1])
        self.spots: list[_Spot] = []

    def _area(self, cells) -> Box | None:
        (w, h), xs, ys = self.cell, [i % self.cw for i in cells], [i // self.cw for i in cells]
        return union([(x * w, y * h, min(self.full[0], (x + 1) * w), min(self.full[1], (y + 1) * h)) for x, y in zip(xs, ys)])

    def _touches(self, cells: set[int], i: int) -> bool:
        x, y, (nx, ny) = i % self.cw, i // self.cw, self.near
        return any(abs(c % self.cw - x) <= nx and abs(c // self.cw - y) <= ny for c in cells)

    def _spot(self, i: int, t: float) -> _Spot:
        spot = next((s for s in self.spots if self._touches(s.cells, i)), None)
        if spot is None:
            spot = _Spot({i}, t)
            self.spots.append(spot)
        return spot

    def ignored(self) -> list[Box]:
        return [self._area(s.cells) for s in self.spots]

    def feed(self, frame: Image.Image, t: float) -> bool:
        if frame.size != self.full:
            self.box = (0, 0, *self.full)
            return True
        cur = small(frame)
        step, whole = _Diff(self.prev, cur, None), _Diff(self.base, cur, None)
        self.prev = cur
        moved, differs = step.cells(), whole.cells()
        noise = set().union(*(s.cells for s in self.spots if s.noise))
        big = BIG_PX / (self.cell[0] * self.cell[1])
        fresh = {i for i in (*moved, *differs) if i not in noise}
        if len(fresh) > big:
            fresh = {i for i in fresh if not self._touches(noise, i)} if noise else fresh
            if len(fresh) > big:
                self.box = self._area(fresh)
                return True
        for i in moved:
            s = self._spot(i, t)
            s.cells.add(i)
            s.last = t
            s.thin = s.thin and _is_caret(step, i)
            s.noise = s.noise or t - s.first >= AGAIN_S
        for i in differs:  # too slow for a movement between two frames
            self._spot(i, t).cells.add(i)
        for s in self.spots:  # len: a log that grows line by line is no spinner
            if len(s.cells) > big or ((t - s.last >= STOPPED_S and not s.thin) if s.noise else t - s.first >= CONFIRM_S):
                self.box = self._area(s.cells)
                return True
        return False


class QuietWatch:
    """Has nothing moved for QUIET_S? feed() frames with their time; every pixel counts, only a caret that blinks in
    its place does not (a thin bar that comes and goes: one that grows, like a progress bar, is a movement)."""

    def __init__(self, first: Image.Image):
        self.since = self.prev = first  # the frame quiet is measured from; the last one
        self.t_since = self.t_moved = 0.0
        self.moves: list[tuple[float, Box]] = []

    @staticmethod
    def _diff(a: Image.Image, b: Image.Image) -> Box | None:
        return ImageChops.difference(a, b).getbbox() if a.size == b.size else (0, 0, *b.size)

    def moving(self, now: float) -> Box | None:
        """Where something moved in the last seconds."""
        return union([b for t, b in self.moves if now - t <= 2 * QUIET_S])

    def feed(self, frame: Image.Image, t: float) -> bool:
        if self._diff(self.prev, frame):
            self.t_moved = t
        self.prev = frame
        d = self._diff(self.since, frame)
        if d and not (d[2] - d[0] <= CARET_PX[0] and d[2] - d[0] < d[3] - d[1] <= CARET_PX[1]):
            self.moves = [*self.moves[-50:], (t, d)]
            self.since, self.t_since, d = frame, t, None
        return t - self.t_moved >= QUIET_S - 1e-6 or (d is None and t - self.t_since >= QUIET_S - 1e-6)


# ---------------- scroll(until=...) ----------------

STRIPS = 8  # a pane is compared in strips: a scrollbar or a video spoils only its own
STRIP_W = 16  # ... each reduced to this many pixels per row
SHIFT_ROWS = 12  # rows that must agree


def shift(a: Image.Image, b: Image.Image, sideways: bool = False) -> tuple[int, int] | None:
    """How far the content moved up (sideways: to the left) from frame a to frame b, as (pixels, rows from the first to
    the last one found in both frames). (0, ...): nearly all of it stayed. None: nothing recognizable is in both frames.
    Rows are matched as they are, and only those that occur once in each frame."""
    if a.size != b.size:
        return None
    if sideways:
        a, b = (i.transpose(Image.Transpose.TRANSPOSE) for i in (a, b))
    votes: dict[int, list[int]] = {}  # way -> rows of b
    rows = 0
    w, h = a.size
    for n in range(STRIPS):
        box = (w * n // STRIPS, 0, w * (n + 1) // STRIPS, h)
        if box[2] <= box[0]:
            continue
        found = []
        for img in (a, b):
            data = img.crop(box).convert("L").resize((STRIP_W, h), Image.Resampling.BOX).tobytes()
            once: dict[bytes, int] = {}
            for y in range(h):
                row = data[y * STRIP_W:(y + 1) * STRIP_W]
                if max(row) - min(row) > 8:  # an even row says nothing
                    once[row] = -1 if row in once else y
            found.append({r: y for r, y in once.items() if y >= 0})
        rows += len(found[1])
        for row, y in found[1].items():
            if row in found[0]:
                votes.setdefault(found[0][row] - y, []).append(y)
    ways = sorted(((len(ys), d) for d, ys in votes.items() if d > 0), reverse=True)
    if ways and ways[0][0] >= SHIFT_ROWS and (len(ways) == 1 or ways[0][0] >= 2 * ways[1][0]):
        ys = votes[ways[0][1]]
        return ways[0][1], max(ys) - min(ys) + 1
    return (0, h) if len(votes.get(0, ())) >= max(SHIFT_ROWS, 0.8 * rows) else None
