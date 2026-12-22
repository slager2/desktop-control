"""On-screen text recognition (OCR) for apps without an accessibility tree.

Uses RapidOCR (ONNX, CPU, no system packages). Default model: PP-OCRv5 East-Slavic mobile,
which reads Russian/Ukrainian/Belarusian and Latin. Set DESKTOP_OCR_LANG to another
rapidocr LangRec name (e.g. EN, CH, LATIN, CYRILLIC, JAPAN) to switch.
Install with: pip install "desktop-control[ocr]"
"""
from __future__ import annotations

import logging
import os
import threading

from PIL import Image

_engine = None
_lock = threading.Lock()


def available() -> bool:
    try:
        import rapidocr  # noqa: F401
        import onnxruntime  # noqa: F401
        return True
    except ImportError:
        return False


def _get():
    global _engine
    with _lock:
        if _engine is None:
            if not available():
                raise RuntimeError('OCR не установлен: pip install "desktop-control[ocr]"')
            logging.getLogger("RapidOCR").setLevel(logging.ERROR)
            from rapidocr import LangRec, ModelType, OCRVersion, RapidOCR
            lang = os.environ.get("DESKTOP_OCR_LANG", "ESLAV").upper()
            params = {"Rec.lang_type": getattr(LangRec, lang), "Rec.model_type": ModelType.MOBILE}
            if lang in ("ESLAV", "CYRILLIC", "LATIN", "ARABIC", "DEVANAGARI", "KOREAN", "TA", "TE", "TH", "EL", "KA"):
                params["Rec.ocr_version"] = OCRVersion.PPOCRV5
            _engine = RapidOCR(params=params)
        return _engine


def read(img: Image.Image) -> list[dict]:
    """[{"text", "score", "x", "y", "w", "h"}] in the image's pixel coordinates, reading order."""
    import numpy as np
    r = _get()(np.array(img.convert("RGB")))
    out = []
    if r.txts is None:
        return out
    for txt, score, box in zip(r.txts, r.scores, r.boxes):
        xs, ys = [p[0] for p in box], [p[1] for p in box]
        out.append({"text": txt, "score": float(score), "x": int(min(xs)), "y": int(min(ys)),
                    "w": int(max(xs) - min(xs)), "h": int(max(ys) - min(ys))})
    out.sort(key=lambda b: (round(b["y"] / 12), b["x"]))
    return out


def find(boxes: list[dict], query: str) -> list[dict]:
    """Boxes whose text matches query, best first (exact, prefix, substring; case-insensitive)."""
    q = query.casefold().strip()
    ranked = []
    for b in boxes:
        t = b["text"].casefold().strip()
        for score, ok in enumerate((t == q, t.startswith(q), q in t)):
            if ok:
                ranked.append((score, -b["score"], b))
                break
    return [b for *_, b in sorted(ranked, key=lambda r: r[:2])]
