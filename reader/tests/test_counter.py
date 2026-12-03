"""Reading an hour counter (#641): finding the drums on synthetic photos,
and the reading's interpretation with a fake model (the real model is
measured on real cockpit photos, privately)."""

import base64
import json

import cv2
import numpy as np
import pytest
from openhangar_reader import counter, service
from openhangar_reader.airframe import _dist
from test_service import _call, server  # noqa: F401 - the HTTP fixture


def counter_photo(
    digits: str = "01555",
    tenths: str = "1",
    *,
    angle: float = 0.0,
    with_text: bool = True,
    hide: int | None = None,
) -> np.ndarray:
    """A cockpit-like photo: a dark panel, a dark window of drums with light
    digits, the tenths a red digit on a white drum, and a line of panel
    text above it (letters, close together)."""
    h, w = 1200, 900
    img = np.full((h, w, 3), 70, np.uint8)
    if with_text:
        cv2.putText(
            img,
            "PRESS FIRMLY ON",
            (60, 300),
            cv2.FONT_HERSHEY_SIMPLEX,
            1.6,
            (225, 225, 225),
            4,
        )
    pitch, top, x0 = 90, 560, 150
    cv2.rectangle(
        img, (x0 - 20, top - 20), (x0 + pitch * 7, top + 120), (15, 15, 15), -1
    )
    for i, d in enumerate(digits):
        if i == hide:
            continue
        cv2.putText(
            img,
            d,
            (x0 + i * pitch, top + 85),
            cv2.FONT_HERSHEY_SIMPLEX,
            3,
            (235, 235, 235),
            7,
        )
    tx = x0 + len(digits) * pitch
    cv2.rectangle(img, (tx - 8, top - 10), (tx + 70, top + 105), (240, 240, 240), -1)
    cv2.putText(
        img, tenths, (tx, top + 85), cv2.FONT_HERSHEY_SIMPLEX, 3, (30, 30, 220), 7
    )
    if angle:
        rot = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
        img = cv2.warpAffine(img, rot, (w, h), borderValue=(70, 70, 70))
    return img


def _gray(img: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)


# ── 1. The drums ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("angle", [0.0, 3.0])
def test_the_drum_row_is_found_and_the_text_line_is_not(angle):
    gray = _gray(counter_photo(angle=angle))
    rows = counter.drum_rows(counter.digit_shapes(gray))
    # The drums form a row (the tenths drum's digit may end it); the panel
    # text's letters almost touch, so they don't.
    assert len(rows) == 1 and len(rows[0]) in (5, 6)
    # Every drum's place, and one more on the right.
    assert len(counter.drum_places(rows[0])) == len(rows[0]) + 1


def test_a_hidden_drum_is_put_back():
    gray = _gray(counter_photo("01555", hide=2, with_text=False))
    (row,) = counter.drum_rows(counter.digit_shapes(gray))
    assert [i for i, _b in row][:4] == [0, 1, 3, 4]
    places = counter.drum_places(row)
    assert len(places) == row[-1][0] + 2
    # The hidden drum's place is where the pitch puts it, between its
    # neighbours.
    assert places[1][2] < places[2][0] and places[2][2] < places[3][0]


def _light_end_row(face: bool) -> tuple[np.ndarray, list]:
    """Four light 8s, a fifth drum (a dark 8 on a light drum, or a light
    8), and a light 7 where a sixth drum would be."""
    gray = np.full((600, 900), 20, np.uint8)
    for i in range(4 if face else 5):
        cv2.putText(gray, "8", (100 + i * 90, 300), cv2.FONT_HERSHEY_SIMPLEX, 3, 235, 7)
    if face:
        cv2.rectangle(gray, (455, 215), (535, 320), 250, -1)
        cv2.putText(gray, "8", (460, 300), cv2.FONT_HERSHEY_SIMPLEX, 3, 30, 7)
    cv2.putText(gray, "7", (550, 300), cv2.FONT_HERSHEY_SIMPLEX, 3, 235, 7)
    row = [(i, (100 + i * 90, 236, 155 + i * 90, 300)) for i in range(5)]
    return gray, row


def test_the_place_after_a_light_drum_is_not_read():
    gray, row = _light_end_row(face=True)
    places = counter.drum_places(row)
    assert len(places) == 6
    cut = [counter.digit_ink(gray, p, 90.0) for p in places]
    assert [c[1] for c in cut if c is not None] == [True] * 4 + [False, True]
    assert len(counter.row_digits(gray, places, 90.0)) == 5  # not the 7
    gray, row = _light_end_row(face=False)
    assert len(counter.row_digits(gray, counter.drum_places(row), 90.0)) == 6


