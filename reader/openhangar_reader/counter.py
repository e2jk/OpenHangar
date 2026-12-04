"""An aircraft hour counter (Hobbs / tach) from a photo (#641).

POST /counter {"photo": {"jpeg_b64": "..."}, "previous": 1234.5 | null,
               "kind": "flight" | "engine"}
  -> 200 {"value": 1236.1, "text": "12361",
          "candidates": [{"value": 1236.1, "score": -0.42}, ...]}
  -> 422 {"error": "no-counter" | "bad-photo" | "bad-previous"}

The photo shows one mechanical counter: a row of rolling drums, light
digits on dark drums, the last one the tenths (often another colour: a
dark or red digit on a light drum). Steps:

1. The drums: rows of light, digit-sized shapes (MSER regions) of one
   size, evenly spaced on one line, each the nearest shape to the previous
   one and apart from it (a word's letters almost touch, so a line of
   panel text is no row), at least MIN_DIGITS drums long (one may be
   hidden by the instrument's needle).
2. Each drum's digit is cut out as dark ink on white. A row is cut two
   ways: the whole hours from its dark drums and the tenths from the
   light drum right of them (found by its brightness: the digit on it is
   dark or red, the darkest colour channel making red dark); and, as
   found, every drum's digit plus one more place on the right for a
   tenths drum not found as a light shape (at least MIN_FOUND drums: a
   short row of panel text is not read).
3. Each digit is classified (digits.py: a printed-digit classifier,
   trained on rendered fonts only). The last digit is tenths. With
   `previous`, the value is the reading from `previous` to `previous` +
   MAX_STEP hours whose digits the classifier finds likeliest, less a
   prior against a large step; its last digits are compared with
   the drums read, so a leading drum hidden or not found doesn't matter.
   Without it, the likeliest digit on each drum. Of several rows, one
   with its tenths drum found by brightness wins, then the best score per
   digit. No row: 422 "no-counter" (a fuel gauge, a blurred photo).

`candidates`: distinct values, best first, at most MAX_CANDIDATES (score:
the summed log-probability of the digits). `text`: the likeliest digit on
each drum of the kept row. `kind` is accepted for the caller's
bookkeeping; both counters are read the same way. A reading is a
suggestion to confirm, not a value to record unseen: on real cockpit
photos the tenths drum, often half rolled, is the least reliable digit.
"""

from typing import Any

import cv2
import numpy as np

from .digits import log_probs

MAX_STEP = 24.0  # hours: the most a counter can plausibly have moved
STEP_PRIOR = 0.5  # log-prob per hour moved since `previous`: a flight
# moves the counter an hour or two, so a doubtful drum reads as the nearer value
MAX_CANDIDATES = 5
MAX_DRUMS = 8
MAX_ROWS = 6  # rows of digit shapes read
MIN_DIGITS = 3  # drums needed to call a row of digit shapes a counter
MIN_FOUND = 4  # drums found and digits read in a row cut as found, at least
MIN_GAP = 0.2  # digit heights between two drums' digits, at least
PITCH_TOLERANCE = 0.2  # drums are evenly spaced; letters of a word are not
MIN_PITCH, MAX_PITCH = 0.8, 1.6  # drum pitch, in digit heights
WORK_SIDE = 1600  # px: the photo's longer side while looking for the drums
SOLID_FACE = 0.5  # of a light drum's bounding box its light face fills, at least
LIGHT_DRUM = 50  # grey levels between the darkest and lightest drum, at least

Box = tuple[int, int, int, int]  # x0, y0, x1, y1
Row = list[tuple[int, Box]]  # (drum index, digit shape), left to right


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


