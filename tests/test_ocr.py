"""OCR on a rendered image. Runs only with DESKTOP_OCR=1 (the first run downloads the model).

Expected interface:

    desktop_control.ocr.recognize(img: PIL.Image.Image) -> list[dict]
        [{"text": str, "x": int, "y": int, "w": int, "h": int, "score": float}, ...]
        boxes in the image's own pixels, in reading order.
"""
import pytest
from PIL import Image, ImageDraw, ImageFont

pytestmark = pytest.mark.ocr

FONTS = ["DejaVuSans.ttf", "arial.ttf", "Arial.ttf", "/System/Library/Fonts/Supplemental/Arial.ttf",
         "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "C:/Windows/Fonts/arial.ttf"]


def _font(size):
    for f in FONTS:
        try:
            return ImageFont.truetype(f, size)
        except OSError:
            continue
    pytest.skip("no TrueType font with Cyrillic found")


def test_recognize_cyrillic_and_digits():
    ocr = pytest.importorskip("desktop_control.ocr")
    img = Image.new("RGB", (900, 200), "white")
    ImageDraw.Draw(img).text((40, 60), "Привет мир 123", fill="black", font=_font(56))
    res = ocr.recognize(img)
    assert isinstance(res, list) and res
    joined = " ".join(r["text"] for r in res)
    assert "Привет" in joined and "123" in joined
    r = res[0]
    assert {"text", "x", "y", "w", "h"} <= set(r)
    assert 0 <= r["x"] < 900 and 0 <= r["y"] < 200
