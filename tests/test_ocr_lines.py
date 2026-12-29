"""OCR reads the found lines side by side; order, boxes and the rules for them stay."""
import threading
import time
from types import SimpleNamespace as N

import pytest

from desktop_control import ocr as OCR

np = pytest.importorskip("numpy")


def box(x0, y0, x1, y1):
    return np.array([[x0, y0], [x1, y0], [x1, y1], [x0, y1]], np.float32)


def engine(boxes, read):
    return OCR.Engine(lambda arr: N(boxes=boxes and np.array(boxes)), read)


def test_lines_are_read_in_parallel_and_keep_their_boxes():
    meet = threading.Barrier(2, timeout=5)  # passes only when two are read at a time

    def read(img):
        meet.wait()
        time.sleep(0.02 if img.shape[1] > 50 else 0)
        return N(txts=(f"w{img.shape[1]}",), scores=(0.9,))
    r = engine([box(0, 0, 100, 10), box(5, 20, 25, 30)], read)(np.zeros((40, 120, 3), np.uint8))
    assert r.txts == ["w100", "w20"] and [b[0].tolist() for b in r.boxes] == [[0, 0], [5, 20]] and r.scores == [0.9, 0.9]


def test_nothing_found_empty_and_doubtful_lines_are_left_out():
    img = np.zeros((40, 120, 3), np.uint8)
    assert engine(None, None)(img).txts is None
    said = iter([N(txts=None, scores=None), N(txts=(" ",), scores=(0.9,))])
    assert engine([box(0, 0, 9, 9), box(0, 20, 9, 29)], lambda i: next(said))(img).txts is None


def test_a_box_over_the_edge_is_cut_and_an_upright_one_is_turned():
    seen = []

    def read(img):
        seen.append(img.shape[:2])
        return N(txts=("a",), scores=(1.0,))
    engine([box(-3, -2, 50, 10), box(60, 0, 70, 40)], read)(np.zeros((40, 120, 3), np.uint8))
    assert sorted(seen) == [(10, 40), (10, 50)]


def test_an_error_in_a_line_is_an_error():
    def read(img):
        raise RuntimeError("no memory")
    with pytest.raises(RuntimeError, match="no memory"):
        engine([box(0, 0, 9, 9)], read)(np.zeros((40, 120, 3), np.uint8))


@pytest.mark.parametrize("shape,given", [((100, 1200), (736, 1200)), ((900, 90), (900, 736)), ((100, 300), (100, 300)), ((800, 1200), (800, 1200))])
def test_a_thin_strip_is_padded_not_blown_up(shape, given):
    """The detector enlarges a picture until its short side has 736 px: a strip 100 px high would become 8800 px wide."""
    seen = []

    def find(arr):
        seen.append(arr.shape[:2])
        return N(boxes=None)
    OCR.Engine(find, None)(np.zeros((*shape, 3), np.uint8))
    assert seen == [given]
