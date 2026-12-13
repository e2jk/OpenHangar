"""Page geometry: from a photo to the ink of each table cell.

1. find the logbook in the photo and straighten it (perspective), upright;
2. fit the logbook model's column template to the ruled lines, per page of
   the spread (each half lies at its own angle);
3. place the model's rows on the regularly spaced ruled lines, aligned to
   the gaps between the handwritten lines;
4. cut each cell: the handwriting strokes whose centre lies inside it, with
   the printed ruling removed, on white.
"""

import contextlib
import itertools
from dataclasses import dataclass

import cv2
import numpy as np

# ── Logbook models ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Layout:
    """A logbook model: column boundaries on each page (any unit: only their
    proportions matter), the fields between them, and rows per page."""

    name: str
    left_bounds: tuple[int, ...]
    left_fields: dict[int, str]  # index of the column's right boundary -> field
    right_bounds: tuple[int, ...]
    right_fields: dict[int, str]
    rows: int
    # A printed row above the flight rows for totals carried forward from the
    # previous page ("Report / Overdracht"): ruled like the others, skipped.
    # On the left page, the right page, or both.
    carry_row: bool = False
    carry_row_left: bool | None = None  # None: as carry_row
    # Width of the spread the bounds were measured on: on a photo the
    # template's scale stays near page width / width (a template stretched
    # or squeezed far from that fits lines it shouldn't, upside down too).
    width: int | None = None
    # Where the first flight row starts, as a fraction of the straightened
    # page's height: breaks ties between row placements one row apart (a
    # ruled header above or a totals row below lines up as well as rows do).
    first_row: float | None = None

    def scale_range(self, page_width: int) -> tuple[float, float]:
        if self.width is None:
            return (0.3, 3.0)
        expected = page_width / self.width
        return (0.8 * expected, 1.25 * expected)


# The Belgian "carnet de route / reisdagboek" airframe logbook (17 rows a page).
AIRFRAME_BE = Layout(
    name="airframe-be",
    left_bounds=(75, 230, 504, 690, 873, 1056, 1210, 1366, 1521, 1917),
    left_fields={
        1: "date",
        2: "pilot",
        4: "from",
        5: "to",
        6: "takeoff",
        7: "landing",
        8: "duration",
    },
    right_bounds=(2022, 2089, 2174, 2377, 2566, 2946, 3210),
    right_fields={1: "pax", 2: "landings", 3: "flight", 4: "engine"},
    rows=17,
    carry_row=True,
)
# The usual EASA "Pilots Log Book" (FCL.050): 11 rows a page; the right
# page starts with a ruled row of totals brought forward.
PILOT_EASA = Layout(
    name="pilot-easa",
    left_bounds=(72, 240, 400, 562, 828, 1093, 1220, 1487, 1612, 1730, 1846),
    left_fields={
        1: "date",
        2: "type",
        3: "registration",
        4: "pic",
        5: "from",
        6: "departure",
        7: "to",
        8: "arrival",
        9: "night",
        10: "ifr",
    },
    right_bounds=(
        1916,
        2000,
        2048,
        2138,
        2276,
        2403,
        2521,
        2641,
        2765,
        2886,
        3000,
        3150,
    ),
    right_fields={
        1: "landings_day",
        2: "landings_night",
        3: "se",
        4: "me",
        5: "multi",
        6: "total",
        7: "capacity",
        8: "pic_time",
        9: "copilot",
        10: "dual",
        11: "instructor",
    },
    rows=11,
    carry_row=True,
    carry_row_left=False,
    width=3713,
    first_row=0.236,
)

LAYOUTS = {AIRFRAME_BE.name: AIRFRAME_BE, PILOT_EASA.name: PILOT_EASA}

# ── 1. Straighten ────────────────────────────────────────────────────────────


