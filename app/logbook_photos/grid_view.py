"""Logbook photos shown in the several-flights grid (#885): a second view
of a reading, next to the review page (logbook_photos.review).

One grid line per paper line, in page order, each followed by the photo of
that line. A new flight is a line filled in from what was read (an airframe
row and its linked pilot-logbook row together); a recorded flight is a line
with its recorded values locked and the values it lacks open (filled in
from the photo), never overwriting one. The grid's own checks, carry-down
and calculations work across both.
"""

from dataclasses import dataclass, field
from datetime import date, time
from decimal import Decimal
from typing import Any

from flask_babel import gettext as _
from flights import grid  # pyright: ignore[reportMissingImports]
from models import Aircraft, User, db  # pyright: ignore[reportMissingImports]

from logbook_photos.review import Invalid, Row  # pyright: ignore[reportMissingImports]

# The reading's columns as grid columns.
_FROM_READING = {
    "airframe": {
        "date": "date",
        "pilot": "pilot",
        "from": "from",
        "to": "to",
        "takeoff": "takeoff",
        "landing": "landing",
        "pax": "pax",
        "landings": "landings",
        "flight_end": "flight_end",
        "engine_end": "engine_end",
    },
    "pilot": {
        "date": "date",
        "registration": "registration",
        "from": "from",
        "departure": "off",
        "to": "to",
        "arrival": "on",
        "landings_night": "night_landings",
        "night": "night",
    },
}
# A recorded flight's value of each grid column (role: see _role).
ATTRS = {
    "date": "date",
    "pilot": "pic_name",
    "from": "departure_icao",
    "to": "arrival_icao",
    "off": "departure_time",
    "takeoff": "takeoff_time",
    "landing": "landing_time",
    "on": "arrival_time",
    "flight_start": "flight_time_counter_start",
    "flight_end": "flight_time_counter_end",
    "flight_time": "flight_time",
    "engine_start": "engine_time_counter_start",
    "engine_end": "engine_time_counter_end",
    "engine_time": "engine_time",
    "landings": "landing_count",
    "night_landings": "landings_night",
    "night": "night_time",
    "pax": "passenger_count",
    "fuel": "fuel_remaining_qty",
    "notes": "notes",
}


@dataclass
class Meta:
    """What the page needs to know about a grid line beyond its values."""

    key: str = ""  # the paper row ("a3", "p5"); empty for a line typed in
    recorded: bool = False
    locked: set[str] = field(default_factory=set)
    doubtful: set[str] = field(default_factory=set)
    conflicts: dict[str, str] = field(default_factory=dict)  # name -> read
    strips: list[tuple[str, int]] = field(default_factory=list)  # (book, row)
    label: str = ""


def _text(value: Any) -> str:
    """A recorded value as typed in the grid."""
    if isinstance(value, date):
        return value.strftime("%d/%m/%Y")
    if isinstance(value, time):
        return value.strftime("%H:%M")
    if isinstance(value, Decimal | float):
        return f"{float(value):.1f}"
    return str(value)


def _read_text(name: str, read: str) -> str:
    if name == "date":
        try:
            return date.fromisoformat(read).strftime("%d/%m/%Y")
        except ValueError:
            return read
    return read


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == "ZZZZ"


def _pilot_role(row: Row | None) -> str:
    """The user's role from their pilot-logbook row: PIC or dual time."""
    if row is None:
        return "none"
    if row.cell("dual").read and not row.cell("pic_time").read:
        return "dual"
    return "pic"


def _merge(line: dict[str, str], meta: Meta, row: Row) -> None:
    """Add a row's read values to a line (only where the line has none)."""
    for read_name, name in _FROM_READING[row.book].items():
        cell = row.cell(read_name)
        if cell.read is None or line.get(name):
            continue
        line[name] = _read_text(name, cell.read)
        if cell.source == "doubtful":
            meta.doubtful.add(name)
    if row.book == "pilot" and not line.get("landings"):
        day = row.cell("landings_day").read
        night = row.cell("landings_night").read
        if day is not None or night is not None:
            line["landings"] = str(int(day or 0) + int(night or 0))
    if row.snippet:
        meta.strips.append((row.book, row.number))


def _recorded_line(row: Row, user_id: int) -> tuple[dict[str, str], Meta]:
    flight = row.flight
    meta = Meta(key=row.key, recorded=True, label=row.label)
    line: dict[str, str] = {}
    aircraft = flight.aircraft
    line["registration"] = (
        aircraft.registration
        if aircraft is not None
        else flight.other_aircraft_registration
    ) or ""
    meta.locked.add("registration")
    for name, attr in ATTRS.items():
        value = getattr(flight, attr)
        if name == "pilot" and value is None and flight.pic_user_id is not None:
            user = db.session.get(User, flight.pic_user_id)
            value = user.display_name if user is not None else None
        if not _empty(value):
            line[name] = _text(value)
            meta.locked.add(name)
    for cell in row.conflicts:
        column = _FROM_READING[row.book].get(cell.name)
        if column and cell.read is not None:
            meta.conflicts[column] = _read_text(column, cell.read)
    if user_id in (flight.pic_user_id, flight.second_crew_user_id):
        line["role"] = "pic" if flight.pic_user_id == user_id else "dual"
        meta.locked.add("role")
    else:
        # In the user's pilot logbook: they were on it.
        line["role"] = _pilot_role(row) if row.book == "pilot" else "none"
    _merge(line, meta, row)
    return line, meta


