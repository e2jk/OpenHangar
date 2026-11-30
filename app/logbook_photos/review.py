"""Reviewing what was read from airframe-logbook photos and saving it (#696).

Each row read from the photos is in one of three groups:
1. complete: the flight is recorded and the page adds nothing to it;
2. enriched: the flight is recorded and the page has values it lacks (or
   says something different from a recorded value: a conflict, shown but
   never applied);
3. new: not recorded yet.

Groups 2 and 3 are laid out like the paper page and saved only on
confirmation: new rows become flights the way the airframe spreadsheet
import creates them, enriched rows only fill values that are still empty.
"""

import re
from dataclasses import dataclass, field
from datetime import date, time
from typing import Any

from flask_babel import gettext as _
from flights.airframe_import import (  # pyright: ignore[reportMissingImports]
    _fields_to_flight_entry_kwargs,
)
from models import (  # pyright: ignore[reportMissingImports]
    Flight,
    User,
    db,
    fits_column,
)

# The airframe logbook's columns, in the paper's order: (reading field,
# Flight column, column of the row strip that shows it).
COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("date", "date", "date"),
    ("pilot", "pic_name", "pilot"),
    ("from", "departure_icao", "from"),
    ("to", "arrival_icao", "to"),
    ("takeoff", "takeoff_time", "takeoff"),
    ("landing", "landing_time", "landing"),
    ("pax", "passenger_count", "pax"),
    ("landings", "landing_count", "landings"),
    ("flight_end", "flight_time_counter_end", "flight"),
    ("engine_end", "engine_time_counter_end", "engine"),
)
STRIP_COLUMN = {name: strip for name, _attr, strip in COLUMNS}
_ICAO = re.compile(r"^[A-Z]{4}$")
_TIME = re.compile(r"^([01]?\d|2[0-3]):?([0-5]\d)$")


def labels() -> dict[str, str]:
    return {
        "date": _("Date"),
        "pilot": _("Pilot"),
        "from": _("From"),
        "to": _("To"),
        "takeoff": _("Takeoff"),
        "landing": _("Landing"),
        "pax": _("Passengers"),
        "landings": _("Landings"),
        "flight_end": _("Flight counter"),
        "engine_end": _("Engine counter"),
    }


def _shown(name: str, value: Any) -> str | None:
    """A recorded or read value as text, comparable between both."""
    if value is None or value == "":
        return None
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        return value.strftime("%H:%M")
    if name in ("from", "to"):
        code = str(value).strip().upper()
        return None if code in ("", "ZZZZ") else code
    if name in ("flight_end", "engine_end"):
        return f"{float(value):.1f}"
    if name == "pilot":
        # Paper logbooks carry the surname: compare that.
        words = str(value).split()
        return words[-1].upper() if words else None
    return str(value).strip()


def _recorded(flight: Any, attr: str) -> Any:
    """A recorded flight's value; its pilot is also known by account."""
    value = getattr(flight, attr)
    if attr == "pic_name" and value is None and flight.pic_user_id is not None:
        user = db.session.get(User, flight.pic_user_id)
        value = user.name if user is not None else None
        return value or "?"  # a pilot with an account but no name: not missing
    return value


@dataclass
class Cell:
    name: str
    read: str | None  # what the page says
    source: str  # "read" | "implied" | "doubtful"
    recorded: str | None = None  # the recorded flight's value
    kind: str = "new"  # "new" | "recorded" | "add" | "conflict"


@dataclass
class Row:
    number: int
    snippet: str | None
    columns: dict[str, list[int]]
    cells: list[Cell]
    flight: Any = None
    starts: dict[str, float | None] = field(default_factory=dict)

    @property
    def adds(self) -> list[Cell]:
        return [c for c in self.cells if c.kind == "add"]

    @property
    def conflicts(self) -> list[Cell]:
        return [c for c in self.cells if c.kind == "conflict"]


def build(rows: list[dict[str, Any]], aircraft_id: int) -> dict[str, list[Row]]:
    """The reading's rows in their three groups."""
    groups: dict[str, list[Row]] = {"complete": [], "enriched": [], "new": []}
    for raw in rows:
        fields = raw.get("fields") or {}
        flight = None
        if raw.get("status") == "recorded" and raw.get("flight_id"):
            flight = Flight.query.filter_by(
                id=raw["flight_id"], aircraft_id=aircraft_id
            ).first()
        cells = []
        for name, attr, _strip in COLUMNS:
            got = fields.get(name) or {}
            cell = Cell(name, _shown(name, got.get("value")), got.get("source", ""))
            if flight is not None:
                cell.recorded = _shown(name, _recorded(flight, attr))
                if cell.recorded is None:
                    cell.kind = "add" if cell.read is not None else "recorded"
                elif (
                    cell.read is not None
                    and cell.source == "read"
                    and cell.read != cell.recorded
                ):
                    cell.kind = "conflict"
                else:
                    cell.kind = "recorded"
            cells.append(cell)
        row = Row(
            number=int(raw.get("row", 0)),
            snippet=raw.get("snippet"),
            columns=raw.get("columns") or {},
            cells=cells,
            flight=flight,
            starts={
                "flight": (fields.get("flight_start") or {}).get("value"),
                "engine": (fields.get("engine_start") or {}).get("value"),
            },
        )
        if flight is None:
            groups["new"].append(row)
        elif row.adds or row.conflicts:
            groups["enriched"].append(row)
        else:
            groups["complete"].append(row)
    return groups


class Invalid(ValueError):
    pass


