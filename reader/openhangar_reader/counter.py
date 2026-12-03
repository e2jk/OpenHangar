"""An aircraft hour counter (Hobbs / tach) from a photo (#641).

POST /counter {"photo": {"jpeg_b64": "..."}, "previous": 1234.5 | null,
               "kind": "flight" | "engine"}
  -> 200 {"value": 1236.1 | null, "text": "12361",
          "candidates": [{"value": 1236.1, "score": -0.42}, ...]}
  -> 422 {"error": "no-counter" | "bad-photo" | "bad-previous"}

The photo shows one mechanical counter: a row of rolling drums, light
digits on dark drums, the last one the tenths (often another colour: a
dark or red digit on a light drum). Steps:

1. The drums: rows of light, digit-sized shapes (MSER regions) of one
   size, evenly spaced on one line, each the nearest shape to the previous
   one and apart from it (a word's letters almost touch, so a line of
   panel text is no row), at least MIN_DIGITS drums long (one may be
   hidden by the instrument's needle). One more place on the right is
   tried for a tenths drum not found as a light shape, unless the row
   already ends with a dark digit on a light drum.
2. Each drum's digit is cut out (either polarity, darkest colour channel
   so a red digit is dark) as dark ink on white and the digits are set
   side by side: the handwriting model reads that far better than the
   drums as photographed. A row the model reads freely as mostly letters
   is dropped; the others are read digits only. The free reading, it
   without a partly rolled first or last drum, and (with `previous`) the
   plausible values close to one of those are scored by the model, digit
   by digit.
3. The last digit is tenths. With `previous`, readings from `previous` to
   `previous` + MAX_STEP hours rank before any other (a small prior
   favouring a smaller step), and `value` is null when none is; without
   it, the best-scoring reading wins. Of several rows, the one with a
   plausible reading and the best score per digit is kept. No row: 422
   "no-counter" (a fuel gauge, a blurred photo).

`candidates`: distinct values, best first, at most MAX_CANDIDATES (score:
the model's log-probability). `text`: the model's free reading of the kept
row. `kind` is accepted for the caller's bookkeeping; both counters are
read the same way. A reading is a suggestion to confirm, not a value to
record unseen: on real cockpit photos the tenths drum, often half rolled,
is the least reliable digit.
"""

from typing import Any

import cv2
import numpy as np
from PIL import Image

DIGITS = "0123456789"
MAX_STEP = 24.0  # hours: the most a counter can plausibly have moved
STEP_PRIOR = 0.1  # log-prob per hour moved since `previous`
MAX_CANDIDATES = 5
MAX_DRUMS = 8
NEAR = 2  # edit distance from the free reading for a plausible value to be scored
MAX_SCORED = 40  # model scorings per row, at most
MAX_ROWS = 6  # rows of digit shapes the model reads
MIN_DIGITS = 4  # drums needed to call a row of digit shapes a counter
MIN_GAP = 0.2  # digit heights between two drums' digits, at least
PITCH_TOLERANCE = 0.2  # drums are evenly spaced; letters of a word are not
MIN_PITCH, MAX_PITCH = 0.8, 1.6  # drum pitch, in digit heights
WORK_SIDE = 1600  # px: the photo's longer side while looking for the drums
MIN_DIGIT_SHARE = 0.5  # of the row's unconstrained reading, for a row of digits
DIGIT_HEIGHT = 64  # px: each digit's height in the image the model reads

Box = tuple[int, int, int, int]  # x0, y0, x1, y1
Row = list[tuple[int, Box]]  # (drum index, digit shape), left to right


def _dist(a: str, b: str) -> int:
    """Levenshtein distance."""
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


# ── 1. The drums ───────────────────────────────────────────────────────────


def shrink(image: np.ndarray) -> np.ndarray:
    """The photo at most WORK_SIDE on its longer side."""
    scale = WORK_SIDE / max(image.shape[:2])
    if scale >= 1:
        return image
    return cv2.resize(
        image,
        (round(image.shape[1] * scale), round(image.shape[0] * scale)),
        interpolation=cv2.INTER_AREA,
    )


def _cx(b: Box) -> float:
    return (b[0] + b[2]) / 2


def _cy(b: Box) -> float:
    return (b[1] + b[3]) / 2


