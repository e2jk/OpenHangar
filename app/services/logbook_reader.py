"""Client of the logbook reader (#695): the companion container that reads
photos of paper logbooks. Off unless OPENHANGAR_LOGBOOK_READER_URL is set.

After an upload, the airframe-logbook photos are sent to the reader in a
background thread, with what the reader needs to cross-check its reading
(the aircraft's recent recorded flights, usual airfields and pilots). The
proposed rows are stored on the pending update for review.
"""

import base64
import json
import logging
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

from flask import Flask, current_app

from services import images  # pyright: ignore[reportMissingImports]

log = logging.getLogger(__name__)

# The reader takes a few minutes per page (CPU only); allow for a queue.
_TIMEOUT = 3600
_RECENT = 40
# Error codes the reader returns, plus our own; shown translated on the page.
UNREACHABLE = "unreachable"


class ReadingStatus:
    QUEUED = "queued"
    DONE = "done"
    FAILED = "failed"


def reader_url() -> str | None:
    """The reader's base URL; only http(s) is accepted."""
    url = os.environ.get("OPENHANGAR_LOGBOOK_READER_URL", "").strip().rstrip("/")
    if not url:
        return None
    if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
        log.warning("OPENHANGAR_LOGBOOK_READER_URL ignored: not an http(s) URL")
        return None
    return url


def _hm(value: Any) -> str | None:
    return value.strftime("%H:%M") if value is not None else None


def build_context(aircraft_id: int, today: date) -> dict[str, Any]:
    """What the reader cross-checks its reading against."""
    from models import Flight, User, db  # pyright: ignore[reportMissingImports]
    from utils import _load_airport_names  # pyright: ignore[reportMissingImports]

    flights = (
        Flight.query.filter(
            Flight.aircraft_id == aircraft_id,
            Flight.flight_time_counter_end.isnot(None),
        )
        .order_by(Flight.date.desc(), Flight.id.desc())
        .limit(_RECENT)
        .all()
    )
    flights.reverse()
    recent = [
        {
            "id": f.id,
            "date": f.date.isoformat(),
            "from": f.departure_icao,
            "to": f.arrival_icao,
            "flight_end": float(f.flight_time_counter_end),
            "engine_end": float(f.engine_time_counter_end)
            if f.engine_time_counter_end is not None
            else None,
            "takeoff": _hm(f.takeoff_time or f.departure_time),
            "landing": _hm(f.landing_time or f.arrival_time),
        }
        for f in flights
    ]
    airfields = Counter(
        code
        for f in flights
        for code in (f.departure_icao, f.arrival_icao)
        if code and len(code) == 4 and code.isalpha() and code != "ZZZZ"
    )
    pilots: list[str] = []
    for f in flights:
        name = f.pic_name
        if not name and f.pic_user_id:
            user = db.session.get(User, f.pic_user_id)
            # Paper logbooks carry the surname.
            name = (user.name or "").split()[-1] if user and user.name else None
        if name and name.upper() not in pilots:
            pilots.append(name.upper())
    return {
        "today": today.isoformat(),
        "recent": recent,
        "airfields": dict(airfields),
        "pilots": pilots,
        "previous_pilot": pilots[-1] if pilots else None,
        "airfield_codes": sorted(
            code for code in _load_airport_names() if len(code) == 4 and code.isalpha()
        ),
    }


def _post(url: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    request = urllib.request.Request(
        f"{url}/read",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:  # nosec B310  # scheme restricted to http(s) in reader_url()
            return response.status, json.load(response)
    except urllib.error.HTTPError as exc:
        try:
            body = json.load(exc)
        except ValueError:
            body = {}
        return exc.code, body


def read_update(update_id: int) -> None:
    """Send the update's airframe photos to the reader and store the result.
    Runs inside an app context."""
    from models import (  # pyright: ignore[reportMissingImports]
        LogbookPhoto,
        LogbookPhotoUpdate,
        db,
    )

    update = db.session.get(LogbookPhotoUpdate, update_id)
    url = reader_url()
    if update is None or url is None or update.aircraft_id is None:
        return
    folder = (
        Path(current_app.config.get("UPLOAD_FOLDER", "/data/uploads"))
        / "logbook-photos"
    )
    photos = [
        {
            "slot": p.slot,
            "jpeg_b64": base64.b64encode((folder / p.filename).read_bytes()).decode(),
        }
        for p in LogbookPhoto.query.filter_by(update_id=update.id, book="airframe")
        .order_by(LogbookPhoto.id)
        .all()
    ]
    payload = {
        "layout": "airframe-be",
        "photos": photos,
        "context": build_context(update.aircraft_id, date.today()),
    }
    try:
        status, body = _post(url, payload)
    except (OSError, ValueError) as exc:
        log.warning("logbook reader unreachable: %s", exc)
        status, body = 0, {"error": UNREACHABLE}
    if status == 200 and isinstance(body.get("rows"), list):
        rows = body["rows"]
        for row in rows:
            # Each row as photographed, kept next to the photos for review.
            encoded = row.pop("snippet_jpeg_b64", None)
            row["snippet"] = (
                images.store(folder, base64.b64decode(encoded)) if encoded else None
            )
        update.reading_status = ReadingStatus.DONE
        update.reading_error = None
        update.reading_result = json.dumps(rows)
    else:
        update.reading_status = ReadingStatus.FAILED
        update.reading_error = str(body.get("error") or UNREACHABLE)[:32]
    db.session.commit()


def _run(app: Flask, update_id: int) -> None:
    with app.app_context():
        read_update(update_id)


def start(update_id: int) -> None:
    """Read the update in the background (the reader takes minutes)."""
    app = current_app._get_current_object()  # type: ignore[attr-defined]
    threading.Thread(
        target=_run, args=(app, update_id), daemon=True, name="logbook-reader"
    ).start()