def _parse(name: str, text: str) -> Any:
    """A form value for a column (None when empty), or Invalid."""
    text = text.strip()
    if not text:
        return None
    if name == "date":
        try:
            return date.fromisoformat(text)
        except ValueError:
            raise Invalid(_("Enter a date as YYYY-MM-DD.")) from None
    if name in ("takeoff", "landing"):
        m = _TIME.match(text)
        if not m:
            raise Invalid(_("Enter a time as HH:MM."))
        return time(int(m.group(1)), int(m.group(2)))
    if name in ("from", "to"):
        code = text.upper()
        if not _ICAO.match(code):
            raise Invalid(_("Enter a four-letter ICAO code."))
        return code
    if name in ("pax", "landings"):
        if not text.isdigit() or int(text) > 99:
            raise Invalid(_("Enter a whole number."))
        return int(text)
    if name in ("flight_end", "engine_end"):
        try:
            value = round(float(text.replace(",", ".")), 1)
        except ValueError:
            raise Invalid(_("Enter a counter value, like 1234.5.")) from None
        if not 0 <= value < 10_000_000:
            raise Invalid(_("Enter a counter value, like 1234.5."))
        return value
    # pilot
    if not fits_column(Flight.__table__.c.pic_name, text):
        raise Invalid(_("This name is too long."))
    return text


@dataclass
class Outcome:
    created: list[Any] = field(default_factory=list)
    completed: int = 0
    errors: dict[str, str] = field(default_factory=dict)


def save(
    groups: dict[str, list[Row]], form: Any, aircraft_id: int
) -> tuple[Outcome, list[Any]]:
    """Check the form; when it's all valid, the flights to add and the
    recorded flights completed (not yet committed). Rows are visited in page
    order so each new row's counters start where the previous row ended."""
    out = Outcome()
    rows = sorted(
        [*groups["complete"], *groups["enriched"], *groups["new"]],
        key=lambda r: r.number,
    )
    prev: dict[str, float | None] = {}
    changes: list[tuple[Any, str, Any]] = []
    for row in rows:
        key = f"r{row.number}"
        included = form.get(f"{key}_include") == "1"
        if row.flight is not None:
            # Each value to add is ticked on its own (hard-to-read ones start
            # unticked: a dash on paper is easily read as something).
            for cell in row.adds:
                if form.get(f"{key}_{cell.name}_add") == "1":
                    attr = next(a for n, a, _s in COLUMNS if n == cell.name)
                    try:
                        value = _parse(cell.name, form.get(f"{key}_{cell.name}", ""))
                    except Invalid as exc:
                        out.errors[f"{key}_{cell.name}"] = str(exc)
                        continue
                    if value is not None:
                        changes.append((row.flight, attr, value))
            prev = {
                "flight": _float(row.flight.flight_time_counter_end),
                "engine": _float(row.flight.engine_time_counter_end),
            }
            continue
        values: dict[str, Any] = {}
        for name, _attr, _strip in COLUMNS:
            try:
                values[name] = _parse(name, form.get(f"{key}_{name}", ""))
            except Invalid as exc:
                values[name] = None
                if included:
                    out.errors[f"{key}_{name}"] = str(exc)
        starts = {
            "flight": prev.get("flight", row.starts.get("flight")),
            "engine": prev.get("engine", row.starts.get("engine")),
        }
        prev = {"flight": values["flight_end"], "engine": values["engine_end"]}
        if not included:
            continue
        if values["date"] is None:
            out.errors.setdefault(f"{key}_date", _("A flight needs a date."))
            continue
        for counter in ("flight", "engine"):
            end = values[f"{counter}_end"]
            if (
                end is not None
                and starts[counter] is not None
                and end < starts[counter]
            ):
                out.errors[f"{key}_{counter}_end"] = _(
                    "Lower than where the previous row ended (%(start)s).",
                    start=f"{starts[counter]:.1f}",
                )
        fields = {
            "date": values["date"],
            "departure_icao": values["from"],
            "arrival_icao": values["to"],
            "takeoff_time": values["takeoff"],
            "landing_time": values["landing"],
            "passenger_count": values["pax"],
            "landing_count": values["landings"],
            "flight_counter_start": starts["flight"],
            "flight_counter_end": values["flight_end"],
            "engine_counter_start": starts["engine"],
            "engine_counter_end": values["engine_end"],
        }
        for counter in ("flight", "engine"):
            start, end = (
                fields[f"{counter}_counter_start"],
                fields[f"{counter}_counter_end"],
            )
            if start is not None and end is not None and end >= start:
                fields[f"{counter}_time"] = round(end - start, 1)
        out.created.append(
            Flight(
                aircraft_id=aircraft_id,
                source="import",
                pic_name=values["pilot"],
                **_fields_to_flight_entry_kwargs(fields),
            )
        )
    completed = {id(f) for f, _a, _v in changes}
    out.completed = len(completed)
    return out, changes


def _float(value: Any) -> float | None:
    return float(value) if value is not None else None


def apply(changes: list[tuple[Any, str, Any]]) -> None:
    """Fill the recorded flights' empty values (never overwrite one; an
    unknown-airfield placeholder counts as empty)."""
    for flight, attr, value in changes:
        if getattr(flight, attr) in (None, "ZZZZ"):
            setattr(flight, attr, value)
    for flight in {id(f): f for f, _a, _v in changes}.values():
        for counter, length in (("flight", "flight_time"), ("engine", "engine_time")):
            start = getattr(flight, f"{counter}_time_counter_start")
            end = getattr(flight, f"{counter}_time_counter_end")
            if (
                getattr(flight, length) is None
                and start is not None
                and end is not None
                and end >= start
            ):
                setattr(flight, length, round(float(end) - float(start), 1))