def digit_shapes(gray: np.ndarray) -> list[Box]:
    """Light, digit-sized, upright shapes (MSER regions: a digit stays a
    region of its own even where it touches a drum's edge)."""
    side = max(gray.shape)
    mser = cv2.MSER_create(
        delta=5,
        min_area=round((0.006 * side) ** 2),
        max_area=round((0.06 * side) ** 2),
    )
    regions, _boxes = mser.detectRegions(255 - gray)  # light shapes on dark
    shapes: set[Box] = set()
    for points in regions:
        x, y, bw, bh = cv2.boundingRect(points)
        if not 0.012 * side <= bh <= 0.08 * side:
            continue
        if not 1.15 <= bh / bw <= 3.6:  # upright; a "1" is narrow
            continue
        if not 0.2 * bw * bh <= len(points) <= 0.85 * bw * bh:  # strokes, not a bar
            continue
        shapes.add((x, y, x + bw, y + bh))
    # Nested regions of one digit: the largest stands for them.
    out: list[Box] = []
    for s in sorted(shapes, key=lambda b: -(b[2] - b[0]) * (b[3] - b[1])):
        cx, cy = (s[0] + s[2]) / 2, _cy(s)
        if not any(o[0] <= cx <= o[2] and o[1] <= cy <= o[3] for o in out):
            out.append(s)
    return out


def _on_line(row: Row, s: Box) -> bool:
    """`s` is right of the row's last shape, of its size, on the row's line
    (a photo is seldom quite level)."""
    first, cur = row[0][1], row[-1][1]
    h = cur[3] - cur[1]
    dx = _cx(s) - _cx(cur)
    slope = (_cy(cur) - _cy(first)) / (_cx(cur) - _cx(first)) if len(row) > 1 else 0.0
    level = abs(_cy(s) - _cy(cur) - slope * dx) < (0.25 if len(row) > 1 else 0.45) * h
    return dx > 0 and level and 0.8 <= (s[3] - s[1]) / h <= 1.25


def _apart(cur: Box, s: Box, pitch: float | None) -> int:
    """How many drums right of `cur` the shape `s` is (0: it isn't a next
    drum). Drums leave a gap between digits (a word's letters almost
    touch), and are evenly spaced; one may be hidden (by the needle, a
    reflection)."""
    h = cur[3] - cur[1]
    gap = s[0] - cur[2]
    if gap < MIN_GAP * h:
        return 0
    if pitch is None:
        return (
            1
            if gap <= 1.0 * h and MIN_PITCH <= (_cx(s) - _cx(cur)) / h <= MAX_PITCH
            else 0
        )
    for steps in (1, 2):
        if abs(_cx(s) - _cx(cur) - steps * pitch) <= PITCH_TOLERANCE * pitch:
            return steps
    return 0


def _row_from(start: Box, shapes: list[Box]) -> Row:
    """The drums in a row from `start`: each the nearest shape to the right
    on its line, at most one drum hidden."""
    row: Row = [(0, start)]
    pitch: float | None = None
    skipped = False
    while row[-1][0] + 1 < MAX_DRUMS:
        line = [s for s in shapes if _on_line(row, s)]
        if not line:
            break
        nxt = min(line, key=lambda s: s[0])
        steps = _apart(row[-1][1], nxt, pitch)
        if not steps or (steps == 2 and skipped):
            break
        if pitch is None:
            pitch = _cx(nxt) - _cx(start)
        skipped = skipped or steps == 2
        row.append((row[-1][0] + steps, nxt))
    return row


def drum_rows(shapes: list[Box]) -> list[Row]:
    """Rows of drums, at least MIN_DIGITS long, longest first, none sharing
    a shape."""
    rows = sorted(
        (_row_from(s, shapes) for s in shapes),
        key=lambda r: (-r[-1][0], r[0][1][0]),
    )
    out: list[Row] = []
    used: set[Box] = set()
    for row in rows:
        boxes = {b for _i, b in row}
        if row[-1][0] + 1 < MIN_DIGITS or used & boxes:
            continue
        out.append(row)
        used |= boxes
    return out


def _pitch(row: Row) -> float:
    (i0, first), (i1, last) = row[0], row[-1]
    return (_cx(last) - _cx(first)) / (i1 - i0)


def drum_places(row: Row) -> list[Box]:
    """Every drum's place, left to right: the digit shapes found, hidden
    drums where the pitch puts them, and one more place on the right, for
    a tenths drum not found as a digit shape (see `row_digits`)."""
    first, (i1, last) = row[0][1], row[-1]
    pitch = _pitch(row)
    slope = (_cy(last) - _cy(first)) / (_cx(last) - _cx(first))
    h = round(float(np.median([b[3] - b[1] for _i, b in row])))
    w = round(float(np.median([b[2] - b[0] for _i, b in row])))
    found = dict(row)
    places = []
    for i in range(i1 + 2):
        if i in found:
            places.append(found[i])
            continue
        x = round(_cx(first) + i * pitch - w / 2)
        y = round(_cy(first) + slope * i * pitch - h / 2)
        places.append((x, y, x + w, y + h))
    return places


