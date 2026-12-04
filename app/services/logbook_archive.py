"""A scanned copy of a paper logbook, built from its page photos (#690).

The pages are the photos kept from the logbook-photo updates (#689), in
the order they were taken: a book fills from front to back, so the most
recent photo comes last. The PDF is assembled on demand, one page per
photo, with Pillow (already used for every photo), so nothing is stored
twice.
"""

import io
from collections.abc import Iterator
from pathlib import Path

from models import LogbookPhoto, LogbookPhotoUpdate  # pyright: ignore[reportMissingImports]
from PIL import Image

# Pages are scaled down to this longest side in the PDF: about 250 dpi on
# an A4/A5 logbook page, enough to read the handwriting, at a fraction of
# the size of the full photo.
PDF_MAX_SIDE = 2400
PDF_RESOLUTION = 200.0  # pixels per inch written in the PDF (page size)


def _ordered(query: object) -> list[LogbookPhoto]:
    """Pages in book order: older updates first, the left page before the right."""
    photos: list[LogbookPhoto] = (
        query.join(LogbookPhotoUpdate)  # type: ignore[attr-defined]
        .order_by(
            LogbookPhotoUpdate.created_at,
            LogbookPhotoUpdate.id,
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


def _images(folder: Path, pages: list[LogbookPhoto]) -> Iterator[Image.Image]:
    """Each page that is still on disk and readable, scaled for the PDF."""
    for page in pages:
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
