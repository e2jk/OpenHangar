"""Page geometry on synthetic ruled pages: the pilot layout (rows placed on
both pages together, a totals row on the right page only), single-page
photos, and the helpers' edge cases."""

import cv2
import numpy as np
import pytest
from openhangar_reader import pages
from openhangar_reader.pages import PILOT_EASA as L


def pilot_spread() -> np.ndarray:
    """An upright pilot-log spread: the layout's columns; 11 flight rows
    starting at the layout's first-row height; on the right page a ruled
    totals row above them, a ruled header band above both."""
    w, h = L.width, 1310
    page = np.full((h, w, 3), 245, np.uint8)
    step = 60
    top = int(L.first_row * h)
    for x in (*L.left_bounds, *L.right_bounds):
        cv2.line(page, (x, top - 2 * step), (x, top + 11 * step), (60, 60, 60), 3)
    for k in range(-2, 12):  # header lines, flight rows, bottom
        y = top + k * step
        cv2.line(page, (40, y), (L.left_bounds[-1], y), (60, 60, 60), 2)
        cv2.line(page, (L.right_bounds[0], y), (w - 40, y), (60, 60, 60), 2)
    font = cv2.FONT_HERSHEY_SIMPLEX
    cv2.putText(page, "07/09/26", (90, top + step - 15), font, 1.2, (20, 20, 20), 3)
    cv2.putText(page, "0:30", (2060, top + step - 15), font, 1.2, (20, 20, 20), 3)
    return page


def test_pilot_rows_start_at_the_first_flight_row():
    cells = pages.cut_cells(pilot_spread(), L)
    assert {r for r, _f in cells} == set(range(1, L.rows + 1))
    assert pages.has_ink(cells[(1, "date")]) and not pages.has_ink(cells[(2, "date")])
    assert pages.has_ink(cells[(1, "se")]) and not pages.has_ink(cells[(2, "se")])


def test_two_page_photos_meet_at_the_split():
    spread = pilot_spread()
    mid = (L.left_bounds[-1] + L.right_bounds[0]) // 2
    left, right = spread[:, :mid], spread[:, mid:]
    # Photographed separately, one of them sideways on a dark table.
    shot = np.full((right.shape[1] + 400, right.shape[0] + 400, 3), 30, np.uint8)
    turned = cv2.rotate(right, cv2.ROTATE_90_COUNTERCLOCKWISE)
    shot[200 : 200 + turned.shape[0], 200 : 200 + turned.shape[1]] = turned
    lp = pages.straighten_page(left, L, "left")
    rp = pages.straighten_page(shot, L, "right")
    assert rp.shape[1] > rp.shape[0]
    h = lp.shape[0]
    rp = cv2.resize(rp, (int(rp.shape[1] * h / rp.shape[0]), h))
    cells = pages.cut_cells(np.hstack([lp, rp]), L, split=lp.shape[1])
    assert pages.has_ink(cells[(1, "date")]) and pages.has_ink(cells[(1, "se")])


def test_a_blank_page_photo_is_refused():
    with pytest.raises(ValueError, match="template"):
        pages.straighten_page(np.full((600, 900, 3), 240, np.uint8), L, "left")


def test_scale_range():
    assert pages.AIRFRAME_BE.scale_range(3000) == (0.3, 3.0)
    lo, hi = L.scale_range(L.width)
    assert lo < 1 < hi


def test_row_bounds_on_one_page():
    spread = pilot_spread()
    bounds = pages.row_bounds(spread, 0, L.left_bounds[-1], L.rows, 100)
    assert len(bounds) == L.rows + 1


def test_rows_without_lines():
    with pytest.raises(ValueError, match="row lines"):
        pages.row_bounds(np.full((500, 800, 3), 240, np.uint8), 0, 800, 5, 10)


def test_helpers_on_empty_images():
    blank = np.full((400, 600, 3), 240, np.uint8)
    assert pages.find_pages(blank) is None
    assert pages.blur_score(pilot_spread()) > pages.blur_score(blank)
