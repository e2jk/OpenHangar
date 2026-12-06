"""A scanned copy of a paper logbook, built from its page photos (#690).

The pages are the photos kept from the logbook-photo updates (#689), in
the order they were taken: a book fills from front to back, so the most
recent photo comes last. The PDF is assembled on demand, one page per
photo, with Pillow (already used for every photo), from the page as the
logbook reader straightened it (cropped, perspective corrected, upright)
when it read the photo, else from the photo itself.

A page is often photographed several times as it fills (3 lines, then 7,
then all of them). Only its latest photo goes in the book, in the place of
its first one: see current_pages().
"""

import io
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from models import LogbookPhoto, LogbookPhotoUpdate  # pyright: ignore[reportMissingImports]
from PIL import Image

# Pages are scaled down to this longest side in the PDF: about 250 dpi on
# an A4/A5 logbook page, enough to read the handwriting, at a fraction of
# the size of the full photo.
PDF_MAX_SIDE = 2400
PDF_RESOLUTION = 200.0  # pixels per inch written in the PDF (page size)


def _ordered(query: object) -> list[LogbookPhoto]:
    """Pages in book order: older updates first, then each update's spreads
    in order, the left page before the right."""
    photos: list[LogbookPhoto] = (
        query.join(LogbookPhotoUpdate)  # type: ignore[attr-defined]
        .order_by(
            LogbookPhotoUpdate.created_at,
            LogbookPhotoUpdate.id,
            LogbookPhoto.spread,  # an update's spreads in reading order (#725)
            LogbookPhoto.slot,  # "left" < "right"
            LogbookPhoto.id,
        )
        .all()
    )
    return photos


def pilot_pages(tenant_id: int, user_id: int) -> list[LogbookPhoto]:
    """The photographed pages of a pilot's own logbook in this hangar."""
    return _ordered(
        LogbookPhoto.query.filter(
            LogbookPhoto.book == "pilot",
            LogbookPhotoUpdate.tenant_id == tenant_id,
            LogbookPhotoUpdate.created_by_user_id == user_id,
        )
    )


def airframe_pages(tenant_id: int, aircraft_id: int) -> list[LogbookPhoto]:
    """The photographed pages of an aircraft's airframe logbook, whoever took them."""
    return _ordered(
        LogbookPhoto.query.filter(
            LogbookPhoto.book == "airframe",
            LogbookPhotoUpdate.tenant_id == tenant_id,
            LogbookPhotoUpdate.aircraft_id == aircraft_id,
        )
    )


# The fields of a page's first row that identify it: a later photo whose
# rows start with the same flight is the same page, taken again as it
# filled up.
_FIRST_ROW_FIELDS = {
    "airframe": ("date", "from", "takeoff"),
    "pilot": ("date", "from", "departure"),
}


def _rows(update: LogbookPhotoUpdate, book: str, spread: int) -> list[dict[str, Any]]:
    """The rows the logbook reader read on one spread of a book, if any."""
    try:
        result = json.loads(update.reading_result or "null")
    except ValueError:
        return []
    if isinstance(result, list):  # stored before both books were read together
        result = {"airframe": result}
    rows = result.get(book) if isinstance(result, dict) else None
    if not isinstance(rows, list):
        return []
    return [
        row
        for row in rows
        if isinstance(row, dict) and int(row.get("spread") or 1) == spread
    ]


def _first_row(rows: list[dict[str, Any]], book: str) -> tuple[str, ...] | None:
    """What identifies the page: its first row's date, departure place and
    time. None when the date and one of the others weren't read: such a
    page is never taken for another."""
    if not rows:
        return None
    fields = rows[0].get("fields")
    if not isinstance(fields, dict):
        return None
    values = []
    for name in _FIRST_ROW_FIELDS[book]:
        cell = fields.get(name)
        value = cell.get("value") if isinstance(cell, dict) else None
        values.append("" if value is None else str(value).strip())
    if not values[0] or not any(values[1:]):
        return None
    return tuple(values)


def current_pages(pages: list[LogbookPhoto]) -> tuple[list[LogbookPhoto], int]:
    """Each page once, from its latest photo, in book order.

    `pages` are one logbook's photos in the order they were taken (one
    book: the pilot's, or one aircraft's). A spread photographed again,
    recognised by the same first row and at least as many rows, replaces
    its earlier photos, at the place of the first one. Photos that weren't
    read (no logbook reader) are always kept: nothing tells their pages
    apart. Returns the pages and how many earlier photos were left out.
    Nothing is deleted.
    """
    groups: list[list[LogbookPhoto]] = []  # one spread of one update each
    for page in pages:
        if groups and (groups[-1][0].update_id, groups[-1][0].spread) == (
            page.update_id,
            page.spread,
        ):
            groups[-1].append(page)
        else:
            groups.append([page])
    slots: list[list[LogbookPhoto]] = []  # the book's spreads, in order
    latest: dict[tuple[str, ...], tuple[int, int]] = {}  # key: (slot, rows)
    replaced = 0
    for group in groups:
        first = group[0]
        rows = _rows(first.update, first.book, first.spread)
        key = _first_row(rows, first.book)
        if key is None:
            slots.append(group)
            continue
        seen = latest.get(key)
        if seen is not None and len(rows) >= seen[1]:
            replaced += len(slots[seen[0]])
            slots[seen[0]] = group
            latest[key] = (seen[0], len(rows))
        else:  # a new page, or fewer rows than before: kept as it is
            latest.setdefault(key, (len(slots), len(rows)))
            slots.append(group)
    return [page for slot in slots for page in slot], replaced


def _images(folder: Path, pages: list[LogbookPhoto]) -> Iterator[Image.Image]:
    """Each page that is still on disk and readable, scaled for the PDF: as
    the logbook reader straightened it when it did, else the photo."""
    for page in pages:
        path = folder / (page.page_filename or page.filename)
        if page.page_filename and not path.is_file():
            path = folder / page.filename
        if not path.is_file():
            continue
        try:
            with Image.open(path) as source:
                image = source.convert("RGB")
        except OSError:
            continue  # a damaged file leaves its page out, not the whole book
        image.thumbnail((PDF_MAX_SIDE, PDF_MAX_SIDE))
        yield image


def build_pdf(folder: Path, pages: list[LogbookPhoto]) -> bytes | None:
    """One PDF page per photo, in the given order; None when no page is left."""
    images = list(_images(folder, pages))
    if not images:
        return None
    buffer = io.BytesIO()
    images[0].save(
        buffer,
        "PDF",
        save_all=True,
        append_images=images[1:],
        resolution=PDF_RESOLUTION,
        quality=80,
    )
    return buffer.getvalue()
