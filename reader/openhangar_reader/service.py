"""The reader's HTTP service (#695): standard library only.

GET  /health -> {"ready": bool, "error": str|null}
POST /read   {"layout": "airframe-be", "photos": [{"slot": "left"|"right",
              "jpeg_b64": "...", "corners": [[[x, y] * 4] per page]}],
              "context": {...}}
             corners (optional, #888): where the user placed each page's
             corners, as fractions of the photo's width and height; the
             page isn't looked for then. One photo holds both pages (two
             sets of corners, left page first), two photos one page each.
             -> {"rows": [...], "corners": bool} (see airframe.read_airframe;
                corners: the user's corners were used)
             -> 422 {"error": "logbook-not-found" | "unknown-layout" | ...}
POST /counter {"photo": {"jpeg_b64": "..."}, "previous": float|null,
               "kind": "flight"|"engine"}
             -> {"value": float|null, "text": str, "candidates": [...]}
             -> 422 {"error": "no-counter" | "bad-photo" | "bad-previous"}
             (see counter.py; it doesn't need the handwriting model)

One reading at a time (it uses every CPU); requests queue behind a lock.
The model is downloaded at startup into OPENHANGAR_READER_MODEL_DIR
(default /models), pinned and checksum-verified.
"""

import base64
import binascii
import contextlib
import io
import json
import logging
import math
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

from . import cleanup, joint
from .airframe import read_airframe
from .counter import read_counter
from .model import Reader, ensure_model
from .pages import (
    LAYOUTS,
    cut_cells,
    orient,
    page_from_corners,
    straighten,
    straighten_page,
)
from .pilot import read_pilot

log = logging.getLogger("openhangar_reader")
MAX_BODY = 64 * 1024 * 1024
MAX_PHOTOS = 2
SNIPPET_WIDTH = 2400  # px: rows stay readable, a page's snippets ~0.5 MB
PAGE_MAX_SIDE = 2400  # px: the archive page, about 250 dpi on an A4/A5 logbook


class State:
    reader: Any = None
    error: str | None = None
    lock = threading.Lock()


def load(model_dir: Path, threads: int) -> None:
    """Download (if needed) and load the model; failures are reported by /health."""
    try:
        ensure_model(model_dir)
        State.reader = Reader(model_dir, threads)
        log.info("model ready")
    except (
        OSError,
        ValueError,
        RuntimeError,
    ) as exc:  # download, checksum, onnxruntime: shown by /health
        State.error = f"{type(exc).__name__}: {exc}"
        log.error("model not available: %s", State.error)


def _photo(entry: dict[str, Any]) -> np.ndarray:
    raw = base64.b64decode(entry["jpeg_b64"], validate=True)
    with Image.open(io.BytesIO(raw)) as img:
        rgb = ImageOps.exif_transpose(img).convert("RGB")
    return cv2.cvtColor(np.asarray(rgb), cv2.COLOR_RGB2BGR)


def _join(pages: list[np.ndarray]) -> np.ndarray:
    """Left and right pages side by side, at the left page's height."""
    height = pages[0].shape[0]
    return np.hstack(
        [cv2.resize(p, (int(p.shape[1] * height / p.shape[0]), height)) for p in pages]
    )


def corners_of(photos: list[dict[str, Any]]) -> list[list[list[float]]] | None:
    """The pages' corners the user placed (#888), one set of four per page
    (left page first), or None when not given for every photo. ValueError
    when given but not usable."""
    given = [p.get("corners") for p in photos]
    if not any(given):
        return None
    pages = 2 if len(photos) == 1 else 1
    quads: list[list[list[float]]] = []
    for corners in given:
        if not isinstance(corners, list) or len(corners) != pages:
            raise ValueError("corners for every page")
        for quad in corners:
            if not isinstance(quad, list) or len(quad) != 4:
                raise ValueError("four corners")
            points = []
            for point in quad:
                if not isinstance(point, list) or len(point) != 2:
                    raise ValueError("a corner is two numbers")
                x, y = (float(v) for v in point)
                if not (0 <= x <= 1 and 0 <= y <= 1):
                    raise ValueError("corners on the photo")
                points.append([x, y])
            quads.append(points)
    return quads


