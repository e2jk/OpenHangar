"""The reader's HTTP service, model download, tokenizer and page geometry
(without the real model)."""

import base64
import hashlib
import io
import itertools
import json
import urllib.error
import urllib.request

import cv2
import numpy as np
import pytest
from openhangar_reader import model, service
from openhangar_reader.pages import AIRFRAME_BE, cut_cells, straighten
from openhangar_reader.tokenizer import Tokenizer
from PIL import Image

# ── Synthetic spread: the airframe layout's ruled lines on white paper ──────


def ruled_spread() -> np.ndarray:
    """An upright, already-cropped spread with the layout's columns and rows."""
    w, h = 3300, 1300
    page = np.full((h, w, 3), 245, np.uint8)
    top, step = 160, 60
    for x in (*AIRFRAME_BE.left_bounds, *AIRFRAME_BE.right_bounds):
        cv2.line(page, (x, top - 120), (x, top + 18 * step), (60, 60, 60), 3)
    for k in range(AIRFRAME_BE.rows + 2):
        y = top + k * step
        cv2.line(page, (40, y), (w - 40, y), (60, 60, 60), 2)
    # Handwriting in row 2 (the first row after the carried-forward one).
    cv2.putText(
        page,
        "13/11/26",
        (90, top + 2 * step - 15),
        cv2.FONT_HERSHEY_SIMPLEX,
        1.2,
        (20, 20, 20),
        3,
    )
    return page


def _jpeg(img: np.ndarray) -> bytes:
    ok, data = cv2.imencode(".jpg", img)
    assert ok
    return data.tobytes()


def test_cells_of_a_ruled_spread():
    strips: dict = {}
    columns: dict = {}
    cells = cut_cells(ruled_spread(), AIRFRAME_BE, strips, columns)
    assert {r for r, _f in cells} == set(range(1, AIRFRAME_BE.rows + 1))
    # Each row as photographed: both pages' parts, one row high.
    assert sorted(strips) == list(range(1, AIRFRAME_BE.rows + 1))
    assert all(s.shape[1] > 20 * s.shape[0] for s in strips.values())
    # Columns in paper order, inside the strip, not overlapping.
    order = [
        "date",
        "pilot",
        "from",
        "to",
        "takeoff",
        "landing",
        "duration",
        "pax",
        "landings",
        "flight",
        "engine",
    ]
    spans = [columns[f] for f in order]
    assert all(a[1] <= b[0] for a, b in itertools.pairwise(spans))
    assert 0 <= spans[0][0] and spans[-1][1] <= strips[1].shape[1]
    assert {"date", "pilot", "from", "to", "flight", "engine"} <= {f for _r, f in cells}


def test_a_photo_on_a_dark_table_is_straightened():
    spread = ruled_spread()
    src = np.float32([[0, 0], [3300, 0], [3300, 1300], [0, 1300]])
    dst = np.float32([[400, 300], [3800, 420], [3750, 1800], [350, 1700]])
    warped = cv2.warpPerspective(
        spread,
        cv2.getPerspectiveTransform(src, dst),
        (4200, 2200),
        borderValue=(30, 30, 30),
    )
    page = straighten(warped, AIRFRAME_BE)
    assert page.shape[1] > 2 * page.shape[0]
    assert len({r for r, _f in cut_cells(page, AIRFRAME_BE)}) == AIRFRAME_BE.rows


# ── /read without the model ────────────────────────────────────────────────


class _NoText:
    def encode(self, image):
        return ""

    def score(self, hidden, text):
        return -1.0

    def read(self, image, chars=None, max_len=16):
        return ""

    def best(self, image, candidates):
        return [(-1.0, c) for c in candidates]


def _payload(*images, layout="airframe-be"):
    return {
        "layout": layout,
        "photos": [
            {"slot": "left", "jpeg_b64": base64.b64encode(i).decode()} for i in images
        ],
        "context": {},
    }


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        (_payload(b"x", layout="other"), "unknown-layout"),
        ({"layout": "airframe-be", "photos": []}, "photo-count"),
        (
            {"layout": "airframe-be", "photos": [{"slot": "left", "jpeg_b64": "@@"}]},
            "bad-photo",
        ),
        (_payload(b"not a jpeg"), "bad-photo"),
        (_payload(_jpeg(np.full((800, 1200, 3), 255, np.uint8))), "logbook-not-found"),
    ],
)
def test_read_refusals(payload, error):
    assert service.read(payload, _NoText()) == (422, {"error": error})


