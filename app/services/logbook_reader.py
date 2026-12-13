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
from datetime import date, timedelta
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


def _block(f: Any) -> str | None:
    """A recorded flight's block time as h:mm: arrival - departure, else
    the single-pilot or flight time."""
    if f.departure_time is not None and f.arrival_time is not None:
        minutes = (
            f.arrival_time.hour * 60
            + f.arrival_time.minute
            - f.departure_time.hour * 60
            - f.departure_time.minute
        ) % 1440
    else:
        hours = f.single_pilot_se if f.single_pilot_se is not None else f.flight_time
        if hours is None:
            return None
        minutes = round(float(hours) * 60)
    return f"{minutes // 60}:{minutes % 60:02d}"


def build_pilot_context(user_id: int, tenant_id: int, today: date) -> dict[str, Any]:
    """What the reader cross-checks a pilot-logbook page against: the
    pilot's recorded flights, and the hangar's aircraft's flights (a pilot
    row inside one's block times is that flight)."""
    from models import Aircraft, Flight, db  # pyright: ignore[reportMissingImports]
    from utils import _load_airport_names  # pyright: ignore[reportMissingImports]

    mine = (
        Flight.query.filter(
            db.or_(Flight.pic_user_id == user_id, Flight.second_crew_user_id == user_id)
        )
        .order_by(Flight.date.desc(), Flight.id.desc())
        .limit(_RECENT)
        .all()
    )
    mine.reverse()
    fleet = {a.id: a for a in Aircraft.query.filter_by(tenant_id=tenant_id).all()}

    def registration(f: Any) -> Any:
        ac = fleet.get(f.aircraft_id)
        return ac.registration if ac is not None else f.other_aircraft_registration

    def aircraft_type(f: Any) -> Any:
        ac = fleet.get(f.aircraft_id)
        return ac.model if ac is not None else f.other_aircraft_type

    recent = [
        {
            "id": f.id,
            "date": f.date.isoformat(),
            "from": f.departure_icao,
            "to": f.arrival_icao,
            "departure": _hm(f.departure_time),
            "arrival": _hm(f.arrival_time),
            "total": _block(f),
            "registration": registration(f),
            "type": aircraft_type(f),
        }
        for f in mine
    ]
    airfields = Counter(
        code
        for f in mine
        for code in (f.departure_icao, f.arrival_icao)
        if code and len(code) == 4 and code.isalpha() and code != "ZZZZ"
    )
    aircraft_flights = (
        Flight.query.filter(
            Flight.aircraft_id.in_(list(fleet)),
            Flight.date >= today - timedelta(days=120),
            Flight.takeoff_time.isnot(None),
            Flight.landing_time.isnot(None),
        )
        .order_by(Flight.date, Flight.takeoff_time)
        .all()
        if fleet
        else []
    )
    return {
        "today": today.isoformat(),
        "recent": recent,
        "airfields": dict(airfields),
        "registrations": sorted(
            {
                r
                for r in (
                    *(x["registration"] for x in recent),
                    *(a.registration for a in fleet.values()),
                )
                if r
            }
        ),
        "types": sorted({t for t in (x["type"] for x in recent) if t}),
        "pic_names": [],
        "aircraft_flights": [
            {
                "id": f.id,
                "date": f.date.isoformat(),
                "from": f.departure_icao,
                "to": f.arrival_icao,
                "takeoff": _hm(f.takeoff_time),
                "landing": _hm(f.landing_time),
            }
            for f in aircraft_flights
        ],
        "airfield_codes": sorted(
            code for code in _load_airport_names() if len(code) == 4 and code.isalpha()
        ),
    }


def _keep_snippets(rows: list[dict[str, Any]], folder: Path) -> None:
    """Each row as photographed, stored next to the photos for review."""
    for row in rows:
        encoded = row.pop("snippet_jpeg_b64", None)
        row["snippet"] = (
            images.store(folder, base64.b64decode(encoded)) if encoded else None
        )


def _keep_pages(photos: list[Any], pages: Any, folder: Path) -> None:
    """The straightened image of each photo, for the logbook archive (#690).
    The reader returns them in its own order of the photos: the left page
    first. A photo read again gets its new image; an image the reader
    couldn't make leaves the photo without one."""
    if not isinstance(pages, list):
        return
    ordered = sorted(photos, key=lambda p: p.slot != "left")
    for photo, encoded in zip(ordered, pages, strict=False):
        if not isinstance(encoded, str) or not encoded:
            continue
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError:
            continue
        if not data.startswith(b"\xff\xd8\xff"):  # a JPEG, nothing else
            continue
        old = photo.page_filename
        photo.page_filename = images.store(folder, data)
        if old:
            (folder / old).unlink(missing_ok=True)