def _cells(
    images: list[np.ndarray],
    layout: Any,
    strips: dict[int, np.ndarray],
    columns: dict[str, tuple[int, int]],
    corners: list[list[list[float]]] | None = None,
) -> tuple[dict[Any, np.ndarray], list[np.ndarray]] | None:
    """The cells of the spread (and each row's strip), and the straightened
    image of each photo they were cut from. One photo: the straightened
    spread, or, for a photo already cropped to the spread (where
    straightening would crop further), the photo as it is. Two photos: each
    page straightened on its own, joined where they meet."""
    attempts: list[tuple[list[np.ndarray], bool]] = []
    if corners is not None:
        # Where the user says the pages are: only there (#888).
        sources = images if len(images) == 2 else images * 2
        with contextlib.suppress(ValueError):
            attempts.append(
                (
                    [
                        page_from_corners(img, quad, layout, side)
                        for img, quad, side in zip(
                            sources, corners, ("left", "right"), strict=True
                        )
                    ],
                    True,
                )
            )
    elif len(images) == 2:
        with contextlib.suppress(ValueError):
            attempts.append(
                (
                    [
                        straighten_page(images[0], layout, "left"),
                        straighten_page(images[1], layout, "right"),
                    ],
                    True,
                )
            )
    for prepare in (straighten, orient) if corners is None else ():
        with contextlib.suppress(ValueError):
            attempts.append(([prepare(img, layout) for img in images], False))
    for pages, separate in attempts:
        joined = _join(pages)
        # The left page sets the height, so it keeps its width.
        split = pages[0].shape[1] if separate else None
        try:
            cells = cut_cells(joined, layout, strips, columns, split=split)
        except ValueError:
            continue
        # One image per photo: a photo's two pages (corners placed) joined.
        return cells, pages if len(pages) == len(images) else [joined]
    return None


def _scale(strip: np.ndarray) -> float:
    return min(1.0, SNIPPET_WIDTH / strip.shape[1])


def _snippet(strip: np.ndarray) -> str:
    """A row as photographed: JPEG, base64, at most SNIPPET_WIDTH wide."""
    if strip.shape[1] > SNIPPET_WIDTH:
        scale = _scale(strip)
        strip = cv2.resize(
            strip,
            (SNIPPET_WIDTH, max(1, round(strip.shape[0] * scale))),
            interpolation=cv2.INTER_AREA,
        )
    ok, data = cv2.imencode(".jpg", strip, [cv2.IMWRITE_JPEG_QUALITY, 75])
    return base64.b64encode(data.tobytes()).decode() if ok else ""