def test_read_a_spread_in_two_photos():
    spread = ruled_spread()
    mid = spread.shape[1] // 2
    status, body = service.read(
        _payload(_jpeg(spread[:, :mid]), _jpeg(spread[:, mid:])), _NoText()
    )
    # Two half-page photos are rejoined; with no handwriting nothing is proposed.
    assert status == 200 and body["rows"] == []
    # One straightened image per photo, for the logbook archive.
    assert len(body["pages"]) == 2
    status, body = service.read(_payload(_jpeg(spread)), _NoText())
    assert status == 200 and isinstance(body["rows"], list)
    (page,) = body["pages"]
    with Image.open(io.BytesIO(base64.b64decode(page))) as img:
        assert img.format == "JPEG"
        assert max(img.size) <= service.PAGE_MAX_SIDE


def _tilted(spread, dst, size=(4200, 2200)):
    """The spread photographed at an angle on a cluttered table (the page
    detection is fooled by the stripes: only the corners find it)."""
    h, w = spread.shape[:2]
    src = np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    table = np.zeros((size[1], size[0], 3), np.uint8)
    table[:, ::40] = 255  # stripes
    warped = cv2.warpPerspective(
        spread, cv2.getPerspectiveTransform(src, np.float32(dst)), size
    )
    mask = cv2.warpPerspective(
        np.full((h, w), 255, np.uint8),
        cv2.getPerspectiveTransform(src, np.float32(dst)),
        size,
    )
    table[mask > 0] = warped[mask > 0]
    return table


def _fractions(points, size=(4200, 2200)):
    return [[x / size[0], y / size[1]] for x, y in points]


def _with_corners(payload, *corners):
    for photo, quads in zip(payload["photos"], corners, strict=True):
        photo["corners"] = quads
    return payload


def test_a_spread_in_one_photo_from_the_corners_placed():
    spread = ruled_spread()
    dst = [[400, 300], [3800, 420], [3750, 1800], [350, 1700]]
    photo = _tilted(spread, dst)
    # Each page's corners: the spread's outline, split at its middle fold.
    top = [(dst[0][0] + dst[1][0]) / 2, (dst[0][1] + dst[1][1]) / 2]
    bottom = [(dst[3][0] + dst[2][0]) / 2, (dst[3][1] + dst[2][1]) / 2]
    left = _fractions([dst[0], top, bottom, dst[3]])
    right = _fractions([top, dst[1], dst[2], bottom])
    # Any order: the corners are sorted.
    status, body = service.read(
        _with_corners(_payload(_jpeg(photo)), [left[::-1], right]), _NoText()
    )
    assert status == 200 and body["corners"] is True
    (page,) = body["pages"]  # both pages, joined: one image for the photo
    with Image.open(io.BytesIO(base64.b64decode(page))) as img:
        assert img.size[0] > 2 * img.size[1]


def test_a_spread_in_two_photos_from_the_corners_placed():
    spread = ruled_spread()
    mid = spread.shape[1] // 2
    halves = [spread[:, :mid], spread[:, mid:]]
    corners = []
    photos = []
    for half in halves:
        dst = [[300, 200], [2000, 260], [1950, 1500], [280, 1450]]
        photos.append(_jpeg(_tilted(half, dst, (2300, 1700))))
        corners.append([_fractions(dst, (2300, 1700))])
    payload = _payload(*photos)
    payload["photos"][1]["slot"] = "right"
    status, body = service.read(_with_corners(payload, *corners), _NoText())
    assert status == 200 and body["corners"] is True and len(body["pages"]) == 2


@pytest.mark.parametrize(
    "corners",
    [
        [[[0, 0], [1, 0], [1, 1], [0, 1]]],  # one page for a spread in one photo
        [[[0, 0], [1, 0], [1, 1]], [[0, 0], [1, 0], [1, 1], [0, 1]]],  # 3 corners
        [[[0, 0], [1, 0], [1, 1], [0, 2]], [[0, 0], [1, 0], [1, 1], [0, 1]]],  # off
        [[[0, 0], [1, 0], [1, 1], [0]], [[0, 0], [1, 0], [1, 1], [0, 1]]],
        [[[0, 0], [1, 0], [1, 1], "x"], [[0, 0], [1, 0], [1, 1], [0, 1]]],
        [[[0, 0], [1, 0], [1, 1], ["a", 1]], [[0, 0], [1, 0], [1, 1], [0, 1]]],
        "everywhere",
    ],
)
def test_corners_that_cant_be_used(corners):
    payload = _with_corners(_payload(_jpeg(ruled_spread())), corners)
    assert service.read(payload, _NoText()) == (422, {"error": "bad-corners"})