# Rows of a later spread are numbered after this (spread 2: 1001, ...), so
# a row number stays unique across the spreads of an update (#725).
SPREAD_ROWS = 1000


def _value(row: dict[str, Any], name: str) -> Any:
    return ((row.get("fields") or {}).get(name) or {}).get("value")


def _duplicate(row: dict[str, Any]) -> bool:
    """A row matched to a row of an earlier spread (pages photographed
    twice, overlapping): already proposed once."""
    flight_id = row.get("flight_id")
    return (
        row.get("status") == "recorded" and isinstance(flight_id, int) and flight_id < 0
    )


def _chain(book: str, rows: list[dict[str, Any]], context: dict[str, Any]) -> None:
    """The new rows of one spread, as recorded flights the next spread
    continues from (counters, dates, airfields). Their ids are negative:
    a later row matching one is a duplicate, not a recorded flight."""
    recent = context.setdefault("recent", [])
    for row in rows:
        if row.get("status") != "new" or not _value(row, "date"):
            continue
        if book == "airframe":
            if _value(row, "flight_end") is None:
                continue
            recent.append(
                {
                    "id": -row["row"],
                    "date": _value(row, "date"),
                    "from": _value(row, "from"),
                    "to": _value(row, "to"),
                    "flight_end": _value(row, "flight_end"),
                    "engine_end": _value(row, "engine_end"),
                    "takeoff": _value(row, "takeoff"),
                    "landing": _value(row, "landing"),
                }
            )
        else:
            recent.append(
                {
                    "id": -row["row"],
                    "date": _value(row, "date"),
                    "from": _value(row, "from"),
                    "to": _value(row, "to"),
                    "departure": _value(row, "departure"),
                    "arrival": _value(row, "arrival"),
                    "total": _value(row, "se"),
                    "registration": _value(row, "registration"),
                    "type": None,
                }
            )