def _page_image(page: np.ndarray) -> str:
    """A straightened photo for the logbook archive, cleaned to look like a
    flat scan (cleanup.py): JPEG, base64, its longest side at most
    PAGE_MAX_SIDE."""
    page = cleanup.clean(page)
    scale = PAGE_MAX_SIDE / max(page.shape[:2])
    if scale < 1:
        page = cv2.resize(
            page,
            (round(page.shape[1] * scale), round(page.shape[0] * scale)),
            interpolation=cv2.INTER_AREA,
        )
    ok, data = cv2.imencode(".jpg", page, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return base64.b64encode(data.tobytes()).decode() if ok else ""


def _book(
    payload: dict[str, Any], reader: Any, context: dict[str, Any]
) -> tuple[int, dict[str, Any], dict[Any, np.ndarray]]:
    """(HTTP status, body, cells) for one logbook's photos."""
    layout = LAYOUTS.get(payload.get("layout", ""))
    if layout is None:
        return 422, {"error": "unknown-layout"}, {}
    photos = payload.get("photos") or []
    if not 1 <= len(photos) <= MAX_PHOTOS:
        return 422, {"error": "photo-count"}, {}
    try:
        images = [
            _photo(p) for p in sorted(photos, key=lambda p: p.get("slot") != "left")
        ]
    except (KeyError, binascii.Error, UnidentifiedImageError, OSError, ValueError):
        return 422, {"error": "bad-photo"}, {}
    try:
        corners = corners_of(sorted(photos, key=lambda p: p.get("slot") != "left"))
    except (TypeError, ValueError):
        return 422, {"error": "bad-corners"}, {}
    strips: dict[int, np.ndarray] = {}
    columns: dict[str, tuple[int, int]] = {}
    found = _cells(images, layout, strips, columns, corners)
    if found is None:
        return 422, {"error": "logbook-not-found"}, {}
    cells, pages = found
    read_rows = read_pilot if layout.name.startswith("pilot") else read_airframe
    rows = read_rows(reader, cells, layout.rows, context)
    for row in rows:
        strip = strips[row["row"]]
        scale = _scale(strip)
        row["snippet_jpeg_b64"] = _snippet(strip)
        # Where each field's cell is in the snippet (pixels), to show it alone.
        row["columns"] = {
            field: [round(x0 * scale), round(x1 * scale)]
            for field, (x0, x1) in columns.items()
        }
    # One straightened image per photo, in the photos' order (left first).
    body = {"rows": rows, "pages": [_page_image(p) for p in pages]}
    if corners is not None:
        body["corners"] = True  # used: an older reader leaves this out
    return 200, body, cells


def read(payload: dict[str, Any], reader: Any) -> tuple[int, dict[str, Any]]:
    """(HTTP status, JSON body) for one /read request: one logbook
    ({"layout", "photos", "context"} -> {"rows"}), or both read together
    ({"books": {"airframe": {...}, "pilot": {...}}, "context": {"airframe":
    ..., "pilot": ...}} -> {"airframe": {"rows"} | {"error"}, "pilot": ...,
    "links": [[airframe row, pilot row], ...]})."""
    if "books" not in payload:
        status, body, _cells_read = _book(payload, reader, payload.get("context") or {})
        return status, body
    books = payload.get("books") or {}
    context = payload.get("context") or {}
    out: dict[str, Any] = {"links": []}
    cells: dict[str, dict[Any, np.ndarray]] = {}
    airframe_rows: list[dict[str, Any]] = []
    if books.get("airframe"):
        status, body, cells["airframe"] = _book(
            books["airframe"], reader, context.get("airframe") or {}
        )
        out["airframe"] = body
        airframe_rows = body.get("rows", [])
    if books.get("pilot"):
        # The airframe page's rows date and link the pilot page's.
        pilot_context = dict(context.get("pilot") or {})
        pilot_context["aircraft_flights"] = [
            *(pilot_context.get("aircraft_flights") or []),
            *joint.as_aircraft_flights(airframe_rows),
        ]
        status, body, cells["pilot"] = _book(books["pilot"], reader, pilot_context)
        out["pilot"] = body
        if airframe_rows and "rows" in body:
            out["links"] = joint.settle(
                reader, airframe_rows, body["rows"], cells["airframe"], cells["pilot"]
            )
    if not ({"airframe", "pilot"} & set(out)):
        return 422, {"error": "no-book"}
    return 200, out


def counter(payload: dict[str, Any], _reader: Any) -> tuple[int, dict[str, Any]]:
    """(HTTP status, JSON body) for one /counter request."""
    previous = payload.get("previous")
    if previous is not None and (
        isinstance(previous, bool)
        or not isinstance(previous, int | float)
        or not math.isfinite(previous)
    ):
        return 422, {"error": "bad-previous"}
    try:
        image = _photo(payload.get("photo") or {})
    except (
        KeyError,
        TypeError,
        binascii.Error,
        UnidentifiedImageError,
        OSError,
        ValueError,
    ):
        return 422, {"error": "bad-photo"}
    return read_counter(image, None if previous is None else float(previous))


ROUTES = {"/read": read, "/counter": counter}


class Handler(BaseHTTPRequestHandler):
    server_version = "openhangar-reader"

    def _send(self, status: int, body: dict[str, Any]) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if self.path == "/health":
            self._send(200, {"ready": State.reader is not None, "error": State.error})
        else:
            self._send(404, {"error": "not-found"})

    def do_POST(self) -> None:
        route = ROUTES.get(self.path)
        if route is None:
            self._send(404, {"error": "not-found"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= MAX_BODY:
            self._send(413, {"error": "too-large"})
            return
        try:
            payload = json.loads(self.rfile.read(length))
        except ValueError:
            self._send(400, {"error": "bad-json"})
            return
        if not isinstance(payload, dict):
            self._send(400, {"error": "bad-json"})
            return
        # /counter reads with its own small classifier, not the downloaded model.
        if State.reader is None and route is not counter:
            self._send(503, {"error": "model-not-ready"})
            return
        with State.lock:
            status, body = route(payload, State.reader)
        self._send(status, body)

    def log_message(self, fmt: str, *args: Any) -> None:
        log.info("%s %s", self.address_string(), fmt % args)


def env_int(name: str, default: int, low: int, high: int) -> int:
    """The whole number in environment variable `name`, kept within
    [low, high]; unset or not a number, `default` (with a warning for the
    latter) rather than a container that won't start."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        log.warning("%s=%r is not a whole number, using %d", name, raw, default)
        return default
    clamped = min(max(value, low), high)
    if clamped != value:
        log.warning("%s=%d is out of range, using %d", name, value, clamped)
    return clamped


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    model_dir = Path(os.environ.get("OPENHANGAR_READER_MODEL_DIR", "/models"))
    threads = env_int("OPENHANGAR_READER_THREADS", os.cpu_count() or 2, 1, 256)
    port = env_int("OPENHANGAR_READER_PORT", 8080, 1, 65535)
    threading.Thread(target=load, args=(model_dir, threads), daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()  # nosec B104 - container service


if __name__ == "__main__":
    main()