def build(
    groups: dict[str, dict[str, list[Row]]],
    registration: str,
    user_id: int,
) -> tuple[list[dict[str, str]], list[Meta]]:
    """The grid lines of a reading, in paper order: the airframe logbook's
    rows (a new one with its linked pilot row), then the pilot rows of
    flights not on these airframe pages."""
    lines: list[dict[str, str]] = []
    metas: list[Meta] = []
    by_flight: dict[int, int] = {}
    airframe = groups.get("airframe") or {}
    for row in sorted(
        [
            *airframe.get("complete", []),
            *airframe.get("enriched", []),
            *airframe.get("new", []),
        ],
        key=lambda r: r.number,
    ):
        if row.flight is not None:
            line, meta = _recorded_line(row, user_id)
            by_flight[row.flight.id] = len(lines)
        else:
            line = {"registration": registration}
            meta = Meta(key=row.key, label=row.label)
            _merge(line, meta, row)
            line["role"] = _pilot_role(row.partner)
            if row.partner is not None:
                _merge(line, meta, row.partner)
        lines.append(line)
        metas.append(meta)
    pilot = groups.get("pilot") or {}
    for row in sorted(
        [*pilot.get("complete", []), *pilot.get("enriched", []), *pilot.get("new", [])],
        key=lambda r: r.number,
    ):
        if row.flight is not None and row.flight.id in by_flight:
            index = by_flight[row.flight.id]
            _merge(lines[index], metas[index], row)
            if "role" not in metas[index].locked:
                lines[index]["role"] = _pilot_role(row)
            continue
        if row.flight is not None:
            line, meta = _recorded_line(row, user_id)
        else:
            line = {"role": _pilot_role(row)}
            meta = Meta(key=row.key, label=row.label)
            _merge(line, meta, row)
        lines.append(line)
        metas.append(meta)
    return lines, metas


def rows_by_key(groups: dict[str, dict[str, list[Row]]]) -> dict[str, Row]:
    """Every row of a reading by its key (a linked pilot row too)."""
    rows: dict[str, Row] = {}
    for book in groups.values():
        for group in book.values():
            for row in group:
                rows[row.key] = row
                if row.partner is not None:
                    rows[row.partner.key] = row.partner
    return rows


@dataclass
class Saved:
    out: grid.Outcome
    lines: list[dict[str, str]]
    completed: list[Any] = field(default_factory=list)


def _complete(
    index: int,
    text: dict[str, str],
    flight: Any,
    out: grid.Outcome,
    user_id: int,
) -> bool:
    """Fill a recorded flight's empty values from its grid line (never one
    it has); the user's role too when they aren't on the flight yet.
    Whether anything changed."""
    line = grid._Line(index, text, out)
    line.parse()
    values = dict(line.values)
    capacity = (
        grid.fuel_capacity(flight.aircraft) if flight.aircraft is not None else None
    )
    try:
        values["fuel"] = grid.parse_fuel(text.get("fuel", ""), capacity)
    except Invalid as exc:
        line.error("fuel", str(exc))
    notes = text.get("notes") or None
    if notes is not None and len(notes) > grid.NOTES_MAX:
        line.error("notes", _("This note is too long."))
    values["notes"] = notes
    if any(k.startswith(f"r{index}_") for k in out.errors):
        return False
    changed = False
    for name, attr in ATTRS.items():
        if values.get(name) is not None and _empty(getattr(flight, attr)):
            setattr(flight, attr, values[name])
            changed = True
    role = text.get("role")
    if (
        role in ("pic", "dual")
        and flight.pic_user_id is None
        and (flight.second_crew_user_id is None)
    ):
        from flights.routes import (  # pyright: ignore[reportMissingImports]
            apply_pilot_identity,
        )

        apply_pilot_identity(flight, flight.aircraft, user_id, role)
        changed = True
    return changed


def save(
    form: Any,
    groups: dict[str, dict[str, list[Row]]],
    fleet: dict[str, Aircraft],
    hint: Any,
    user_id: int,
) -> Saved:
    """Check the grid of a reading; when it's all valid, the new flights to
    add and the recorded flights completed (not committed). A line of a
    paper row left out (unticked) is skipped."""
    rows = rows_by_key(groups)
    texts = grid.lines_from(form)
    recorded: dict[int, Any] = {}
    skip: set[int] = set()
    for index in range(len(texts)):
        row = rows.get(form.get(f"r{index}_row", ""))
        if row is not None and row.flight is not None:
            recorded[index] = row.flight
            skip.add(index)
        elif row is not None and form.get(f"r{index}_include") != "1":
            skip.add(index)
    out = grid.Outcome()
    completed = [
        flight
        for index, flight in recorded.items()
        if _complete(index, texts[index], flight, out, user_id)
    ]
    out, lines = grid.save(form, fleet, hint, skip=skip, out=out)
    if out.errors:
        out.created = []
        completed = []
    return Saved(out, lines, completed)


def metas_for(
    form: Any,
    lines: list[dict[str, str]],
    groups: dict[str, dict[str, list[Row]]],
    user_id: int,
) -> list[Meta]:
    """The lines' metas for a grid sent back with corrections."""
    rows = rows_by_key(groups)
    metas = []
    for index in range(len(lines)):
        row = rows.get(form.get(f"r{index}_row", ""))
        if row is None:
            metas.append(Meta())
        elif row.flight is not None:
            metas.append(_recorded_line(row, user_id)[1])
        else:
            meta = Meta(key=row.key, label=row.label)
            _merge({}, meta, row)
            if row.partner is not None:
                _merge({}, meta, row.partner)
            metas.append(meta)
    return metas
