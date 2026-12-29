"""On-screen text recognition (OCR) for apps without an accessibility tree.

Uses RapidOCR (ONNX, CPU, no system packages). Default model: PP-OCRv5 East-Slavic mobile,
which reads Russian/Ukrainian/Belarusian and Latin. Set DESKTOP_OCR_LANG to another
rapidocr LangRec name (e.g. EN, CH, LATIN, CYRILLIC, JAPAN) to switch.
Boxes recognised with confidence below DESKTOP_OCR_MIN_SCORE (default 0.5) are dropped as junk.
Install with: pip install "desktop-control[ocr]"
"""
from __future__ import annotations

import logging
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from PIL import Image

_engine = None
_lock = threading.Lock()


def min_score() -> float:
    try:
        return float(os.environ.get("DESKTOP_OCR_MIN_SCORE", "0.5"))
    except ValueError:
        return 0.5


def lang_type(lang_enum, name: str):
    """The LangRec member for a DESKTOP_OCR_LANG value, or a readable error listing valid names."""
    member = getattr(lang_enum, name.upper(), None)
    if member is None or not isinstance(member, lang_enum):
        valid = ", ".join(sorted(m.name for m in lang_enum))
        raise RuntimeError(f"DESKTOP_OCR_LANG={name!r} is not supported; options: {valid}")
    return member


def available() -> bool:
    return not problem()


def problem() -> str:
    """Why OCR cannot run; "" if it can. A system library that opencv lacks is not a missing package."""
    try:
        import onnxruntime  # noqa: F401
        import rapidocr  # noqa: F401
        return ""
    except ModuleNotFoundError:
        return 'not installed: pip install "desktop-control[ocr]"'
    except ImportError as e:
        return f"installed, but does not load: {e}"


READERS = 3  # lines read at a time, by 2 threads each: about twice as fast as one after another by all
SHORT_SIDE = 736  # px: the detector enlarges a picture until its short side has this


class Engine:
    """Finds the lines in a picture, then reads them side by side: reading is most of the time."""

    def __init__(self, find, read):
        self.find, self.read, self.pool = find, read, ThreadPoolExecutor(READERS, "ocr")

    def __call__(self, arr) -> SimpleNamespace:
        import numpy as np
        h, w = arr.shape[:2]
        room = arr
        if min(h, w) < SHORT_SIDE <= max(h, w):  # a strip: with empty room beside it, it is not enlarged
            room = np.empty((max(h, SHORT_SIDE), max(w, SHORT_SIDE), 3), np.uint8)
            room[:] = arr[-1, -1]
            room[:h, :w] = arr
        boxes = self.find(room).boxes
        if boxes is None:
            return SimpleNamespace(txts=None, scores=None, boxes=None)

        def line(box):
            x0, y0 = np.maximum(np.floor(box.min(0)).astype(int), 0)
            x1, y1 = np.ceil(box.max(0)).astype(int)
            img = arr[y0:y1, x0:x1]
            if not img.size:
                return None
            r = self.read(np.ascontiguousarray(np.rot90(img) if img.shape[0] >= 1.5 * img.shape[1] else img))
            return (r.txts[0], float(r.scores[0]), box) if r.txts and r.txts[0].strip() else None
        jobs = {i: self.pool.submit(line, boxes[i]) for i in sorted(range(len(boxes)), key=lambda i: np.ptp(boxes[i][:, 0]), reverse=True)}
        out = [r for r in (jobs[i].result() for i in range(len(boxes))) if r]
        txts, scores, kept = map(list, zip(*out)) if out else (None, None, None)
        return SimpleNamespace(txts=txts, scores=scores, boxes=kept)