def tenths_digit(
    darkest: np.ndarray, place: Box, pitch: float, digit_h: float
) -> np.ndarray | None:
    """The digit on a light drum (dark or red) around `place`, as dark ink
    on white, cropped to it; None if no light drum or no digit-high mark
    on it is there."""
    cx, cy = (place[0] + place[2]) / 2, (place[1] + place[3]) / 2
    x0, x1 = int(max(0, cx - 0.8 * pitch)), int(max(0, cx + 0.8 * pitch))
    y0, y1 = int(max(0, cy - 1.3 * digit_h)), int(max(0, cy + 1.3 * digit_h))
    window = np.ascontiguousarray(darkest[y0:y1, x0:x1])
    if min(window.shape) < 3:
        return None
    _t, bright = cv2.threshold(window, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    count, labels, stats, _c = cv2.connectedComponentsWithStats(bright)
    drums = [
        i
        for i in range(1, count)
        if stats[i, 3] >= 0.8 * digit_h
        and stats[i, 2] >= 0.3 * pitch
        # A drum's face, mostly light (a light letter is strokes).
        and stats[i, cv2.CC_STAT_AREA] >= SOLID_FACE * stats[i, 2] * stats[i, 3]
    ]
    if not drums:
        return None
    drum_id = max(drums, key=lambda i: stats[i, cv2.CC_STAT_AREA])
    dx, dy, dw, dh = stats[drum_id, :4]
    drum = window[dy : dy + dh, dx : dx + dw]
    # The drum's face with the digit's holes filled in.
    face = (labels[dy : dy + dh, dx : dx + dw] == drum_id).astype(np.uint8)
    outline, _h = cv2.findContours(face, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    cv2.drawContours(face, outline, -1, 1, thickness=cv2.FILLED)
    level, _b = cv2.threshold(
        drum[face > 0].reshape(-1, 1), 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU
    )
    dark = ((drum <= level) & (face > 0)).astype(np.uint8)
    count, labels, stats, _c = cv2.connectedComponentsWithStats(dark)
    marks = [
        i
        for i in range(1, count)
        if stats[i, 1] > 1  # not cut by the face's edge: a digit rolling in
        and stats[i, 1] + stats[i, 3] < dh - 1
        and stats[i, 3] >= 0.35 * digit_h
        and stats[i, cv2.CC_STAT_AREA] > 20
    ]
    if not marks:
        return None
    tallest = max(marks, key=lambda i: stats[i, 3])
    top, bottom = stats[tallest, 1], stats[tallest, 1] + stats[tallest, 3]
    left, right = stats[tallest, 0], stats[tallest, 0] + stats[tallest, 2]
    # The digit: the tallest mark and the parts of a broken stroke over or
    # under it (centred within its width: not a mark beside it).
    mask = np.isin(
        labels,
        [
            i
            for i in marks
            if stats[i, 1] < bottom
            and stats[i, 1] + stats[i, 3] > top
            and left <= stats[i, 0] + stats[i, 2] / 2 <= right
        ],
    )
    ys, xs = np.nonzero(mask)
    crop = mask[ys.min() : ys.max() + 1, xs.min() : xs.max() + 1]
    return np.where(crop, 0, 255).astype(np.uint8)


def split_digits(
    gray: np.ndarray, darkest: np.ndarray, places: list[Box], pitch: float
) -> list[np.ndarray] | None:
    """A row's whole hours from its dark drums, then its tenths from the
    first light drum right of them (else one drum right of the last dark
    one); None without at least MIN_DIGITS - 1 hours and a tenths digit."""
    brightness = []
    for x0, y0, x1, y1 in places:
        cx = (x0 + x1) / 2
        cell = gray[
            y0:y1, int(max(0, cx - 0.4 * pitch)) : int(max(0, cx + 0.4 * pitch))
        ]
        brightness.append(float(np.median(cell)) if cell.size else 0.0)
    lo, hi = min(brightness), max(brightness)
    light = [hi - lo > LIGHT_DRUM and b > (lo + hi) / 2 for b in brightness]
    hours = []
    for place, is_light in zip(places, light, strict=True):
        cut = None if is_light else digit_ink(darkest, place, pitch)
        if cut is not None and cut[1]:  # light on a dark drum
            hours.append((place, cut[0]))
    if len(hours) < MIN_DIGITS - 1:
        return None
    digit_h = float(np.median([d.shape[0] for _p, d in hours]))
    last = hours[-1][0]
    after = [
        p
        for p, is_light in zip(places, light, strict=True)
        if is_light and p[0] > last[0]
    ]
    step = round(pitch)
    place = after[0] if after else (last[0] + step, last[1], last[2] + step, last[3])
    tenths = tenths_digit(darkest, place, pitch, digit_h)
    if tenths is None:
        return None
    return [d for _p, d in hours] + [tenths]


def row_crops(image: np.ndarray) -> list[tuple[bool, list[np.ndarray]]]:
    """Each candidate drum row's digits, likeliest row first (at most
    MAX_ROWS rows, each cut both ways: True for its tenths found on a light
    drum). Rows are found on a smaller copy, digits cut from the photo
    itself, darkest channel: a coloured (red) digit on a white drum is then
    as dark as a black one."""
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
        pitch = _pitch(row) * scale
        split = split_digits(gray, darkest, places, pitch)
        if split is not None:
            out.append((True, split))
        if row[-1][0] + 1 < MIN_FOUND:
            continue
        digits = row_digits(darkest, places, pitch)
        if len(digits) >= MIN_FOUND:
            out.append((False, digits))
    return out


# ── 2. Readings ────────────────────────────────────────────────────────────


def readings(lp: np.ndarray, previous: float | None) -> list[tuple[float, float]]:
    """(score, value) of a row's likeliest readings, best first, from its
    digits' log-probabilities (`lp`, one row per drum, the last tenths).
    With `previous`: each value from `previous` to `previous` + MAX_STEP,
    its last digits against the drums read (missing leading drums as 0),
    less STEP_PRIOR per hour moved. Without: the likeliest digit on each
    drum, then that with one drum's next likeliest digit."""
    n = len(lp)
    if previous is not None:
        start = round(previous * 10)
        scored = []
        for tenths in range(start, start + round(MAX_STEP * 10) + 1):
            text = str(tenths).zfill(n)[-n:]
            score = float(sum(lp[i, int(c)] for i, c in enumerate(text)))
            scored.append((score - STEP_PRIOR * (tenths - start) / 10, tenths / 10))
        return sorted(scored, reverse=True)[:MAX_CANDIDATES]
    order = np.argsort(-lp, axis=1)
    best = order[:, 0]
    top = float(lp[np.arange(n), best].sum())
    out = [(top, int("".join(map(str, best))) / 10)]
    for i in range(n):
        alt = best.copy()
        alt[i] = order[i, 1]
        score = top - float(lp[i, best[i]]) + float(lp[i, alt[i]])
        out.append((score, int("".join(map(str, alt))) / 10))
    return sorted(out, reverse=True)[:MAX_CANDIDATES]


def read_counter(
    image: np.ndarray, previous: float | None
) -> tuple[int, dict[str, Any]]:
    """(HTTP status, body) for one counter photo."""
    best: tuple[tuple[bool, float], dict[str, Any]] | None = None
    for split, digits in row_crops(image):
        lp = log_probs(digits)
        found = readings(lp, previous)
        key = (split, found[0][0] / len(digits))
        if best is None or key > best[0]:
            best = (
                key,
                {
                    "value": found[0][1],
                    "text": "".join(str(d) for d in lp.argmax(axis=1)),
                    "candidates": [
                        {"value": value, "score": round(score, 3)}
                        for score, value in found
                    ],
                },
            )
    if best is None:
        return 422, {"error": "no-counter"}
    return 200, best[1]
