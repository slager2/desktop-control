"""ocr.find() matching on hand-made boxes: no OCR engine runs."""
from desktop_control import ocr


def box(text, x, y, w=60, h=20, score=0.9):
    return {"text": text, "score": score, "x": x, "y": y, "w": w, "h": h}


def test_fold_unifies_latin_and_cyrillic_lookalikes():
    assert ocr.fold("Вoйти") == ocr.fold("Войти") == ocr.fold("ВОЙТИ")
    assert ocr.fold("CEO") == ocr.fold("СЕО")  # all-Cyrillic capitals
    assert ocr.fold("  Сохранить \n файл ") == ocr.fold("сохранить файл")
    assert ocr.fold("B0x") == ocr.fold("box")  # 0 inside a word is o
    assert ocr.fold("100") == "100"  # numbers stay numbers


def test_find_matches_mixed_script_text():
    boxes = [box("Отмена", 0, 0), box("Вoйти", 100, 0)]  # Latin "o" from OCR
    assert [b["text"] for b in ocr.find(boxes, "войти")] == ["Вoйти"]
    boxes = [box("Login", 0, 0)]
    assert ocr.find(boxes, "LOGIN") and ocr.find(boxes, "Lоgin")  # Cyrillic о in the query


def test_find_ranking_kept():
    boxes = [box("Мой файл", 0, 0), box("Файл", 0, 40), box("Файлы", 0, 80)]
    assert [b["text"] for b in ocr.find(boxes, "файл")] == ["Файл", "Файлы", "Мой файл"]
    assert ocr.find(boxes, "  ") == []


def test_find_merges_adjacent_boxes_on_one_line():
    boxes = [box("Сохранить", 10, 100, w=90, h=20, score=0.95), box("файл", 110, 102, w=40, h=18, score=0.8),
             box("Отмена", 400, 100)]
    res = ocr.find(boxes, "Сохранить файл")
    assert len(res) == 1
    m = res[0]
    assert m["text"] == "Сохранить файл"
    assert (m["x"], m["y"], m["w"], m["h"]) == (10, 100, 140, 20)
    assert m["score"] == 0.8


def test_find_merges_word_split_midway():
    boxes = [box("Сохр", 10, 0, w=40), box("анить", 52, 0, w=50)]
    res = ocr.find(boxes, "Сохранить")
    assert [b["text"] for b in res] == ["Сохр анить"]
    assert res[0]["w"] == 92


def test_find_does_not_merge_far_or_other_lines():
    far = [box("Сохранить", 0, 0, w=90, h=20), box("файл", 200, 0, w=40, h=20)]  # gap 110 > 1.5*20
    assert ocr.find(far, "Сохранить файл") == []
    other = [box("Сохранить", 0, 0, w=90, h=20), box("файл", 95, 30, w=40, h=20)]
    assert ocr.find(other, "Сохранить файл") == []


def test_single_box_match_wins_over_merge():
    boxes = [box("Сохранить", 0, 0, w=90), box("файл", 95, 0, w=40), box("Сохранить файл", 0, 50, w=140)]
    res = ocr.find(boxes, "сохранить файл")
    assert [b["text"] for b in res] == ["Сохранить файл"] and res[0]["y"] == 50
