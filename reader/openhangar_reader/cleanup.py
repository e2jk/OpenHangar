"""Page images for the logbook archive that look like flat scans (#697).

The reader straightens each photo before reading it (pages.py). The image
it returns for the archive (service._page_image) is then also:

1. flattened: a logbook that doesn't stay open by itself bulges near the
   spine, so its printed ruled lines curve. Each long ruled line is fitted
   with a curve and the page is remapped so they are straight again, first
   the column lines, then the row lines;
2. cropped to the paper: rows and columns that are mostly desk go;
3. rid of fingers holding the page open: a skin-coloured patch touching
   the page's edge (redder, less blue and darker than this page's paper,
   whatever the light) is painted over with the paper around it.

Only the archive image is cleaned, never what is read. Each step is
cautious: when it finds nothing it is sure of, it leaves the page as it is.
"""

import cv2
import numpy as np

_MIN_SPAN = 0.35  # a ruled line spans at least this share of the page
_MAX_RESIDUAL = 3.0  # px: a curve that doesn't fit its line isn't used
_PAPER_SHARE = 0.6  # a row or column that is mostly paper is kept
_MAX_BEND = 0.05  # of the page height: the most a ruled line bulges


def _ruling(gray: np.ndarray, horizontal: bool) -> np.ndarray:
    """The printed ruled lines in one direction, as a mask."""
    h, w = gray.shape
    ink = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 25, 10
    )
    size = (max(1, w // 25), 1) if horizontal else (1, max(1, h // 25))
    return cv2.morphologyEx(
        ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, size)
    )


def _curves(mask: np.ndarray) -> list[np.ndarray]:
    """Each long, smooth line of a horizontal-line mask as the coefficients
    of a quadratic y(x)."""
    h, w = mask.shape
    # Join the small breaks along a line (handwriting crossing it).
    joined = cv2.dilate(mask, cv2.getStructuringElement(cv2.MORPH_RECT, (15, 3)))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(joined, 8)
    curves = []
    for i in range(1, count):
        x, y, bw, bh, _area = stats[i]
        if bw < _MIN_SPAN * w or bh > 0.08 * h:
            continue
        ys, xs = np.nonzero(labels[y : y + bh, x : x + bw] == i)
        xs, ys = xs + x, ys + y
        order = np.argsort(xs, kind="stable")
        cols, starts = np.unique(xs[order], return_index=True)
        middle = np.array([np.median(c) for c in np.split(ys[order], starts[1:])])
        coef = np.polyfit(cols, middle, 2)
        if np.median(np.abs(np.polyval(coef, cols) - middle)) > _MAX_RESIDUAL:
            continue
        # A page bulges a little: a curve bending more than that is
        # something else (a box's corner, handwriting along a line).
        across = np.polyval(coef, np.array([0.0, w / 2, w - 1.0]))
        if np.ptp(across) > _MAX_BEND * h:
            continue
        curves.append(coef)
    return curves


def _straighten_rows(page: np.ndarray, curves: list[np.ndarray]) -> np.ndarray:
    """Each curve becomes a straight line at its own mean height; between
    two lines the shift is interpolated, beyond the outer ones it stays."""
    h, w = page.shape[:2]
    xs = np.arange(w, dtype=np.float32)
    src = np.array([np.polyval(c, xs) for c in curves], dtype=np.float32)
    target = src.mean(axis=1)
    order = np.argsort(target)
    src, target = src[order], target[order]
    shift = src - target[:, None]
    rows = np.arange(h, dtype=np.float32)
    map_y = np.empty((h, w), np.float32)
    for x in range(w):
        map_y[:, x] = rows + np.interp(rows, target, shift[:, x])
    map_x = np.broadcast_to(xs, (h, w)).astype(np.float32)
    return cv2.remap(
        page, map_x, map_y, cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE
    )


def flatten(page: np.ndarray) -> np.ndarray:
    """The page with its ruled lines straight: columns first, then rows."""
    for horizontal in (False, True):
        work = page if horizontal else cv2.transpose(page)
        gray = cv2.cvtColor(work, cv2.COLOR_BGR2GRAY)
        curves = _curves(_ruling(gray, True))
        if curves:
            work = _straighten_rows(work, curves)
        page = work if horizontal else cv2.transpose(work)
    return page


def crop_paper(page: np.ndarray) -> np.ndarray:
    """The page without the desk around it (dark or coloured): the largest
    patch of paper, its edges trimmed of rows and columns that are mostly
    desk; as it is when that would cut half of it."""
    hsv = cv2.cvtColor(page, cv2.COLOR_BGR2HSV)
    gray = cv2.cvtColor(page, cv2.COLOR_BGR2GRAY)
    threshold, _ = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    paper = ((gray > threshold) & (hsv[..., 1] < 60)).astype(np.uint8)
    paper = cv2.morphologyEx(paper, cv2.MORPH_CLOSE, np.ones((15, 15), np.uint8))
    # The page is the largest patch of paper: first its bounding box (the
    # page may fill only part of the photo), then the edges trimmed.
    count, _labels, stats, _ = cv2.connectedComponentsWithStats(paper, 8)
    if count > 1:
        biggest = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
        x, y, bw, bh, area = stats[biggest]
        if area > 0.2 * paper.size:
            page = page[y : y + bh, x : x + bw]
            paper = paper[y : y + bh, x : x + bw]
    rows = np.nonzero(paper.mean(axis=1) > _PAPER_SHARE)[0]
    cols = np.nonzero(paper.mean(axis=0) > _PAPER_SHARE)[0]
    if len(rows) < 0.5 * page.shape[0] or len(cols) < 0.5 * page.shape[1]:
        return page
    return page[rows[0] : rows[-1] + 1, cols[0] : cols[-1] + 1]


def mask_fingers(page: np.ndarray) -> tuple[np.ndarray, float]:
    """The page with any finger at its edge painted over with the paper
    around it, and the share of the page that was painted."""
    ycc = cv2.cvtColor(page, cv2.COLOR_BGR2YCrCb).astype(np.int32)
    luma, cr, cb = ycc[..., 0], ycc[..., 1], ycc[..., 2]
    paper_y, paper_cr, paper_cb = (int(np.median(c)) for c in (luma, cr, cb))
    skin = (
        (cr > paper_cr + 6)
        & (cr < 185)
        & (cb < paper_cb - 1)
        & (cb > 70)
        & (luma < paper_y - 18)
    ).astype(np.uint8)
    skin = cv2.morphologyEx(skin, cv2.MORPH_OPEN, np.ones((9, 9), np.uint8))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(skin, 8)
    h, w = skin.shape
    mask = np.zeros_like(skin)
    for i in range(1, count):
        x, y, bw, bh, area = stats[i]
        at_edge = x == 0 or y == 0 or x + bw >= w or y + bh >= h
        if at_edge and 0.001 * h * w < area < 0.06 * h * w:
            mask[labels == i] = 255
    if not mask.any():
        return page, 0.0
    mask = cv2.dilate(mask, np.ones((25, 25), np.uint8))
    # Painted at a quarter of the size: fast, and the fill is smooth anyway.
    small = (max(1, w // 4), max(1, h // 4))
    filled = cv2.resize(
        cv2.inpaint(
            cv2.resize(page, small, interpolation=cv2.INTER_AREA),
            cv2.resize(mask, small, interpolation=cv2.INTER_NEAREST),
            5,
            cv2.INPAINT_TELEA,
        ),
        (w, h),
    )
    out = page.copy()
    out[mask > 0] = filled[mask > 0]
    return out, float((mask > 0).mean())


def spine(spread: np.ndarray) -> int | None:
    """Where a two-page spread folds: the column near the middle that the
    ruled rows cross least (they stop at each page's edge). None for a
    single page (not much wider than tall) or when no such gap shows."""
    h, w = spread.shape[:2]
    if w < 1.6 * h:
        return None
    rows = _ruling(cv2.cvtColor(spread, cv2.COLOR_BGR2GRAY), True)
    coverage = rows.astype(np.float32).sum(axis=0) / 255
    lo, hi = int(0.35 * w), int(0.65 * w)
    window = np.convolve(coverage[lo:hi], np.ones(9) / 9, mode="same")
    x = int(np.argmin(window))
    if window[x] > 0.25 * np.median(coverage[lo:hi]):
        return None  # the rows run through: no fold to cut at
    return lo + x


def _clean_page(page: np.ndarray) -> np.ndarray:
    cleaned, _share = mask_fingers(crop_paper(flatten(page)))
    return cleaned


def _side_by_side(pages: list[np.ndarray]) -> np.ndarray:
    """Pages joined at the left page's height, as the reader joins them."""
    height = pages[0].shape[0]
    return np.hstack(
        [
            cv2.resize(p, (max(1, round(p.shape[1] * height / p.shape[0])), height))
            for p in pages
        ]
    )


def clean(page: np.ndarray) -> np.ndarray:
    """The archive image of a straightened photo: each page flat, cropped
    to its paper, without fingers (a spread is cleaned page by page, then
    joined again). The image as it is if anything goes wrong."""
    try:
        fold = spine(page)
        if fold is None:
            return _clean_page(page)
        return _side_by_side([_clean_page(page[:, :fold]), _clean_page(page[:, fold:])])
    except (cv2.error, ValueError, np.linalg.LinAlgError):
        return page