def order_corners(pts: np.ndarray) -> np.ndarray:
    """TL, TR, BR, BL."""
    s = pts.sum(axis=1)
    d = np.diff(pts, axis=1).ravel()
    return np.array(
        [pts[np.argmin(s)], pts[np.argmin(d)], pts[np.argmax(s)], pts[np.argmax(d)]],
        np.float32,
    )


def find_paper(img: np.ndarray, work: int = 1200) -> np.ndarray | None:
    """Corners of the largest bright, colourless region (the open logbook)."""
    scale = work / max(img.shape[:2])
    small = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    _, bright = cv2.threshold(hsv[:, :, 2], 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    paper = cv2.bitwise_and(bright, (hsv[:, :, 1] < 90).astype(np.uint8) * 255)
    k = cv2.getStructuringElement(cv2.MORPH_RECT, (15, 15))
    paper = cv2.morphologyEx(
        cv2.morphologyEx(paper, cv2.MORPH_CLOSE, k), cv2.MORPH_OPEN, k
    )
    contours, _ = cv2.findContours(paper, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None
    c = max(contours, key=cv2.contourArea)
    if cv2.contourArea(c) < 0.15 * small.shape[0] * small.shape[1]:
        return None
    hull = cv2.convexHull(c)
    peri = cv2.arcLength(hull, True)
    for eps in np.linspace(0.01, 0.08, 15):
        approx = cv2.approxPolyDP(hull, eps * peri, True)
        if len(approx) == 4:
            return order_corners(approx.reshape(4, 2).astype(np.float32) / scale)
    return order_corners(
        cv2.boxPoints(cv2.minAreaRect(hull)).astype(np.float32) / scale
    )


def warp(img: np.ndarray, quad: np.ndarray) -> np.ndarray:
    tl, tr, br, bl = quad
    w = int(max(np.linalg.norm(tr - tl), np.linalg.norm(br - bl)))
    h = int(max(np.linalg.norm(bl - tl), np.linalg.norm(br - tr)))
    dst = np.array([[0, 0], [w - 1, 0], [w - 1, h - 1], [0, h - 1]], np.float32)
    m = cv2.getPerspectiveTransform(quad.astype(np.float32), dst)
    return cv2.warpPerspective(
        img, m, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE
    )


def blur_score(img: np.ndarray) -> float:
    """Variance of the Laplacian at a fixed width: low means blurred (about
    160 for a shaken photo, 400+ for a sharp one)."""
    small = cv2.resize(img, (1600, max(1, int(1600 * img.shape[0] / img.shape[1]))))
    return float(
        cv2.Laplacian(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var()
    )


# ── 2-3. Grid ────────────────────────────────────────────────────────────────


def _line_mask(gray: np.ndarray, horizontal: bool) -> np.ndarray:
    binar = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 31, 12
    )
    h, w = gray.shape
    size = (max(w // 25, 20), 1) if horizontal else (1, max(h // 18, 20))
    return cv2.morphologyEx(
        binar, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, size)
    )


def _peaks(profile: np.ndarray, min_frac: float, min_gap: int) -> list[int]:
    """One position per drawn line (neighbouring rows/columns of one line merge)."""
    if profile.max() <= 0:
        return []
    idx = np.where(profile >= profile.max() * min_frac)[0]
    out: list[int] = []
    group: list[int] = []
    for i in idx:
        if group and i - group[-1] > min_gap:
            out.append(int(np.average(group, weights=profile[group])))
            group = []
        group.append(int(i))
    if group:
        out.append(int(np.average(group, weights=profile[group])))
    return out


def vertical_lines(page: np.ndarray) -> list[int]:
    gray = cv2.cvtColor(page, cv2.COLOR_BGR2GRAY)
    return _peaks(
        _line_mask(gray, False).sum(axis=0).astype(float),
        0.12,
        max(page.shape[1] // 400, 4),
    )


def fit_template(
    template: tuple[int, ...],
    detected: list[int],
    tol: float,
    scale: tuple[float, float] = (0.3, 3.0),
) -> list[int]:
    return _fit(template, detected, tol, scale)[1]


def _fit(
    template: tuple[int, ...],
    detected: list[int],
    tol: float,
    scale: tuple[float, float] = (0.3, 3.0),
) -> tuple[int, list[int]]:
    """The template's boundaries placed on a page: the scale/offset lining up
    the most template lines with detected ones; each then snaps to its
    detected line, or keeps its mapped position when that line was missed."""
    best: tuple[int, float, list[float]] | None = None
    for i in range(len(template)):
        for k in range(i + 1, len(template)):
            for j in range(len(detected)):
                for m in range(j + 1, len(detected)):
                    a = (detected[m] - detected[j]) / (template[k] - template[i])
                    if not scale[0] < a < scale[1]:
                        continue
                    b = detected[j] - a * template[i]
                    mapped = [a * x + b for x in template]
                    snapped = _snap(mapped, detected, tol)
                    inliers = sum(d is not None for d in snapped)
                    err = sum(
                        abs(d - x)
                        for x, d in zip(mapped, snapped, strict=True)
                        if d is not None
                    )
                    if best is None or (inliers, -err) > (best[0], -best[1]):
                        best = (inliers, err, mapped)
    if best is None:
        raise ValueError("no column template fit")
    snapped = _snap(best[2], detected, tol)
    return best[0], [
        int(d if d is not None else x) for x, d in zip(best[2], snapped, strict=True)
    ]


def _snap(mapped: list[float], detected: list[int], tol: float) -> list[int | None]:
    """Each mapped template line's detected line (within tol), one-to-one:
    a detected line is claimed by the nearest template line only, so a
    template squeezed onto a few dense lines doesn't count them twice."""
    pairs = sorted(
        (abs(x - d), i, d)
        for i, x in enumerate(mapped)
        for d in detected
        if abs(x - d) < tol
    )
    out: list[int | None] = [None] * len(mapped)
    used: set[int] = set()
    for _dist, i, d in pairs:
        if out[i] is None and d not in used:
            out[i] = d
            used.add(d)
    return out


def orient(page: np.ndarray, layout: "Layout") -> np.ndarray:
    """The spread the right way up: wider than tall, and the rotation where
    the logbook's column template fits the ruled lines best (the template is
    asymmetric, so upside down it lines up badly). No OCR needed."""
    return _oriented(page, layout)[1]


def _oriented(page: np.ndarray, layout: "Layout") -> tuple[int, np.ndarray]:
    """orient(), with how many of the layout's column lines it lined up."""
    if page.shape[0] > page.shape[1]:
        cands = [
            cv2.rotate(page, cv2.ROTATE_90_CLOCKWISE),
            cv2.rotate(page, cv2.ROTATE_90_COUNTERCLOCKWISE),
        ]
    else:
        cands = [page, cv2.rotate(page, cv2.ROTATE_180)]
    best = (-1, cands[0])
    for cand in cands:
        w = cand.shape[1]
        cols = vertical_lines(cand)
        tol = 0.012 * w
        score = 0
        for template, side in (
            (layout.left_bounds, [c for c in cols if c < w // 2]),
            (layout.right_bounds, [c for c in cols if c >= w * 0.475]),
        ):
            with contextlib.suppress(
                ValueError
            ):  # no fit on this side: it adds nothing
                score += _fit(template, side, tol, layout.scale_range(w))[0]
        if score > best[0]:
            best = (score, cand)
    return best


def _long_lines(gray: np.ndarray) -> list[np.ndarray]:
    """Pixel sets of the long horizontal ruled lines (each at least a quarter
    of the image wide)."""
    binar = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 31, 12
    )
    w = gray.shape[1]
    mask = cv2.morphologyEx(
        binar,
        cv2.MORPH_OPEN,
        cv2.getStructuringElement(cv2.MORPH_RECT, (max(w // 40, 15), 1)),
    )
    mask = cv2.dilate(mask, cv2.getStructuringElement(cv2.MORPH_RECT, (9, 3)))
    n, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
    out = []
    for i in range(1, n):
        if (
            stats[i, cv2.CC_STAT_WIDTH] >= 0.25 * w
            and stats[i, cv2.CC_STAT_HEIGHT] < 0.08 * gray.shape[0]
        ):
            ys, xs = np.where(labels == i)
            out.append(np.column_stack([xs, ys]))
    return out


def _fit_line(points: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    vx, vy, x0, y0 = cv2.fitLine(
        points.astype(np.float32), cv2.DIST_HUBER, 0, 0.01, 0.01
    ).ravel()
    return np.array([x0, y0]), np.array([vx, vy])


def _cross(
    a: tuple[np.ndarray, np.ndarray], b: tuple[np.ndarray, np.ndarray]
) -> np.ndarray:
    (p, d), (q, e) = a, b
    t = np.linalg.solve(np.array([d, -e]).T, q - p)
    return p + t[0] * d


def _page_quad(lines: list[np.ndarray]) -> np.ndarray:
    """A page's table frame from its long lines: first and last line, and the
    lines through their start and end points."""
    lines = sorted(lines, key=lambda pts: pts[:, 1].mean())
    # Edges from the full-width lines only: partial ones (a "Report" box,
    # footnotes) end mid-page and would pull the frame's sides inwards.
    widths = [pts[:, 0].max() - pts[:, 0].min() for pts in lines]
    full = [pts for pts, w in zip(lines, widths, strict=True) if w >= 0.8 * max(widths)]
    starts = np.array([pts[np.argmin(pts[:, 0])] for pts in full])
    ends = np.array([pts[np.argmax(pts[:, 0])] for pts in full])
    top, bottom = _fit_line(lines[0]), _fit_line(lines[-1])
    left, right = _fit_line(starts), _fit_line(ends)
    quad = np.array(
        [
            _cross(top, left),
            _cross(top, right),
            _cross(bottom, right),
            _cross(bottom, left),
        ],
        np.float32,
    )
    # A little margin, so printed text just outside the frame (headers) stays.
    c = quad.mean(axis=0)
    return c + (quad - c) * 1.03


def find_pages(photo: np.ndarray, work: int = 1600) -> list[np.ndarray] | None:
    """Straightened pages (left to right) found by their ruled table, not by
    the paper's brightness — works on white floors and in sunlight. None when
    fewer than three long lines are found."""
    scale = work / max(photo.shape[:2])
    gray = cv2.cvtColor(
        cv2.resize(photo, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA),
        cv2.COLOR_BGR2GRAY,
    )
    # Lines running up/down (a portrait shot of a landscape book): turn first.
    if len(_long_lines(cv2.rotate(gray, cv2.ROTATE_90_CLOCKWISE))) > len(
        _long_lines(gray)
    ):
        photo = cv2.rotate(photo, cv2.ROTATE_90_CLOCKWISE)
        gray = cv2.rotate(gray, cv2.ROTATE_90_CLOCKWISE)
    lines = _long_lines(gray)
    if len(lines) < 3:
        return None
    w = gray.shape[1]
    centres = np.array([pts[:, 0].mean() for pts in lines])
    groups = [lines]
    if centres.max() - centres.min() > 0.3 * w:
        # Two pages. On a book lying flat some ruled lines run straight
        # across both: the spine is where one page's own lines end and the
        # other's begin, and every line is cut there.
        single = [pts for pts in lines if np.ptp(pts[:, 0]) < 0.6 * w]
        ends = [pts[:, 0].max() for pts in single if pts[:, 0].mean() < w / 2]
        starts = [pts[:, 0].min() for pts in single if pts[:, 0].mean() >= w / 2]
        spine = (
            (float(np.median(ends)) + float(np.median(starts))) / 2
            if ends and starts
            else float(np.median(centres))
        )
        halves: tuple[list[np.ndarray], list[np.ndarray]] = ([], [])
        for pts in lines:
            for half, part in zip(
                halves, (pts[pts[:, 0] < spine], pts[pts[:, 0] >= spine]), strict=True
            ):
                if len(part) and np.ptp(part[:, 0]) >= 0.15 * w:
                    half.append(part)
        groups = [g for g in halves if len(g) >= 3]
    return [warp(photo, _page_quad(g) / scale) for g in groups]


def straighten(photo: np.ndarray, layout: "Layout") -> np.ndarray:
    """From a photo (BGR, camera rotation already applied) to the upright
    spread, background removed. Each way of finding the page is tried — its
    paper outline (unless it covers almost the whole photo: a white floor),
    the ruled table frame of each page — and the one where the logbook's
    columns line up best wins: sunlight on the table or a light floor can
    fool either, but not both the same way."""
    found: list[np.ndarray] = []
    quad = find_paper(photo)
    area = photo.shape[0] * photo.shape[1]
    if quad is not None and cv2.contourArea(quad.astype(np.float32)) < 0.9 * area:
        found.append(warp(photo, quad))
    pages = find_pages(photo)
    if pages:
        height = max(p.shape[0] for p in pages)
        found.append(
            np.hstack(
                [
                    cv2.resize(
                        p,
                        (int(p.shape[1] * height / p.shape[0]), height),
                        interpolation=cv2.INTER_CUBIC,
                    )
                    for p in pages
                ]
            )
        )
    if not found:
        raise ValueError("logbook not found in the photo")
    # The first (the paper outline) wins a tie: it keeps the page's margins.
    best = max(
        ((_oriented(page, layout), -k) for k, page in enumerate(found)),
        key=lambda c: (c[0][0], c[1]),
    )
    return best[0][1]


def straighten_page(photo: np.ndarray, layout: "Layout", side: str) -> np.ndarray:
    """One page photographed on its own ("left" or "right"), upright: the
    paper outline, then the rotation where that page's half of the column
    template fits best (a single page can be shot any way round)."""
    quad = find_paper(photo)
    area = photo.shape[0] * photo.shape[1]
    page = (
        warp(photo, quad)
        if quad is not None and cv2.contourArea(quad.astype(np.float32)) < 0.9 * area
        else photo
    )
    return upright_page(page, layout, side)


def page_from_corners(
    photo: np.ndarray, corners: list[list[float]], layout: "Layout", side: str
) -> np.ndarray:
    """One page cut out along the four corners the user placed on the photo
    (#888: fractions of its width and height, in any order), straightened,
    and turned upright."""
    h, w = photo.shape[:2]
    quad = order_corners(np.array([[x * w, y * h] for x, y in corners], np.float32))
    if cv2.contourArea(quad) < 0.01 * w * h:
        raise ValueError("corners too close together")
    return upright_page(warp(photo, quad), layout, side)


def upright_page(page: np.ndarray, layout: "Layout", side: str) -> np.ndarray:
    """A straightened page ("left" or "right"), turned the way its half of
    the column template fits best (a single page can be shot any way
    round)."""
    template = layout.left_bounds if side == "left" else layout.right_bounds
    span = template[-1] - template[0]
    best: tuple[int, np.ndarray] | None = None
    for turn in (
        None,
        cv2.ROTATE_90_CLOCKWISE,
        cv2.ROTATE_180,
        cv2.ROTATE_90_COUNTERCLOCKWISE,
    ):
        cand = page if turn is None else cv2.rotate(page, turn)
        w = cand.shape[1]
        if w < cand.shape[0]:
            continue  # a logbook page is wider than tall
        # The table spans most of a page's width.
        scale = (0.6 * w / span, 1.1 * w / span)
        with contextlib.suppress(ValueError):
            score = _fit(template, vertical_lines(cand), 0.012 * 2 * w, scale)[0]
            if best is None or score > best[0]:
                best = (score, cand)
    if best is None:
        raise ValueError("no column template fit")
    return best[1]


def _handwriting_profile(region: np.ndarray) -> np.ndarray:
    gray = cv2.cvtColor(region, cv2.COLOR_BGR2GRAY)
    fg = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 31, 15
    )
    w = fg.shape[1]
    hl = cv2.morphologyEx(
        fg,
        cv2.MORPH_OPEN,
        cv2.getStructuringElement(cv2.MORPH_RECT, (max(w // 8, 25), 1)),
    )
    vl = cv2.morphologyEx(
        fg, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, 40))
    )
    fg = cv2.bitwise_and(
        fg, cv2.bitwise_not(cv2.dilate(hl | vl, np.ones((3, 3), np.uint8)))
    )
    return fg.sum(axis=1).astype(float)


def _comb(
    page: np.ndarray, x0: int, x1: int, rows: int, first_y: int
) -> tuple[float, dict[float, int]]:
    """Where a comb of `rows` equal rows can sit on one page (spacing = the
    usual gap between ruled lines): {top: detected lines it lines up with},
    faint lines included (a missed or extra line barely matters)."""
    gray = cv2.cvtColor(page[:, x0:x1], cv2.COLOR_BGR2GRAY)
    lines = [
        y
        for y in _peaks(_line_mask(gray, True).sum(axis=1).astype(float), 0.12, 4)
        if y >= first_y
    ]
    gaps = np.diff(lines)
    gaps = gaps[gaps > 0.02 * page.shape[0]]
    if len(lines) < 3 or len(gaps) == 0:
        raise ValueError("no row lines found")
    med = float(np.median(gaps))
    s = float(np.median(gaps[(gaps > 0.6 * med) & (gaps < 1.4 * med)]))
    tol = 0.18 * s
    tops: dict[float, int] = {}
    for y in lines:
        for k in range(rows + 1):
            top = y - k * s
            if top < first_y - tol or top + rows * s > page.shape[0] + tol:
                continue
            tops[top] = sum(
                any(abs(line - (top + j * s)) < tol for line in lines)
                for j in range(rows + 1)
            )
    if not tops:
        raise ValueError("the rows don't fit on the page")
    return s, tops


def _settle(
    page: np.ndarray, x0: int, x1: int, top: float, s: float, rows: int
) -> list[int]:
    """The comb's boundaries, shifted slightly so they cross the least
    handwriting."""
    bounds = [top + k * s for k in range(rows + 1)]
    profile = _handwriting_profile(page[:, x0:x1])
    best = (float("inf"), 0.0)
    for d in np.arange(-s / 4, s / 4, 1.0):
        ys = [int(y + d) for y in bounds[1:-1]]
        if min(ys) < 0 or max(ys) >= len(profile):
            continue
        cost = sum(profile[max(y - 2, 0) : y + 3].sum() for y in ys)
        if cost < best[0]:
            best = (cost, d)
    return [int(y + best[1]) for y in bounds]


def _best_top(tops: dict[float, int]) -> float:
    """Most lines matched; on a tie, the higher comb."""
    return min(tops, key=lambda t: (-tops[t], t))


def row_bounds(
    page: np.ndarray, x0: int, x1: int, rows: int, first_y: int
) -> list[int]:
    """Row boundaries on one page."""
    s, tops = _comb(page, x0, x1, rows, first_y)
    return _settle(page, x0, x1, _best_top(tops), s, rows)


def spread_rows(
    page: np.ndarray,
    gutter: int,
    rows: int,
    skips: tuple[int, int],
    first_y: int,
    first_row: float | None = None,
) -> tuple[list[int], list[int]]:
    """Row boundaries on both pages, placed together: the flight rows sit at
    the same heights on both, so the pair of combs lining up with the most
    lines on the two pages wins (one page alone can be fooled: a ruled
    header looks like rows too). Each list starts at the first flight row
    (carried-forward rows skipped)."""
    w = page.shape[1]
    (sl, left), (sr, right) = (
        _comb(page, 0, gutter, rows + skips[0], first_y),
        _comb(page, gutter, w, rows + skips[1], first_y),
    )
    # Rows that line up with too few ruled lines (a sun stripe across the
    # page, say) are a guess: better a clear "retake" than wrong rows.
    for tops, rows_here in ((left, rows + skips[0]), (right, rows + skips[1])):
        if max(tops.values()) < 0.6 * (rows_here + 1):
            raise ValueError("the logbook's rows aren't clear in the photo")
    pairs = [
        (hl + hr, abs((tr + skips[1] * sr) - (tl + skips[0] * sl)), tl, tr)
        for tl, hl in left.items()
        for tr, hr in right.items()
        if abs((tr + skips[1] * sr) - (tl + skips[0] * sl)) < sl / 2
    ]
    if pairs and first_row is not None:
        # Nearly the most lines matched, then nearest the expected position.
        most = max(p[0] for p in pairs)
        target = first_row * page.shape[0]
        _hits, _diff, tl, tr = min(
            (p for p in pairs if p[0] >= most - 1),
            key=lambda p: abs(p[2] + skips[0] * sl - target),
        )
    elif pairs:
        _hits, _diff, tl, tr = min(pairs, key=lambda p: (-p[0], p[1], p[2]))
    else:
        tl, tr = _best_top(left), _best_top(right)
    return (
        _settle(page, 0, gutter, tl, sl, rows + skips[0])[skips[0] :],
        _settle(page, gutter, w, tr, sr, rows + skips[1])[skips[1] :],
    )


# ── 4. Cells ─────────────────────────────────────────────────────────────────


def _ink(band: np.ndarray, paper: np.ndarray) -> np.ndarray:
    """Foreground mask: white-balanced against the paper (warm indoor light
    makes blue ink look grey), then clearly darker than the paper."""
    balanced = np.clip(band.astype(np.float32) / paper * 255.0, 0, 255).astype(np.uint8)
    gray = cv2.cvtColor(balanced, cv2.COLOR_BGR2GRAY)
    if (gray < 200).mean() < 0.01:
        return np.zeros(gray.shape, np.uint8)
    _, dark = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    return dark


def cell_ink(
    page: np.ndarray, paper: np.ndarray, x0: int, x1: int, y0: int, y1: int
) -> np.ndarray:
    """The cell's handwriting in black on white, cropped tight: strokes whose
    centre lies in the cell, from a larger band (handwriting spills over the
    ruled lines), long printed lines removed. All white when empty."""
    py, px = int(0.4 * (y1 - y0)), int(0.15 * (x1 - x0))
    by0, bx0 = max(y0 - py, 0), max(x0 - px, 0)
    band = page[by0 : y1 + py, bx0 : x1 + px]
    fg = _ink(band, paper)
    h, w = fg.shape
    hl = cv2.morphologyEx(
        fg,
        cv2.MORPH_OPEN,
        cv2.getStructuringElement(cv2.MORPH_RECT, (max(w // 3, 25), 1)),
    )
    vl = cv2.morphologyEx(
        fg,
        cv2.MORPH_OPEN,
        cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(int(h * 0.6), 25))),
    )
    fg = cv2.bitwise_and(
        fg, cv2.bitwise_not(cv2.dilate(hl | vl, np.ones((3, 3), np.uint8)))
    )
    fg = cv2.morphologyEx(fg, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    n, labels, stats, cent = cv2.connectedComponentsWithStats((fg > 0).astype(np.uint8))
    out = np.full(fg.shape, 255, np.uint8)
    cy0, cy1, cx0, cx1 = y0 - by0, y1 - by0, x0 - bx0, x1 - bx0
    for i in range(1, n):
        cx, cy = cent[i]
        if cy0 <= cy < cy1 and cx0 <= cx < cx1 and stats[i, cv2.CC_STAT_AREA] >= 6:
            out[labels == i] = 0
    ys, xs = np.where(out == 0)
    if len(xs) == 0:
        return np.full((max(cy1 - cy0, 1), max(cx1 - cx0, 1)), 255, np.uint8)
    crop = out[ys.min() : ys.max() + 1, xs.min() : xs.max() + 1]
    return cv2.copyMakeBorder(crop, 12, 12, 16, 16, cv2.BORDER_CONSTANT, value=255)


def cut_cells(
    page: np.ndarray,
    layout: Layout,
    strips: dict[int, np.ndarray] | None = None,
    columns: dict[str, tuple[int, int]] | None = None,
    split: int | None = None,
) -> dict[tuple[int, str], np.ndarray]:
    """{(row 1..N, field): ink image} for a straightened, upright spread.
    With `strips`, also fills it with each row as photographed (left and
    right page parts side by side), for showing next to the reading; with
    `columns`, each field's x range in those strips."""
    w = page.shape[1]
    # Two page photos side by side: they meet at `split`.
    mid = split if split is not None else w // 2
    cols = vertical_lines(page)
    tol = 0.012 * w
    scale_left = scale_right = layout.scale_range(w)
    if split is not None:
        # Two photos: each page's own scale (its table spans most of it).
        span_l = layout.left_bounds[-1] - layout.left_bounds[0]
        span_r = layout.right_bounds[-1] - layout.right_bounds[0]
        scale_left = (0.6 * mid / span_l, 1.1 * mid / span_l)
        scale_right = (0.6 * (w - mid) / span_r, 1.1 * (w - mid) / span_r)
    left = fit_template(
        layout.left_bounds, [c for c in cols if c < mid], tol, scale_left
    )
    right = fit_template(
        layout.right_bounds,
        [c for c in cols if c >= (mid if split is not None else mid * 0.95)],
        tol,
        scale_right,
    )
    gutter = split if split is not None else (left[-1] + right[0]) // 2
    first_y = int(0.12 * page.shape[0])
    skip_right = 1 if layout.carry_row else 0
    skip_left = (
        skip_right
        if layout.carry_row_left is None
        else (1 if layout.carry_row_left else 0)
    )
    rows_left, rows_right = spread_rows(
        page, gutter, layout.rows, (skip_left, skip_right), first_y, layout.first_row
    )
    # A fit that makes no sense (columns or rows out of order, or off the
    # page) is no logbook found, never an empty cell.
    h = page.shape[0]
    for bounds, limit in ((left, w), (right, w), (rows_left, h), (rows_right, h)):
        if any(b <= a for a, b in itertools.pairwise(bounds)) or not (
            0 <= bounds[0] and bounds[-1] <= limit
        ):
            raise ValueError("the logbook's columns or rows don't fit the page")
    paper = np.median(page.reshape(-1, 3), axis=0).astype(np.float32)
    cells = {}
    for bounds, fields, rows in (
        (left, layout.left_fields, rows_left),
        (right, layout.right_fields, rows_right),
    ):
        for ci, field in fields.items():
            for r in range(layout.rows):
                cells[(r + 1, field)] = cell_ink(
                    page, paper, bounds[ci - 1], bounds[ci], rows[r], rows[r + 1]
                )
    if columns is not None:
        offset = left[-1] - left[0]
        for ci, field in layout.left_fields.items():
            columns[field] = (left[ci - 1] - left[0], left[ci] - left[0])
        for ci, field in layout.right_fields.items():
            columns[field] = (
                offset + right[ci - 1] - right[0],
                offset + right[ci] - right[0],
            )
    if strips is not None:
        for r in range(layout.rows):
            parts = [
                page[rows[r] : rows[r + 1], bounds[0] : bounds[-1]]
                for bounds, rows in ((left, rows_left), (right, rows_right))
            ]
            height = max(1, parts[0].shape[0])
            strips[r + 1] = np.hstack(
                [
                    cv2.resize(p, (p.shape[1], height)) if p.shape[0] != height else p
                    for p in parts
                ]
            )
    return cells


def has_ink(cell: np.ndarray) -> bool:
    return bool((cell == 0).sum() >= 30)
