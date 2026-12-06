"""Archive page images that look like flat scans (#697). Synthetic pages."""

import cv2
import numpy as np
from openhangar_reader import cleanup

PAPER = (225, 232, 236)  # BGR: a slightly warm white


def _page(h=800, w=1200):
    return np.full((h, w, 3), PAPER, np.uint8)


def _bulging_page():
    """Ruled rows that sag towards the middle, as near a book's spine."""
    page = _page()
    _h, w = page.shape[:2]
    for y0 in range(120, 720, 60):
        xs = np.arange(40, w - 40)
        ys = y0 + 0.00006 * (xs - w / 2) ** 2  # up to ~20 px at the edges
        pts = np.stack([xs, ys], axis=1).astype(np.int32)
        cv2.polylines(page, [pts], False, (60, 60, 60), 2)
    for x in range(100, w, 200):
        cv2.line(page, (x, 100), (x, 740), (60, 60, 60), 2)
    return page


def _row_heights(page, x):
    """Where the ruled rows cross column x."""
    dark = cv2.cvtColor(page, cv2.COLOR_BGR2GRAY)[:, x] < 128
    ys = np.nonzero(dark)[0]
    groups = np.split(ys, np.nonzero(np.diff(ys) > 3)[0] + 1)
    return [float(g.mean()) for g in groups if len(g)]


def test_bulging_rows_come_out_straight():
    page = _bulging_page()
    before = np.subtract(_row_heights(page, 60), _row_heights(page, 600))
    flat = cleanup.flatten(page)
    after = np.subtract(_row_heights(flat, 60), _row_heights(flat, 600))
    assert np.abs(before).max() > 15
    assert np.abs(after).max() < 3


def test_a_page_without_ruled_lines_is_left_as_it_is():
    page = _page()
    assert np.array_equal(cleanup.flatten(page), page)


def test_the_desk_around_the_paper_is_cut_away():
    page = _page()
    page[:120] = (40, 50, 70)  # a dark wooden desk above the page
    page[:, -80:] = (40, 50, 70)
    cropped = cleanup.crop_paper(page)
    assert cropped.shape[:2] == (680, 1120)
    # Mostly desk: nothing to go by, the page stays as it is.
    dark = np.full((400, 400, 3), (40, 50, 70), np.uint8)
    dark[:100, :100] = PAPER
    assert cleanup.crop_paper(dark).shape == dark.shape


def test_a_finger_at_the_edge_is_painted_over():
    page = _page()
    # A thumb in the shade, coming in from the left edge.
    cv2.ellipse(page, (0, 400), (90, 45), 0, 0, 360, (120, 140, 185), -1)
    cleaned, share = cleanup.mask_fingers(page)
    assert 0 < share < 0.06
    assert np.abs(cleaned[400, 20].astype(int) - PAPER).max() < 25
    # The same colour away from the edge is handwriting or a stamp: kept.
    inner = _page()
    cv2.ellipse(inner, (600, 400), (90, 45), 0, 0, 360, (120, 140, 185), -1)
    kept, share = cleanup.mask_fingers(inner)
    assert share == 0.0 and kept is inner


def test_clean_keeps_the_page_when_a_step_fails(monkeypatch):
    page = _bulging_page()
    assert cleanup.clean(page).shape[0] <= page.shape[0]

    def broken(_page):
        raise cv2.error("no")

    monkeypatch.setattr(cleanup, "flatten", broken)
    assert cleanup.clean(page) is page