def _aircraft_flights(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """An earlier spread's new airframe rows, as flights a later pilot page
    can be linked to (their row given negative, to tell it apart from a row
    of the airframe page read alongside)."""
    return [
        {
            "id": f"airframe:{row['row']}",
            "airframe_row": -row["row"],
            "date": _value(row, "date"),
            "from": _value(row, "from"),
            "to": _value(row, "to"),
            "takeoff": _value(row, "takeoff"),
            "landing": _value(row, "landing"),
        }
        for row in rows
        if row.get("status") == "new" and _value(row, "date")
    ]


def _renumber(body: dict[str, Any], spread: int) -> None:
    """One spread's rows (and their links) numbered after the earlier
    spreads' rows, and marked with their spread (1, 2, ...)."""
    offset = (spread - 1) * SPREAD_ROWS
    for book in ("airframe", "pilot"):
        got = body.get(book)
        for row in got.get("rows") or [] if isinstance(got, dict) else []:
            row["row"] = int(row.get("row", 0)) + offset
            row["spread"] = spread
            linked = row.get("airframe_row")
            if isinstance(linked, int):
                row["airframe_row"] = -linked if linked < 0 else linked + offset
    body["links"] = [[a + offset, p + offset] for a, p in body.get("links") or []]


def read_update(update_id: int) -> None:
    """Send the update's photos (both logbooks in one reading, so each
    corrects the other) to the reader and store the result. Several
    spreads are read one after the other, each continuing where the
    previous one ended (#725). Runs inside an app context."""
    from models import (  # pyright: ignore[reportMissingImports]
        LogbookPhoto,
        LogbookPhotoUpdate,
        db,
    )

    update = db.session.get(LogbookPhotoUpdate, update_id)
    url = reader_url()
    if update is None or url is None:
        return
    folder = (
        Path(current_app.config.get("UPLOAD_FOLDER", "/data/uploads"))
        / "logbook-photos"
    )
    spreads: dict[int, dict[str, list[dict[str, Any]]]] = {}
    sent: dict[tuple[int, str], list[Any]] = {}  # the photos, as the reader orders them
    for p in (
        LogbookPhoto.query.filter_by(update_id=update.id)
        .order_by(LogbookPhoto.spread, LogbookPhoto.id)
        .all()
    ):
        sent.setdefault((p.spread, p.book), []).append(p)
        photo: dict[str, Any] = {
            "slot": p.slot,
            "jpeg_b64": base64.b64encode((folder / p.filename).read_bytes()).decode(),
        }
        if p.corners:
            photo["corners"] = p.corners  # placed by hand (#888)
        spreads.setdefault(p.spread, {}).setdefault(p.book, []).append(photo)
    context: dict[str, Any] = {}
    today = date.today()
    wanted = {book for photos in spreads.values() for book in photos}
    if "airframe" in wanted and update.aircraft_id is not None:
        context["airframe"] = build_context(update.aircraft_id, today)
    if "pilot" in wanted:
        context["pilot"] = build_pilot_context(
            update.created_by_user_id, update.tenant_id, today
        )
    if not context:
        return
    result: dict[str, Any] = {"links": [], "errors": {}}
    for index, number in enumerate(sorted(spreads)):
        photos = spreads[number]
        # A book that failed on an earlier spread isn't read further: the
        # next spread could not continue from it.
        books = {
            book: {"layout": layout, "photos": photos[book]}
            for book, layout in (("airframe", "airframe-be"), ("pilot", "pilot-easa"))
            if photos.get(book) and book in context and book not in result["errors"]
        }
        if not books:
            continue
        try:
            status, body = _post(
                url, {"books": books, "context": {b: context[b] for b in books}}
            )
        except (OSError, ValueError) as exc:
            log.warning("logbook reader unreachable: %s", exc)
            status, body = 0, {"error": UNREACHABLE}
        if status == 200:
            if len(spreads) > 1:
                _renumber(body, index + 1)
            result["links"] += body.get("links") or []
        for book in books:
            got = body.get(book) if status == 200 else None
            if isinstance(got, dict) and isinstance(got.get("rows"), list):
                placed = any("corners" in p for p in books[book]["photos"])
                if placed and got.get("corners") is not True:
                    # A reader from before #888 looks for the pages itself.
                    ignored = result.setdefault("corners_ignored", [])
                    if book not in ignored:
                        ignored.append(book)
                rows = [r for r in got["rows"] if not _duplicate(r)]
                _keep_snippets(rows, folder)
                _keep_pages(sent.get((number, book), []), got.get("pages"), folder)
                result.setdefault(book, []).extend(rows)
                _chain(book, rows, context[book])
                if book == "airframe" and "pilot" in context:
                    context["pilot"]["aircraft_flights"] = [
                        *context["pilot"].get("aircraft_flights", []),
                        *_aircraft_flights(rows),
                    ]
            else:
                error = (got or {}).get("error") if isinstance(got, dict) else None
                result["errors"][book] = str(error or body.get("error") or UNREACHABLE)[
                    :32
                ]
    if any(book in result for book in ("airframe", "pilot")):
        update.reading_status = ReadingStatus.DONE
        update.reading_error = None
        update.reading_result = json.dumps(result)
    else:
        update.reading_status = ReadingStatus.FAILED
        update.reading_error = next(iter(result["errors"].values()))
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


# A counter photo on the flight form (#641): read while the pilot fills the
# form, so it must answer quickly or not at all.
_COUNTER_TIMEOUT = 60


def last_counter(aircraft_id: int, kind: str) -> float | None:
    """The aircraft's last recorded `kind` ("flight" or "engine") counter
    reading, the reader's best clue to what a new photo shows."""
    from models import Flight  # pyright: ignore[reportMissingImports]

    column = (
        Flight.flight_time_counter_end
        if kind == "flight"
        else Flight.engine_time_counter_end
    )
    row = (
        Flight.query.with_entities(column)
        .filter(Flight.aircraft_id == aircraft_id, column.isnot(None))
        .order_by(Flight.date.desc(), Flight.id.desc())
        .first()
    )
    return float(row[0]) if row else None


def read_counter(jpeg: bytes, kind: str, previous: float | None) -> float | None:
    """What a photo of the aircraft's `kind` hour counter reads, or None (no
    reader, nothing readable, or no answer in time)."""
    url = reader_url()
    if url is None:
        return None
    payload = {
        "photo": {"jpeg_b64": base64.b64encode(jpeg).decode()},
        "previous": previous,
        "kind": kind,
    }
    request = urllib.request.Request(
        f"{url}/counter",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=_COUNTER_TIMEOUT) as response:  # nosec B310  # scheme restricted to http(s) in reader_url()
            body = json.load(response)
    except (OSError, ValueError):
        # Unreachable, an error status, a timeout or a bad answer: the pilot
        # types the value, as without a reader.
        return None
    value = body.get("value") if isinstance(body, dict) else None
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return round(float(value), 1) if 0 <= value < 10_000_000 else None