def test_a_small_mark_after_the_drums_is_not_a_digit():
    gray = np.full((600, 900), 20, np.uint8)
    for i in range(5):
        cv2.putText(gray, "8", (100 + i * 90, 300), cv2.FONT_HERSHEY_SIMPLEX, 3, 235, 7)
    cv2.putText(gray, "1", (560, 290), cv2.FONT_HERSHEY_SIMPLEX, 1.4, 235, 4)
    row = [(i, (100 + i * 90, 236, 155 + i * 90, 300)) for i in range(5)]
    assert len(counter.row_digits(gray, counter.drum_places(row), 90.0)) == 5


def test_digits_are_cut_out_dark_on_white():
    img = counter_photo(with_text=False)
    (number,) = counter.row_images(img)
    pixels = np.asarray(number)
    assert pixels.ndim == 2 and pixels.shape[0] == counter.DIGIT_HEIGHT * 3 // 2
    assert pixels[0, 0] == 255 and pixels.min() < 80  # white ground, dark ink
    # Six digits, the red tenths included: six dark blobs side by side.
    ink = (pixels < 128).any(axis=0).astype(np.int8)
    assert int((np.diff(ink) == 1).sum()) == 6


def test_a_large_photo_is_searched_smaller():
    big = cv2.resize(counter_photo(with_text=False), (1800, 2400))
    assert max(counter.shrink(big).shape[:2]) == counter.WORK_SIDE
    assert counter.shrink(counter_photo()).shape == counter_photo().shape
    assert len(counter.row_images(big)) == 1


def test_no_drums_no_rows():
    assert counter.row_images(np.full((400, 300, 3), 90, np.uint8)) == []


def test_empty_or_blank_places_give_no_digit():
    gray = np.full((300, 300), 30, np.uint8)
    assert counter.digit_ink(gray, (0, 0, 2, 2), 1.0) is None
    assert counter.digit_ink(gray, (100, 100, 150, 180), 70.0) is None
    assert counter._ink(np.zeros((100, 60), np.uint8), False, 80, 60.0) is None
    # A light drum's face alone is not a light digit.
    face = np.zeros((120, 90), np.uint8)
    face[10:110, 8:82] = 255
    assert counter._ink(face, True, 90, 90.0) is None


def test_a_fragment_is_not_a_digit():
    binary = np.zeros((120, 80), np.uint8)
    binary[40:70, 35:45] = 255  # digit-high enough to keep, too short to read
    assert counter._ink(binary, True, 70, 80.0) is None


# ── 2. and 3. Readings and ranking ─────────────────────────────────────────


def test_value_and_plausibility():
    assert counter.value_of("015551") == 1555.1
    assert counter.plausible(1556.0, 1555.1) and counter.plausible(1579.1, 1555.1)
    assert not counter.plausible(1555.0, 1555.1)
    assert not counter.plausible(1579.2, 1555.1)
    assert counter.plausible(3.0, None)


def test_candidates_without_and_with_previous():
    assert counter.candidate_texts("15561", None) == ["15561", "5561", "1556"]
    texts = counter.candidate_texts("015561", 1555.1)
    assert texts[:3] == ["015561", "15561", "01556"]
    assert "015566" in texts and all(len(t) == 6 for t in texts[3:])
    # Every plausible one is within NEAR of a base, leading zeros aside.
    assert all(counter.plausible(counter.value_of(t), 1555.1) for t in texts[3:])
    assert len(texts) <= counter.MAX_SCORED
    # A reading with an extra drum on the right (a "1/10" mark).
    assert "19889" in counter.candidate_texts("198897", 1986.8)
    assert counter.candidate_texts("7", 5.0) == ["7", "00", "01"][:1] + [
        t for t in counter.candidate_texts("7", 5.0)[1:]
    ]


def test_rank_puts_plausible_first_and_dedups():
    scored = [(-0.5, "15991"), (-1.0, "15561"), (-1.2, "015561"), (-3.0, "15571")]
    value, cands = counter.rank(scored, 1555.1)
    assert value == 1556.1
    assert [c["value"] for c in cands] == [1556.1, 1557.1, 1599.1]
    assert cands[0]["score"] == -1.0
    value, cands = counter.rank(scored, None)
    assert value == 1599.1 and len(cands) == 3
    value, cands = counter.rank([(-0.1, "99999")], 1555.1)
    assert value is None and cands == [{"value": 9999.9, "score": -0.1}]
    many = [(-i, f"1556{i}") for i in range(9)]
    assert len(counter.rank(many, None)[1]) == counter.MAX_CANDIDATES