def test_corners_that_dont_find_the_table():
    """A readable photo, but corners too close together: the page is not
    looked for elsewhere."""
    tiny = [[[0, 0], [0.01, 0], [0.01, 0.01], [0, 0.01]]] * 2
    payload = _with_corners(_payload(_jpeg(ruled_spread())), tiny)
    assert service.read(payload, _NoText()) == (422, {"error": "logbook-not-found"})


def test_page_images_are_scaled_down_to_the_archive_size():
    big = np.full((100, service.PAGE_MAX_SIDE * 2, 3), 255, np.uint8)
    with Image.open(io.BytesIO(base64.b64decode(service._page_image(big)))) as img:
        assert img.size == (service.PAGE_MAX_SIDE, 50)
    small = np.full((100, 300, 3), 255, np.uint8)
    with Image.open(io.BytesIO(base64.b64decode(service._page_image(small)))) as img:
        assert img.size == (300, 100)


def test_rows_come_with_a_snippet(monkeypatch):
    monkeypatch.setattr(
        service, "read_airframe", lambda reader, cells, rows, ctx: [{"row": 2}]
    )
    status, body = service.read(_payload(_jpeg(ruled_spread())), _NoText())
    snippet = base64.b64decode(body["rows"][0]["snippet_jpeg_b64"])
    image = cv2.imdecode(np.frombuffer(snippet, np.uint8), cv2.IMREAD_COLOR)
    assert status == 200 and image.shape[1] <= service.SNIPPET_WIDTH
    x0, x1 = body["rows"][0]["columns"]["engine"]
    assert 0 < x0 < x1 <= image.shape[1]


def test_a_narrow_strip_is_not_enlarged():
    data = base64.b64decode(service._snippet(np.zeros((10, 50, 3), np.uint8)))
    assert cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR).shape[:2] == (
        10,
        50,
    )


# ── HTTP ───────────────────────────────────────────────────────────────────