def _get():
    global _engine
    with _lock:
        if _engine is None:
            if not available():
                raise RuntimeError(f"OCR: {problem()}")
            logging.getLogger("RapidOCR").setLevel(logging.ERROR)
            from rapidocr import LangRec, ModelType, OCRVersion, RapidOCR
            lang = os.environ.get("DESKTOP_OCR_LANG", "ESLAV").upper()
            # use_cls off: screen text is upright, and the angle classifier costs ~60% of the time
            params = {"Rec.lang_type": lang_type(LangRec, lang), "Rec.model_type": ModelType.MOBILE,
                      "Global.use_cls": False}
            if lang in ("ESLAV", "CYRILLIC", "LATIN", "ARABIC", "DEVANAGARI", "KOREAN", "TA", "TE", "TH", "EL", "KA"):
                params["Rec.ocr_version"] = OCRVersion.PPOCRV5
            _engine = Engine(RapidOCR(params={**params, "Global.use_rec": False}),
                             RapidOCR(params={**params, "Global.use_det": False, "EngineConfig.onnxruntime.intra_op_num_threads":
                                              max(1, min(2, (os.cpu_count() or 1) // READERS))}))
        return _engine


def warm() -> None:
    """Load the models and run them once: the first real picture is then as fast as any other."""
    import numpy as np
    engine, blank = _get(), np.full((80, 320, 3), 255, np.uint8)
    engine.find(blank)
    engine.read(blank)


_cache: dict[bytes, list[dict]] = {}
_cache_lock = threading.Lock()


def read(img: Image.Image) -> list[dict]:
    """[{"text", "score", "x", "y", "w", "h"}] in the image's pixel coordinates, reading order.
    Results are cached per exact image, so asking again about an unchanged screen is instant."""
    import hashlib

    import numpy as np
    rgb = img if img.mode == "RGB" else img.convert("RGB")
    # One pixel copy (PIL -> numpy), hashed through a buffer view and reused for OCR on a miss.
    arr = np.ascontiguousarray(np.asarray(rgb))
    key = hashlib.md5(memoryview(arr)).digest() + bytes(str(rgb.size), "ascii")
    floor = min_score()
    with _cache_lock:
        if key in _cache:
            return [dict(b) for b in _cache[key] if b["score"] >= floor]
    try:
        r = _get()(arr)
    except Exception as e:
        if type(e).__name__ != "DownloadFileException":
            raise
        raise RuntimeError(f"OCR needs a model that is not here yet: {e}. It is downloaded once, so this machine needs internet "
                           "the first time; or put that file into the folder rapidocr/models that doctor names") from e
    out = []
    if r.txts is None:
        with _cache_lock:
            _cache[key] = out
        return out
    for txt, score, box in zip(r.txts, r.scores, r.boxes):
        xs, ys = [p[0] for p in box], [p[1] for p in box]
        out.append({"text": txt, "score": float(score), "x": int(min(xs)), "y": int(min(ys)),
                    "w": int(max(xs) - min(xs)), "h": int(max(ys) - min(ys))})
    out.sort(key=lambda b: (round(b["y"] / 12), b["x"]))
    with _cache_lock:
        if len(_cache) >= 4:
            _cache.pop(next(iter(_cache)))
        _cache[key] = out
    return [dict(b) for b in out if b["score"] >= floor]


# OCR mixes look-alike Latin and Cyrillic letters ("Вoйти" with a Latin o). After casefold both
# scripts fold to one form; the pairs are chosen by their capitals, so case-insensitivity holds.
_HOMOGLYPHS = str.maketrans({
    "а": "a", "в": "b", "с": "c", "е": "e", "ё": "e", "н": "h", "к": "k", "м": "m", "о": "o",
    "р": "p", "т": "t", "х": "x", "у": "y",
})
_ZERO_IN_WORD = re.compile(r"(?<=[^\W\d_])0|0(?=[^\W\d_])")


def fold(s: str) -> str:
    """Normalise text for matching: casefold, Latin/Cyrillic look-alikes unified, a 0 touching a
    letter read as o, whitespace collapsed."""
    s = " ".join(s.casefold().split())
    s = _ZERO_IN_WORD.sub("o", s)
    return s.translate(_HOMOGLYPHS)


def _rank(t: str, q: str) -> int | None:
    """0 exact, 1 prefix, 2 substring, None no match (both already folded)."""
    for score, ok in enumerate((t == q, t.startswith(q), q in t)):
        if ok:
            return score
    return None


def _merge(parts: list[dict]) -> dict:
    x0 = min(b["x"] for b in parts)
    y0 = min(b["y"] for b in parts)
    x1 = max(b["x"] + b["w"] for b in parts)
    y1 = max(b["y"] + b["h"] for b in parts)
    return {"text": " ".join(b["text"] for b in parts), "score": min(b["score"] for b in parts),
            "x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0}


def _next_on_line(cur: dict, boxes: list[dict]) -> dict | None:
    """The nearest box to the right of cur on the same line, within 1.5 line heights."""
    cy = cur["y"] + cur["h"] / 2
    right = cur["x"] + cur["w"]
    best = None
    for b in boxes:
        if b is cur:
            continue
        line = max(cur["h"], b["h"], 1)
        if abs(b["y"] + b["h"] / 2 - cy) > line / 2:
            continue
        gap = b["x"] - right
        if gap < -line / 2 or gap > 1.5 * line:  # overlapping a lot or too far
            continue
        if best is None or b["x"] < best["x"]:
            best = b
    return best


def _merged_matches(boxes: list[dict], q: str, limit: int = 8) -> list[tuple]:
    """Runs of horizontally adjacent boxes whose joined text matches q (a phrase OCR split)."""
    found = []
    q_tight = q.replace(" ", "")
    for start in boxes:
        run, cur = [start], start
        while len(run) < limit:
            nxt = _next_on_line(cur, boxes)
            if nxt is None or nxt in run:
                break
            run.append(nxt)
            cur = nxt
            t = fold(" ".join(b["text"] for b in run))
            rank = _rank(t, q)
            if rank is None:
                rank = _rank(t.replace(" ", ""), q_tight)  # a word split mid-way: "Сохр" + "анить"
            if rank is not None:
                m = _merge(run)
                found.append((rank, -m["score"], m))
                break
            if len(t) > len(q) * 2 + 10:
                break
    return found


def find(boxes: list[dict], query: str) -> list[dict]:
    """Boxes whose text matches query, best first (exact, prefix, substring). Case, whitespace and
    Latin/Cyrillic look-alikes are ignored. If no single box matches, runs of adjacent boxes on one
    line are tried and returned merged ({"text", "score", "x", "y", "w", "h"} spanning the run)."""
    q = fold(query)
    if not q:
        return []
    ranked = []
    for b in boxes:
        rank = _rank(fold(b["text"]), q)
        if rank is not None:
            ranked.append((rank, -b["score"], b))
    if not ranked:
        ranked = _merged_matches(boxes, q)
    return [b for *_, b in sorted(ranked, key=lambda r: r[:2])]


recognize = read  # name used by the tests