class FakeReader:
    """Reads every row as `digits` (freely: `anything`); scores 0 for the
    truth, lower the further a text is from it."""

    def __init__(self, truth: str, digits: str, anything: str | None = None):
        self.truth, self.digits = truth, digits
        self.anything = digits if anything is None else anything

    def encode(self, image):
        return "hidden"

    def read(self, image, chars=None, max_len=16):
        return self.anything if chars is None else self.digits

    def score(self, hidden, text):
        assert " " in text or len(text) == 1  # scored digit by digit
        text = text.replace(" ", "")
        return 0.0 if text == self.truth else -5.0 - _dist(text, self.truth)


def test_read_counter_uses_previous():
    img = counter_photo()
    # The model misreads one drum; the previous value puts it right.
    reader = FakeReader(truth="015561", digits="015581")
    status, body = counter.read_counter(reader, img, 1555.1)
    assert status == 200 and body["value"] == 1556.1 and body["text"] == "015581"
    assert body["candidates"][0] == {"value": 1556.1, "score": 0.0}
    # Without it, the model's own reading.
    status, body = counter.read_counter(reader, img, None)
    assert body["value"] == 1558.1
    # Nothing plausible from the previous value: no value, candidates kept.
    status, body = counter.read_counter(FakeReader("9", "99999"), img, 1555.1)
    assert status == 200 and body["value"] is None and body["candidates"]


def test_read_counter_refusals():
    img = counter_photo()
    # Rows read as text, or as nothing, are not counters.
    assert counter.read_counter(FakeReader("1", "1", "PRESS"), img, None) == (
        422,
        {"error": "no-counter"},
    )
    assert counter.read_counter(FakeReader("1", "", ""), img, None)[0] == 422
    assert counter.read_counter(FakeReader("1", "", "12"), img, None)[0] == 422
    blank = np.full((400, 300, 3), 90, np.uint8)
    assert counter.read_counter(FakeReader("1", "1"), blank, None)[0] == 422


def test_the_best_row_wins(monkeypatch):
    monkeypatch.setattr(counter, "row_images", lambda image: ["a", "b"])
    bodies = {
        "a": {
            "value": None,
            "text": "11",
            "candidates": [{"value": 1.1, "score": 0.0}],
        },
        "b": {
            "value": 2.2,
            "text": "22",
            "candidates": [{"value": 2.2, "score": -4.0}],
        },
    }
    monkeypatch.setattr(counter, "read_row", lambda r, number, p: bodies[number])
    assert counter.read_counter(None, None, 2.0) == (200, bodies["b"])


# ── /counter ───────────────────────────────────────────────────────────────


def _jpeg_b64(img: np.ndarray) -> str:
    ok, data = cv2.imencode(".jpg", img)
    assert ok
    return base64.b64encode(data.tobytes()).decode()


def test_counter_payload_checks():
    reader = FakeReader("015561", "015561")
    photo = {"jpeg_b64": _jpeg_b64(counter_photo())}
    status, body = service.counter(
        {"photo": photo, "previous": 1555.1, "kind": "flight"}, reader
    )
    assert status == 200 and set(body) == {"value", "text", "candidates"}
    assert body["value"] == 1556.1 and body["text"] == "015561"
    assert body["candidates"][0] == {"value": 1556.1, "score": 0.0}
    assert 1 < len(body["candidates"]) <= counter.MAX_CANDIDATES
    assert service.counter({"photo": photo, "previous": 1555}, reader)[0] == 200
    for previous in ("1555", True, [1], float("nan"), float("inf")):
        assert service.counter({"photo": photo, "previous": previous}, reader) == (
            422,
            {"error": "bad-previous"},
        )
    for bad in ({}, {"photo": {"jpeg_b64": "@@"}}, {"photo": "x"}):
        assert service.counter(bad, reader) == (422, {"error": "bad-photo"})


def test_counter_over_http(server, monkeypatch):  # noqa: F811 - fixture
    body = json.dumps(
        {
            "photo": {"jpeg_b64": _jpeg_b64(counter_photo())},
            "previous": 1555.1,
            "kind": "flight",
        }
    ).encode()
    assert _call(server + "/counter", body) == (503, {"error": "model-not-ready"})
    assert _call(server + "/counter", b"not json")[0] == 400
    assert _call(server + "/counter", b"[1, 2]") == (400, {"error": "bad-json"})
    monkeypatch.setattr(service, "MAX_BODY", 10)
    assert _call(server + "/counter", b"x" * 11)[0] == 413
    monkeypatch.setattr(service, "MAX_BODY", 1 << 24)
    monkeypatch.setattr(service.State, "reader", FakeReader("015561", "015561"))
    status, out = _call(server + "/counter", body)
    assert status == 200 and out["value"] == 1556.1
    blank = json.dumps(
        {"photo": {"jpeg_b64": _jpeg_b64(np.full((400, 300, 3), 90, np.uint8))}}
    ).encode()
    assert _call(server + "/counter", blank) == (422, {"error": "no-counter"})
