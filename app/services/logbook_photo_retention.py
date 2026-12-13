"""Original logbook photos are not kept for ever (#890).

A logbook photo is kept twice: the photo as taken (`filename`) and the page
the reader straightened from it (`page_filename`, what the logbook archive
shows). The original is what lets the page corners be placed by hand
(#888) when the straightening went wrong, so it stays while that can still
be needed: until its update's flights were saved
OPENHANGAR_LOGBOOK_PHOTO_KEEP_MONTHS months ago (6 by default; 0 keeps
originals for ever). It then goes to the trash (upload_layout.TRASH_ROOT),
where the daily job deletes it TRASH_DAYS later. A photo without a
straightened page keeps its original: it is the only image of that page.
"""

from __future__ import annotations

import calendar
import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from models import (  # pyright: ignore[reportMissingImports]
    LogbookPhoto,
    LogbookPhotoUpdate,
    LogbookPhotoUpdateStatus,
    db,
)

from services.upload_layout import TRASH_ROOT  # pyright: ignore[reportMissingImports]

log = logging.getLogger(__name__)

KEEP_ENV = "OPENHANGAR_LOGBOOK_PHOTO_KEEP_MONTHS"
DEFAULT_KEEP_MONTHS = 6
TRASH_DAYS = 30
PHOTOS_DIRNAME = "logbook-photos"
_TRASH_DIRNAME = "logbook-photos"


def keep_months() -> int | None:
    """How many months after the save the originals are kept; None: for
    ever (the setting is 0). A value that isn't a whole number of months
    falls back to the default."""
    raw = os.environ.get(KEEP_ENV, "").strip()
    if not raw:
        return DEFAULT_KEEP_MONTHS
    try:
        months = int(raw)
    except ValueError:
        months = -1
    if months < 0:
        log.warning(
            "%s must be a whole number of months (0: keep for ever), not %r: using %s",
            KEEP_ENV,
            raw,
            DEFAULT_KEEP_MONTHS,
        )
        return DEFAULT_KEEP_MONTHS
    return months or None


def add_months(moment: datetime, months: int) -> datetime:
    """The same day *months* later (or earlier), the month's last day when
    it is shorter (31 August + 6 months: 28 or 29 February)."""
    total = moment.month - 1 + months
    year, month = moment.year + total // 12, total % 12 + 1
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def kept_until(update: LogbookPhotoUpdate) -> datetime | None:
    """When a saved update's originals go to the trash; None while it is
    pending, or when originals are kept for ever."""
    months = keep_months()
    if months is None or update.saved_at is None:
        return None
    return add_months(_aware(update.saved_at), months)


def _remove_empty_dir(path: Path, stop: Path) -> None:
    while path != stop and path.is_dir() and not any(path.iterdir()):
        path.rmdir()
        path = path.parent


def run(upload_folder: str, now: datetime | None = None) -> tuple[int, int]:
    """The daily job: originals kept long enough go to the trash, and
    originals in the trash for TRASH_DAYS are deleted. Returns how many of
    each."""
    now = now or datetime.now(UTC)
    root = Path(upload_folder)
    photos = root / PHOTOS_DIRNAME
    trashed = 0
    months = keep_months()
    if months is not None:
        due = (
            db.session.query(LogbookPhoto, LogbookPhotoUpdate.saved_at)
            .join(LogbookPhotoUpdate)
            .filter(
                LogbookPhotoUpdate.status == LogbookPhotoUpdateStatus.SAVED,
                LogbookPhotoUpdate.saved_at.isnot(None),
                LogbookPhoto.page_filename.isnot(None),
                LogbookPhoto.original_trashed_at.is_(None),
            )
            .all()
        )
        for photo, saved_at in due:
            if add_months(_aware(saved_at), months) > now:
                continue
            if not (photos / photo.page_filename).is_file():
                continue  # the original is then the only image of the page
            source = photos / photo.filename
            relpath = None
            if source.is_file():
                folder = f"{TRASH_ROOT}/{_TRASH_DIRNAME}/{uuid.uuid4().hex}"
                relpath = f"{folder}/{photo.filename}"
                target = root / relpath
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(source, target)
            photo.original_trash = relpath
            photo.original_trashed_at = now
            trashed += 1
    expired = LogbookPhoto.query.filter(
        LogbookPhoto.original_trash.isnot(None),
        LogbookPhoto.original_trashed_at < now - timedelta(days=TRASH_DAYS),
    ).all()
    for photo in expired:
        path = root / photo.original_trash
        path.unlink(missing_ok=True)
        _remove_empty_dir(path.parent, root / TRASH_ROOT)
        photo.original_trash = None
    db.session.commit()
    if trashed or expired:
        log.info(
            "Logbook photo originals: %s moved to the trash, %s deleted",
            trashed,
            len(expired),
        )
    return trashed, len(expired)