def _call(url, data=None, headers=None):
    req = urllib.request.Request(
        url,
        data=data,
        headers=headers or {},
        method="POST" if data is not None else "GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def test_health_and_unknown_paths(server, monkeypatch):
    assert _call(server + "/health") == (200, {"ready": False, "error": None})
    assert _call(server + "/nope")[0] == 404
    assert _call(server + "/nope", b"{}")[0] == 404
    monkeypatch.setattr(service.State, "reader", _NoText())
    assert _call(server + "/health")[1]["ready"] is True


def test_post_checks(server, monkeypatch):
    assert _call(server + "/read", b"{}")[0] == 503  # model not ready
    assert _call(server + "/read", b"not json")[0] == 400
    monkeypatch.setattr(service, "MAX_BODY", 10)
    assert _call(server + "/read", b"x" * 11)[0] == 413
    monkeypatch.setattr(service.State, "reader", _NoText())
    monkeypatch.setattr(service, "MAX_BODY", 1 << 20)
    assert _call(
        server + "/read", json.dumps({"layout": "x", "photos": []}).encode()
    ) == (422, {"error": "unknown-layout"})


def test_load_reports_a_failure(tmp_path, monkeypatch):
    def broken(model_dir):
        raise OSError("offline")

    monkeypatch.setattr(service, "ensure_model", broken)
    monkeypatch.setattr(service.State, "error", None)
    service.load(tmp_path, 1)
    assert service.State.error == "OSError: offline"


def test_load_success(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "ensure_model", lambda d: None)
    monkeypatch.setattr(service, "Reader", lambda d, t: "reader")
    monkeypatch.setattr(service.State, "reader", None)
    service.load(tmp_path, 1)
    assert service.State.reader == "reader"


# ── Model download ─────────────────────────────────────────────────────────


def test_download_verifies_and_keeps_only_good_files(tmp_path, monkeypatch):
    good = b"weights"
    monkeypatch.setattr(
        model,
        "FILES",
        {"onnx/a.onnx": hashlib.sha256(good).hexdigest(), "config.json": None},
    )
    served = {"onnx/a.onnx": good, "config.json": b"{}"}
    fetched = []

    def opener(url, timeout):
        name = url.split(f"{model.REVISION}/", 1)[1]
        fetched.append(name)
        return io.BytesIO(served[name])

    model.ensure_model(tmp_path, opener)
    assert (tmp_path / "onnx/a.onnx").read_bytes() == good and model.model_ready(
        tmp_path
    )
    model.ensure_model(tmp_path, opener)  # already there: nothing fetched again
    assert fetched == ["onnx/a.onnx", "config.json"]

    (tmp_path / "onnx/a.onnx").write_bytes(b"tampered")
    served["onnx/a.onnx"] = b"wrong"
    with pytest.raises(ValueError, match="checksum"):
        model.ensure_model(tmp_path, opener)
    assert sorted(p.name for p in (tmp_path / "onnx").iterdir()) == ["a.onnx"]


def test_pixels_are_a_white_padded_square():
    x = model.pixels(Image.new("L", (40, 10), 0))
    assert x.shape == (1, 3, model.SIZE, model.SIZE)
    assert x[0, 0, 0, 0] == 1.0 and x[0, 0, model.SIZE // 2, model.SIZE // 2] == -1.0


# ── Tokenizer ──────────────────────────────────────────────────────────────


def test_tokenizer(tmp_path):
    vocab = [
        ["<s>", 0.0],
        ["<unk>", 0.0],
        ["</s>", 0.0],
        ["▁", -2.0],
        ["1", -3.0],
        ["2", -3.0],
        ["▁12", -1.0],
        ["/", -3.0],
        ["▁EB", -2.0],
        ["AW", -2.0],
    ]
    path = tmp_path / "tokenizer.json"
    path.write_text(
        json.dumps(
            {
                "model": {"type": "Unigram", "unk_id": 1, "vocab": vocab},
                "added_tokens": [
                    {"id": 0, "special": True},
                    {"id": 2, "special": True},
                ],
            }
        )
    )
    tok = Tokenizer(path)
    assert tok.encode("12/2") == [6, 7, 5]
    assert tok.encode("  EBAW ") == [8, 9]
    assert tok.encode("1é€2") == [3, 4, 1, 5]  # unknown characters merged into one
    assert tok.decode([0, 8, 9, 2]) == "EBAW"
    path.write_text(json.dumps({"model": {"type": "BPE"}}))
    with pytest.raises(ValueError, match="Unigram"):
        Tokenizer(path)


@pytest.mark.parametrize(
    ("raw", "expected", "warns"),
    [
        (None, 8080, False),
        ("", 8080, False),
        (" 9000 ", 9000, False),
        ("eighty", 8080, True),
        ("0", 1, True),
        ("70000", 65535, True),
    ],
)
def test_env_int(monkeypatch, caplog, raw, expected, warns):
    if raw is None:
        monkeypatch.delenv("OPENHANGAR_READER_PORT", raising=False)
    else:
        monkeypatch.setenv("OPENHANGAR_READER_PORT", raw)
    with caplog.at_level("WARNING", logger="openhangar_reader"):
        assert service.env_int("OPENHANGAR_READER_PORT", 8080, 1, 65535) == expected
    assert bool(caplog.records) is warns


def test_main_starts_with_bad_settings(monkeypatch):
    """A typo in the settings falls back to the defaults, not a crash."""
    monkeypatch.setenv("OPENHANGAR_READER_THREADS", "four")
    monkeypatch.setenv("OPENHANGAR_READER_PORT", "http")
    monkeypatch.setattr(service.os, "cpu_count", lambda: None)
    started = {}

    class _Thread:
        def __init__(self, target, args, daemon):
            started["threads"] = args[1]

        def start(self):
            pass

    class _Server:
        def __init__(self, address, handler):
            started["port"] = address[1]

        def serve_forever(self):
            pass

    monkeypatch.setattr(service.threading, "Thread", _Thread)
    monkeypatch.setattr(service, "ThreadingHTTPServer", _Server)
    service.main()
    assert started == {"threads": 2, "port": 8080}
