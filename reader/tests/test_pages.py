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


def _airframe_spread(on: int) -> np.ndarray:
    """The ruled airframe spread of test_service on a background of `on`."""
    from tests.test_service import ruled_spread

    spread = ruled_spread()
    photo = np.full((1800, 4200, 3), on, np.uint8)
    photo[250 : 250 + spread.shape[0], 450 : 450 + spread.shape[1]] = spread
    return photo


def test_a_light_floor_falls_back_to_the_ruled_frames():
    # The page barely stands out from the floor: its ruled lines find it.
    page = pages.straighten(_airframe_spread(238), pages.AIRFRAME_BE)
    assert page.shape[1] > 2 * page.shape[0]
    assert pages._oriented(page, pages.AIRFRAME_BE)[0] >= 14


def test_lines_across_the_spine_are_cut_there():
    photo = np.full((1800, 4000, 3), 30, np.uint8)
    cv2.rectangle(photo, (150, 200), (3850, 1600), (245, 245, 245), -1)
    for k in range(12):
        y = 300 + 100 * k
        if k % 3 == 0:  # some lines run straight across both pages
            cv2.line(photo, (250, y), (3750, y), (40, 40, 40), 4)
        else:
            cv2.line(photo, (250, y), (1900, y), (40, 40, 40), 4)
            cv2.line(photo, (2100, y), (3750, y), (40, 40, 40), 4)
    found = pages.find_pages(photo)
    assert found is not None and len(found) == 2
    widths = [p.shape[1] for p in found]
    assert max(widths) < 1.3 * min(widths)


def test_unclear_rows_are_refused():
    page = np.full((1300, 3300, 3), 245, np.uint8)
    for x in (*pages.AIRFRAME_BE.left_bounds, *pages.AIRFRAME_BE.right_bounds):
        cv2.line(page, (x, 100), (x, 1250), (60, 60, 60), 3)
    for y in (300, 360, 420):  # three rows' lines, where 18 are needed
        cv2.line(page, (40, y), (3260, y), (60, 60, 60), 2)
    with pytest.raises(ValueError, match="rows aren't clear"):
        pages.cut_cells(page, pages.AIRFRAME_BE)


def test_rows_out_of_order_are_no_logbook(monkeypatch):
    rows = list(range(100, 100 + 60 * (L.rows + 1), 60))
    monkeypatch.setattr(pages, "spread_rows", lambda *a, **k: (rows[::-1], rows))
    with pytest.raises(ValueError, match="don't fit"):
        pages.cut_cells(pilot_spread(), L)