def _ink(binary: np.ndarray, light: bool, h: int, pitch: float) -> np.ndarray | None:
    """The digit's pixels in a drum's thresholded cell (light = 255, the
    drum's centre in the middle): light strokes on a dark drum, or dark
    strokes inside a light drum's face."""
    ch, cw = binary.shape
    band = (cw / 2 - 0.2 * pitch, cw / 2 + 0.2 * pitch)
    ink, sides = binary, (-1, cw + 1)
    if not light:
        count, labels, stats, _c = cv2.connectedComponentsWithStats(binary)
        if count < 2:
            return None
        face = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
        x, y, fw, fh = stats[face][:4]
        inside = np.zeros_like(binary)
        x0, x1 = x + fw // 10, x + fw - fw // 10
        inside[y + fh // 10 : y + fh - fh // 10, x0:x1] = 255
        ink, sides = cv2.bitwise_and(255 - binary, inside), (x0, x1)
    count, labels, stats, _c = cv2.connectedComponentsWithStats(ink)
    keep = [
        i
        for i in range(1, count)
        if 0.35 * h <= stats[i][3] < 0.95 * ch  # digit-high, not the drum's edge
        and stats[i][0] < band[1]
        and stats[i][0] + stats[i][2] > band[0]
        # Not a light drum's face, nor its edge.
        and not (
            stats[i][2] > 0.7 * pitch and stats[i][4] > 0.75 * stats[i][2] * stats[i][3]
        )
        and stats[i][0] > sides[0]
        and stats[i][0] + stats[i][2] < sides[1]
    ]
    if not keep:
        return None
    if not light:  # on a light drum, digits half rolled in or out: the main one
        keep = [max(keep, key=lambda i: stats[i][cv2.CC_STAT_AREA])]
    mask = np.isin(labels, keep)
    ys = np.nonzero(mask.any(axis=1))[0]
    if ys[-1] + 1 - ys[0] < 0.5 * h:  # a fragment, not a digit
        return None
    return mask.astype(np.uint8)


def digit_ink(
    gray: np.ndarray, place: Box, pitch: float
) -> tuple[np.ndarray, bool] | None:
    """The digit at a drum's place as dark ink on white, cropped to it, and
    whether it was light on a dark drum (else dark on a light drum); None
    if nothing digit-sized is there."""
    x0, y0, x1, y1 = place
    h, cx, cy = y1 - y0, (x0 + x1) / 2, (y0 + y1) / 2
    top, left = max(0, round(cy - 0.65 * h)), max(0, round(cx - 0.42 * pitch))
    bottom, right = round(cy + 0.65 * h), round(cx + 0.42 * pitch)
    cell = np.ascontiguousarray(gray[top:bottom, left:right])
    if min(cell.shape) < 3:
        return None
    cell = cv2.medianBlur(cell, 3)
    _t, binary = cv2.threshold(cell, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    for light in (True, False):
        mask = _ink(binary, light, h, pitch)
        if mask is not None:
            break
    else:
        return None
    ys, xs = np.nonzero(mask)
    # The photo's own grey levels (smoother strokes than the threshold),
    # ink dark, everything off the digit white.
    shade = cv2.normalize(cell, None, 0, 255, cv2.NORM_MINMAX)
    if light:
        shade = 255 - shade
    near = cv2.dilate(mask, np.ones((3, 3), np.uint8)) > 0
    digit: np.ndarray = np.where(near, shade, 255).astype(np.uint8)
    return digit[ys.min() : ys.max() + 1, xs.min() : xs.max() + 1], light


def row_digits(gray: np.ndarray, places: list[Box], pitch: float) -> list[np.ndarray]:
    """The digits read at a row's places. The place after the last found
    drum counts only if that drum isn't already a dark digit on a light
    drum (the tenths, in another colour), and only for a digit as tall as
    the others (not a small "1/10" mark printed beside the drums)."""
    cut = [digit_ink(gray, p, pitch) for p in places]
    last_found, extra = cut[-2], cut[-1]
    digits = [c[0] for c in cut[:-1] if c is not None]
    if extra is None or (last_found is not None and not last_found[1]):
        return digits
    tall = float(np.median([d.shape[0] for d in digits])) if digits else 0.0
    return digits + [extra[0]] if extra[0].shape[0] >= 0.75 * tall else digits


def number_image(digits: list[np.ndarray]) -> Image.Image:
    """The digits side by side, evenly spaced, on white."""
    size = DIGIT_HEIGHT
    parts = []
    for d in digits:
        width = max(1, round(d.shape[1] * size / d.shape[0]))
        parts += [
            cv2.resize(d, (width, size), interpolation=cv2.INTER_AREA),
            np.full((size, size // 4), 255, np.uint8),
        ]
    line = np.hstack(parts[:-1])
    pad = size // 4
    return Image.fromarray(
        cv2.copyMakeBorder(line, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=255)
    )


def row_images(image: np.ndarray) -> list[Image.Image]:
    """Each candidate drum row of the photo as a number to read, likeliest
    first (at most MAX_ROWS). Rows are found on a smaller copy, digits cut
    from the photo itself, darkest channel: a coloured (red) digit on a
    white drum is then as dark as a black one."""
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    darkest = image.min(axis=2) if image.ndim == 3 else image
    small = shrink(gray)
    scale = gray.shape[0] / small.shape[0]
    out = []
    for row in drum_rows(digit_shapes(small))[:MAX_ROWS]:
        places: list[Box] = [
            (round(a * scale), round(b * scale), round(c * scale), round(d * scale))
            for a, b, c, d in drum_places(row)
        ]
        digits = row_digits(darkest, places, _pitch(row) * scale)
        if len(digits) >= MIN_DIGITS:
            out.append(number_image(digits))
    return out


# ── 2. Readings ────────────────────────────────────────────────────────────


def value_of(text: str) -> float:
    """The counter's value: the last drum is tenths."""
    return int(text) / 10


def plausible(value: float, previous: float | None) -> bool:
    return previous is None or previous - 1e-6 <= value <= previous + MAX_STEP + 1e-6


def candidate_texts(free: str, previous: float | None) -> list[str]:
    """Texts worth scoring: the free reading, it without a partly rolled
    first or last drum, and (with `previous`) each plausible value close
    enough to one of those (leading zeros aside), written with as many
    drums as were read."""
    bases = [free]
    if len(free) > 2:
        bases += [free[1:], free[:-1]]
    texts = list(bases)
    if previous is not None:
        start = round(previous * 10)
        near = []
        for tenths in range(start, start + round(MAX_STEP * 10) + 1):
            digits = str(tenths)
            d = min(_dist(digits, b.lstrip("0") or "0") for b in bases)
            if d <= NEAR:
                near.append((d, tenths, digits.zfill(len(free))))
        texts += [t for _d, _v, t in sorted(near)]
    unique = list(dict.fromkeys(t for t in texts if t))
    return unique[:MAX_SCORED]


# ── 3. Ranking ─────────────────────────────────────────────────────────────


def rank(
    scored: list[tuple[float, str]], previous: float | None
) -> tuple[float | None, list[dict[str, Any]]]:
    """(value, candidates): plausible readings before the others, each by
    score; one entry per value (its best score)."""

    def prior(text: str) -> float:
        """Log-prior of a reading: a counter seldom moves far between two
        readings (STEP_PRIOR per hour moved)."""
        if previous is None:
            return 0.0
        return -STEP_PRIOR * max(0.0, value_of(text) - previous)

    order = sorted(
        scored,
        key=lambda st: (
            not plausible(value_of(st[1]), previous),
            -(st[0] + prior(st[1])),
        ),
    )
    seen: set[float] = set()
    out: list[dict[str, Any]] = []
    for score, text in order:
        reading = value_of(text)
        if reading in seen:
            continue
        seen.add(reading)
        out.append({"value": reading, "score": round(score, 3)})
        if len(out) == MAX_CANDIDATES:
            break
    best: float | None = out[0]["value"] if out else None
    return (best if best is not None and plausible(best, previous) else None), out


def read_row(
    reader: Any, number: Image.Image, previous: float | None
) -> dict[str, Any] | None:
    """{"value", "text", "candidates"} for one row; None if it isn't a
    number (read freely, it is mostly not digits: a line of text)."""
    anything = reader.read(number, None, max_len=MAX_DRUMS + 4)
    if sum(c.isdigit() for c in anything) < MIN_DIGIT_SHARE * max(1, len(anything)):
        return None
    read = reader.read(number, DIGITS, max_len=MAX_DRUMS)
    free = "".join(c for c in read if c.isdigit())[:MAX_DRUMS]
    if not free:
        return None
    hidden = reader.encode(number)
    # Scored as separate digits ("1 9 7 9 1"), as the model reads drums set
    # apart: its likeliest reading is digit by digit, not "1979" "1".
    scored = [
        (reader.score(hidden, " ".join(t)), t) for t in candidate_texts(free, previous)
    ]
    value, candidates = rank(scored, previous)
    return {"value": value, "text": free, "candidates": candidates}


def read_counter(
    reader: Any, image: np.ndarray, previous: float | None
) -> tuple[int, dict[str, Any]]:
    """(HTTP status, body) for one counter photo: of the rows read, the one
    with a plausible value and the best score per digit."""
    best: tuple[tuple[bool, float], dict[str, Any]] | None = None
    for number in row_images(image):
        body = read_row(reader, number, previous)
        if body is None:
            continue
        top = body["candidates"][0]["score"] / len(body["text"])
        key = (body["value"] is not None, top)
        if best is None or key > best[0]:
            best = (key, body)
    if best is None:
        return 422, {"error": "no-counter"}
    return 200, best[1]
