"""Reading an hour counter (#641): finding and reading the drums on
synthetic photos (the reader is measured on real cockpit photos,
privately)."""

import base64
import json

import cv2
import numpy as np
import pytest
from openhangar_reader import counter, digits, service
from PIL import Image, ImageDraw, ImageFont
from test_service import _call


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
    # text's letters almost touch, so at most a few of them do.
    assert len(rows[0]) in (5, 6)
    assert all(len(row) < counter.MIN_FOUND for row in rows[1:])
    # Every drum's place, and one more on the right.
    assert len(counter.drum_places(rows[0])) == len(rows[0]) + 1
    # The text isn't read: only the drums' row, cut both ways.
    assert len(counter.row_crops(counter_photo(angle=angle))) == 2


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


def test_each_row_is_cut_both_ways():
    img = counter_photo(with_text=False)
    (split, whole), (plain, found) = counter.row_crops(img)
    assert split and not plain
    # Six digits, the red tenths included, each dark ink on white.
    assert len(whole) == len(found) == 6
    for digit in whole + found:
        assert digit.dtype == np.uint8 and digit.max() == 255 and digit.min() < 80


def test_a_large_photo_is_searched_smaller():
    big = cv2.resize(counter_photo(with_text=False), (1800, 2400))
    assert max(counter.shrink(big).shape[:2]) == counter.WORK_SIDE
    assert counter.shrink(counter_photo()).shape == counter_photo().shape
    assert len(counter.row_crops(big)) == 2


def test_no_drums_no_rows():
    assert counter.row_crops(np.full((400, 300, 3), 90, np.uint8)) == []


def test_a_row_without_a_light_tenths_drum_is_cut_one_way():
    img = counter_photo(with_text=False)
    tx = 150 + 5 * 90
    img[540:680, tx - 10 : tx + 80] = 15  # the white drum painted over
    assert [split for split, _d in counter.row_crops(img)] == [False]


def test_a_mark_beside_the_tenths_digit_is_left_out():
    img = np.full((300, 300), 20, np.uint8)
    img[90:210, 90:170] = 240  # the light drum
    img[110:190, 110:140] = 30  # the digit, a bar
    img[150:190, 148:160] = 30  # a mark beside it, low down
    digit = counter.tenths_digit(img, (100, 100, 150, 180), 90.0, 80.0)
    assert digit is not None and digit.shape == (80, 30)


def test_tenths_digit_needs_a_light_drum_with_a_digit():
    dark = np.full((300, 300), 20, np.uint8)
    place = (100, 100, 150, 180)
    assert counter.tenths_digit(dark, (0, 0, 1, 1), 1.0, 1.0) is None
    assert counter.tenths_digit(dark, place, 90.0, 80.0) is None
    blank = dark.copy()
    blank[90:200, 90:160] = 240  # a light drum, nothing on it
    assert counter.tenths_digit(blank, place, 90.0, 80.0) is None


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


# ── 2. Readings ────────────────────────────────────────────────────────────


def test_the_classifier_reads_printed_digits():
    # A font it wasn't trained on: Pillow's own.
    font = ImageFont.load_default(size=80)
    for d in "0123456789":
        img = Image.new("L", (120, 120), 255)
        ImageDraw.Draw(img).text((20, 5), d, fill=0, font=font)
        pixels = np.asarray(img)
        ys, xs = np.nonzero(pixels < 128)
        lp = digits.log_probs(
            [pixels[ys.min() : ys.max() + 1, xs.min() : xs.max() + 1]]
        )
        assert lp.shape == (1, 10) and int(lp.argmax()) == int(d)
        assert np.isclose(np.exp(lp).sum(), 1.0)


def _lp(text: str, sure: float = 0.9) -> np.ndarray:
    """Log-probabilities for drums read as `text`, each `sure`."""
    p = np.full((len(text), 10), (1 - sure) / 9)
    for i, c in enumerate(text):
        p[i, int(c)] = sure
    return np.log(p)


def test_readings_without_previous():
    found = counter.readings(_lp("015581"), None)
    assert found[0][1] == 1558.1
    assert len(found) == counter.MAX_CANDIDATES
    assert len({v for _s, v in found}) == len(found)
    assert all(found[0][0] >= s for s, _v in found)


def test_readings_with_previous():
    # A reading beyond MAX_STEP isn't offered: the nearest plausible one is.
    found = counter.readings(_lp("015981"), 1555.1)
    assert found[0][1] == 1558.1
    assert all(1555.1 <= v <= 1555.1 + counter.MAX_STEP for _s, v in found)
    assert len(found) == counter.MAX_CANDIDATES
    # A drum the classifier can't read: the smaller step wins.
    lp = _lp("015551")
    lp[4] = np.log(0.1)  # the units
    assert counter.readings(lp, 1550.1)[0][1] == 1550.1
    # A leading drum not found: the value's last digits are compared.
    assert counter.readings(_lp("5561"), 1555.1)[0][1] == 1556.1
    # A units drum read 9 more than 4: a flight's two hours beat seven.
    lp = _lp("19749")
    lp[3] = np.log(np.full(10, 1e-3))
    lp[3, 4], lp[3, 9] = np.log(0.3), np.log(0.7)
    assert counter.readings(lp, 1972.8)[0][1] == 1974.9


def test_read_counter():
    img = counter_photo()
    status, body = counter.read_counter(img, None)
    assert status == 200 and body["value"] == 1555.1 and body["text"] == "015551"
    assert len(body["candidates"]) == counter.MAX_CANDIDATES
    assert all(type(c["score"]) is float for c in body["candidates"])
    json.dumps(body)
    # A drum hidden by the needle: the previous value gives the reading.
    status, body = counter.read_counter(counter_photo(hide=1), 1554.0)
    assert status == 200 and body["value"] == 1555.1
    blank = np.full((400, 300, 3), 90, np.uint8)
    assert counter.read_counter(blank, None) == (422, {"error": "no-counter"})


def test_the_best_row_wins(monkeypatch):
    rows = [(False, ["sure"]), (False, ["unsure"]), (True, ["unsure"])]
    monkeypatch.setattr(counter, "row_crops", lambda image: rows)
    lps = {"sure": _lp("7", 0.99), "unsure": _lp("3", 0.5)}
    monkeypatch.setattr(counter, "log_probs", lambda d: lps[d[0]])
    # A row with its tenths found on a light drum first, then the surest.
    assert counter.read_counter(None, None)[1]["value"] == 0.3
    monkeypatch.setattr(counter, "row_crops", lambda image: rows[:2])
    assert counter.read_counter(None, None)[1]["value"] == 0.7


# ── /counter ───────────────────────────────────────────────────────────────


def _jpeg_b64(img: np.ndarray) -> str:
    ok, data = cv2.imencode(".jpg", img)
    assert ok
    return base64.b64encode(data.tobytes()).decode()


def test_counter_payload_checks():
    reader = None  # the handwriting model isn't used
    photo = {"jpeg_b64": _jpeg_b64(counter_photo())}
    status, body = service.counter(
        {"photo": photo, "previous": 1555.1, "kind": "flight"}, reader
    )
    assert status == 200 and set(body) == {"value", "text", "candidates"}
    assert body["value"] == 1555.1 and body["text"] == "015551"
    assert 1 < len(body["candidates"]) <= counter.MAX_CANDIDATES
    assert service.counter({"photo": photo, "previous": 1555}, reader)[0] == 200
    for previous in ("1555", True, [1], float("nan"), float("inf")):
        assert service.counter({"photo": photo, "previous": previous}, reader) == (
            422,
            {"error": "bad-previous"},
        )
    for bad in ({}, {"photo": {"jpeg_b64": "@@"}}, {"photo": "x"}):
        assert service.counter(bad, reader) == (422, {"error": "bad-photo"})


def test_counter_over_http(server, monkeypatch):
    body = json.dumps(
        {
            "photo": {"jpeg_b64": _jpeg_b64(counter_photo())},
            "previous": 1555.1,
            "kind": "flight",
        }
    ).encode()
    assert _call(server + "/counter", b"not json")[0] == 400
    assert _call(server + "/counter", b"[1, 2]") == (400, {"error": "bad-json"})
    monkeypatch.setattr(service, "MAX_BODY", 10)
    assert _call(server + "/counter", b"x" * 11)[0] == 413
    monkeypatch.setattr(service, "MAX_BODY", 1 << 24)
    # Read before the handwriting model is there: it isn't needed.
    assert service.State.reader is None
    status, out = _call(server + "/counter", body)
    assert status == 200 and out["value"] == 1555.1
    blank = json.dumps(
        {"photo": {"jpeg_b64": _jpeg_b64(np.full((400, 300, 3), 90, np.uint8))}}
    ).encode()
    assert _call(server + "/counter", blank) == (422, {"error": "no-counter"})
