"""Reviewing what was read from logbook photos and saving it (#696).

Both logbooks are read together: a pilot-logbook row that is the same
flight as an airframe-logbook row is linked to it, and saved with it as one
flight (the counters from the airframe page, the block and function times
from the pilot's). Not every flight is in both books: another pilot's
flight is only in the airframe logbook, a flight on another aircraft only in
the pilot's.

Each row is in one of three groups:
1. complete: the flight is recorded and the page adds nothing to it;
2. enriched: the flight is recorded and the page has values it lacks (or
   says something different from a recorded value: a conflict, shown but
   never applied);
3. new: not recorded yet.

Groups 2 and 3 are laid out like the paper pages and saved only on
confirmation: new airframe rows become flights the way the airframe
spreadsheet import creates them, new pilot rows the way the pilot-logbook
import does; enriched rows only fill values that are still empty.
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
from pilots.logbook_import import (  # pyright: ignore[reportMissingImports]
    _assign_pilot_identity,
)
from services.logbook_duration import round_hours, round_seconds
from services.logbook_reader import SPREAD_ROWS  # pyright: ignore[reportMissingImports]


@dataclass(frozen=True)
class Column:
    name: str  # the reading's field
    attr: str  # the Flight column ("" when derived)
    strip: str  # the row strip's column that shows it
    kind: str  # how it is parsed and shown


# The paper pages' columns, in their order.
COLUMNS: dict[str, tuple[Column, ...]] = {
    "airframe": (
        Column("date", "date", "date", "date"),
        Column("pilot", "pic_name", "pilot", "name"),
        Column("from", "departure_icao", "from", "icao"),
        Column("to", "arrival_icao", "to", "icao"),
        Column("takeoff", "takeoff_time", "takeoff", "time"),
        Column("landing", "landing_time", "landing", "time"),
        Column("pax", "passenger_count", "pax", "count"),
        Column("landings", "landing_count", "landings", "count"),
        Column("flight_end", "flight_time_counter_end", "flight", "counter"),
        Column("engine_end", "engine_time_counter_end", "engine", "counter"),
    ),
    "pilot": (
        Column("date", "date", "date", "date"),
        Column("registration", "", "registration", "registration"),
        Column("from", "departure_icao", "from", "icao"),
        Column("departure", "departure_time", "departure", "time"),
        Column("to", "arrival_icao", "to", "icao"),
        Column("arrival", "arrival_time", "arrival", "time"),
        Column("landings_day", "landings_day", "landings_day", "count"),
        Column("landings_night", "landings_night", "landings_night", "count"),
        Column("night", "night_time", "night", "duration"),
        Column("se", "single_pilot_se", "se", "duration"),
        Column("pic_time", "function_pic", "pic_time", "duration"),
        Column("dual", "function_dual", "dual", "duration"),
    ),
}
# A linked pilot row adds these to its airframe row (the rest it shares).
PILOT_EXTRA = tuple(
    c for c in COLUMNS["pilot"] if c.name not in ("date", "registration", "from", "to")
)
_ICAO = re.compile(r"^[A-Z]{4}$")
_TIME = re.compile(r"^([01]?\d|2[0-3]):?([0-5]\d)$")
_DURATION = re.compile(r"^(\d{1,2})[:h](\d{2})$")


def labels() -> dict[str, str]:
    return {
        "date": _("Date"),
        "pilot": _("Pilot"),
        "registration": _("Registration"),
        "from": _("From"),
        "to": _("To"),
        "takeoff": _("Takeoff time"),
        "landing": _("Landing time"),
        "departure": _("Block off"),
        "arrival": _("Block on"),
        "pax": _("Passengers"),
        "landings": _("Landings"),
        "landings_day": _("Day landings"),
        "landings_night": _("Night landings"),
        "flight_end": _("Flight counter"),
        "engine_end": _("Engine counter"),
        "night": _("Night"),
        "se": _("Single-engine"),
        "pic_time": _("PIC"),
        "dual": _("Dual"),
    }


def _hours(value: Any) -> float:
    """A duration as hours (tenths, as stored): from h:mm text or a number
    (never empty: callers check)."""
    if isinstance(value, str):
        m = _DURATION.match(value.strip())
        if m:
            return round_seconds(3600 * int(m.group(1)) + 60 * int(m.group(2)))
    return round_hours(float(value))


def _shown(column: Column, value: Any) -> str | None:
    """A recorded or read value as text, comparable between both."""
    if value is None or value == "":
        return None
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        return value.strftime("%H:%M")
    if column.kind == "icao":
        code = str(value).strip().upper()
        return None if code in ("", "ZZZZ") else code
    if column.kind == "counter":
        return f"{float(value):.1f}"
    if column.kind == "duration":
        minutes = round(_hours(value) * 60)
        return f"{minutes // 60}:{minutes % 60:02d}"
    if column.kind == "name":
        # Paper logbooks carry the surname: compare that.
        words = str(value).split()
        return words[-1].upper() if words else None
    if column.kind == "registration":
        return str(value).strip().upper().replace("-", "") or None
    return str(value).strip()


def _recorded(flight: Any, column: Column) -> Any:
    """A recorded flight's value for a column."""
    if column.kind == "registration":
        aircraft = getattr(flight, "aircraft", None)
        return (
            aircraft.registration
            if aircraft is not None
            else flight.other_aircraft_registration
        )
    value = getattr(flight, column.attr)
    if column.attr == "pic_name" and value is None and flight.pic_user_id is not None:
        # The pilot is also known by account: not missing.
        user = db.session.get(User, flight.pic_user_id)
        value = user.name if user is not None else None
        return value or "?"
    return value


@dataclass
class Cell:
    column: Column
    read: str | None  # what the page says
    source: str  # "read" | "implied" | "doubtful"
    recorded: str | None = None  # the recorded flight's value
    kind: str = "new"  # "new" | "recorded" | "add" | "conflict"

    @property
    def name(self) -> str:
        return self.column.name


@dataclass
class Row:
    book: str
    number: int
    snippet: str | None
    columns: dict[str, list[int]]
    cells: list[Cell]
    flight: Any = None
    starts: dict[str, float | None] = field(default_factory=dict)
    partner: "Row | None" = None  # the linked pilot row of an airframe row
    spread: int | None = None  # of several spreads read in order (#725)

    @property
    def label(self) -> str:
        """The row as found on paper: "Row 3", or "Spread 2, row 3"."""
        if self.spread is None:
            return str(_("Row %(n)s", n=self.number))
        return str(
            _(
                "Spread %(spread)s, row %(n)s",
                spread=self.spread,
                n=self.number - (self.spread - 1) * SPREAD_ROWS,
            )
        )

    @property
    def key(self) -> str:
        return f"{self.book[0]}{self.number}"

    @property
    def adds(self) -> list[Cell]:
        return [c for c in self.cells if c.kind == "add"]

    @property
    def conflicts(self) -> list[Cell]:
        return [c for c in self.cells if c.kind == "conflict"]

    def cell(self, name: str) -> Cell:
        return next(c for c in self.cells if c.name == name)


def normalise(result: Any) -> dict[str, Any]:
    """A stored reading: {"airframe": rows, "pilot": rows, "links", "errors"}
    (readings stored before both books were read together were a list of
    airframe rows)."""
    if isinstance(result, list):
        return {"airframe": result, "links": [], "errors": {}}
    return dict(result or {})


def _row(book: str, raw: dict[str, Any], aircraft_id: int | None) -> Row:
    fields = raw.get("fields") or {}
    flight = None
    if raw.get("status") == "recorded" and isinstance(raw.get("flight_id"), int):
        query = Flight.query.filter_by(id=raw["flight_id"])
        if book == "airframe":
            query = query.filter_by(aircraft_id=aircraft_id)
        flight = query.first()
    cells = []
    for column in COLUMNS[book]:
        got = fields.get(column.name) or {}
        cell = Cell(column, _shown(column, got.get("value")), got.get("source", ""))
        if flight is not None:
            cell.recorded = _shown(column, _recorded(flight, column))
            if column.kind == "registration":
                cell.kind = "recorded"  # the aircraft itself isn't changed
            elif cell.recorded is None:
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
    return Row(
        book=book,
        number=int(raw.get("row", 0)),
        snippet=raw.get("snippet"),
        columns=raw.get("columns") or {},
        cells=cells,
        flight=flight,
        starts={
            "flight": (fields.get("flight_start") or {}).get("value"),
            "engine": (fields.get("engine_start") or {}).get("value"),
        },
        spread=int(raw["spread"]) if raw.get("spread") else None,
    )


def build(result: Any, aircraft_id: int | None) -> dict[str, dict[str, list[Row]]]:
    """The reading's rows, per book, in their three groups; a pilot row
    linked to a new airframe row is attached to it (as its partner)."""
    result = normalise(result)
    groups: dict[str, dict[str, list[Row]]] = {}
    airframe: dict[int, Row] = {}
    for book in ("airframe", "pilot"):
        groups[book] = {"complete": [], "enriched": [], "new": []}
        for raw in result.get(book) or []:
            row = _row(book, raw, aircraft_id)
            if book == "airframe":
                airframe[row.number] = row
            linked = airframe.get(raw.get("airframe_row") or -1)
            if book == "pilot" and linked is not None and linked.flight is None:
                linked.partner = row
                continue
            if row.flight is None:
                groups[book]["new"].append(row)
            elif row.adds or row.conflicts:
                groups[book]["enriched"].append(row)
            else:
                groups[book]["complete"].append(row)
    return groups


class Invalid(ValueError):
    pass


def _parse(column: Column, text: str) -> Any:
    """A form value for a column (None when empty), or Invalid."""
    text = text.strip()
    if not text:
        return None
    if column.kind == "date":
        try:
            return date.fromisoformat(text)
        except ValueError:
            raise Invalid(_("Enter a date as YYYY-MM-DD.")) from None
    if column.kind == "time":
        m = _TIME.match(text)
        if not m:
            raise Invalid(_("Enter a time as HH:MM."))
        return time(int(m.group(1)), int(m.group(2)))
    if column.kind == "icao":
        code = text.upper()
        if not _ICAO.match(code):
            raise Invalid(_("Enter a four-letter ICAO code."))
        return code
    if column.kind == "count":
        if not text.isdigit() or int(text) > 99:
            raise Invalid(_("Enter a whole number."))
        return int(text)
    if column.kind == "counter":
        try:
            value = round(float(text.replace(",", ".")), 1)
        except ValueError:
            raise Invalid(_("Enter a counter value, like 1234.5.")) from None
        if not 0 <= value < 10_000_000:
            raise Invalid(_("Enter a counter value, like 1234.5."))
        return value
    if column.kind == "duration":
        try:
            hours = _hours(text.replace(",", "."))
        except (OverflowError, ValueError):
            raise Invalid(_("Enter a duration as H:MM.")) from None
        if not 0 <= hours < 100:
            raise Invalid(_("Enter a duration as H:MM."))
        return hours
    if column.kind == "registration":
        if not fits_column(Flight.__table__.c.other_aircraft_registration, text):
            raise Invalid(_("This registration is too long."))
        return text.upper()
    # name
    if not fits_column(Flight.__table__.c.pic_name, text):
        raise Invalid(_("This name is too long."))
    return text


@dataclass
class Outcome:
    created: list[Any] = field(default_factory=list)
    completed: int = 0
    errors: dict[str, str] = field(default_factory=dict)


def _values(
    row: Row, columns: tuple[Column, ...], form: Any, out: Outcome, checked: bool
) -> dict[str, Any]:
    """A row's form values (errors recorded only for a row being saved)."""
    values: dict[str, Any] = {}
    for column in columns:
        try:
            values[column.name] = _parse(
                column, form.get(f"{row.key}_{column.name}", "")
            )
        except Invalid as exc:
            values[column.name] = None
            if checked:
                out.errors[f"{row.key}_{column.name}"] = str(exc)
    return values


def _pilot_kwargs(values: dict[str, Any]) -> dict[str, Any]:
    """Flight values of a pilot-logbook row (block and function times)."""
    return {
        c.attr: values.get(c.name)
        for c in PILOT_EXTRA
        if values.get(c.name) is not None
    }


def _adds(row: Row, form: Any, out: Outcome) -> list[tuple[Any, str, Any]]:
    """The values a recorded flight lacks, ticked one by one (hard-to-read
    ones start unticked: a dash on paper is easily read as something)."""
    changes = []
    for cell in row.adds:
        if form.get(f"{row.key}_{cell.name}_add") != "1":
            continue
        try:
            value = _parse(cell.column, form.get(f"{row.key}_{cell.name}", ""))
        except Invalid as exc:
            out.errors[f"{row.key}_{cell.name}"] = str(exc)
            continue
        if value is not None:
            changes.append((row.flight, cell.column.attr, value))
    return changes


def _airframe_flight(
    row: Row,
    form: Any,
    out: Outcome,
    prev: dict[str, float | None],
    aircraft_id: int | None,
    user_id: int,
) -> tuple[Any, dict[str, float | None]]:
    """A new airframe row's flight (None when left out or invalid), and the
    counters the next row starts from."""
    included = form.get(f"{row.key}_include") == "1"
    values = _values(row, COLUMNS["airframe"], form, out, included)
    starts = {
        "flight": prev.get("flight", row.starts.get("flight")),
        "engine": prev.get("engine", row.starts.get("engine")),
    }
    after = {"flight": values["flight_end"], "engine": values["engine_end"]}
    if not included:
        return None, after
    if values["date"] is None:
        out.errors.setdefault(f"{row.key}_date", _("A flight needs a date."))
        return None, after
    for counter in ("flight", "engine"):
        end = values[f"{counter}_end"]
        if end is not None and starts[counter] is not None and end < starts[counter]:
            out.errors[f"{row.key}_{counter}_end"] = _(
                "Lower than where the previous row ended (%(start)s).",
                start=f"{starts[counter]:.1f}",
            )
    fields: dict[str, Any] = {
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
        start = fields[f"{counter}_counter_start"]
        end = fields[f"{counter}_counter_end"]
        if start is not None and end is not None and end >= start:
            fields[f"{counter}_time"] = round(end - start, 1)
    kwargs = _fields_to_flight_entry_kwargs(fields)
    if row.partner is not None:
        # The same flight in the pilot's logbook: their block and function
        # times, and the pilot themselves.
        kwargs.update(_pilot_kwargs(_values(row.partner, PILOT_EXTRA, form, out, True)))
        _assign_pilot_identity(kwargs, user_id)
    flight = Flight(
        aircraft_id=aircraft_id, source="import", pic_name=values["pilot"], **kwargs
    )
    return flight, after


def save(
    groups: dict[str, dict[str, list[Row]]],
    form: Any,
    aircraft_id: int | None,
    user_id: int,
) -> tuple[Outcome, list[tuple[Any, str, Any]]]:
    """Check the form; when it's all valid, the flights to add and the
    recorded flights' values to fill (not yet committed). Airframe rows are
    visited in page order so each new row's counters start where the
    previous row ended."""
    out = Outcome()
    changes: list[tuple[Any, str, Any]] = []
    airframe = groups.get("airframe") or {}
    prev: dict[str, float | None] = {}
    for row in sorted(
        [
            *airframe.get("complete", []),
            *airframe.get("enriched", []),
            *airframe.get("new", []),
        ],
        key=lambda r: r.number,
    ):
        if row.flight is not None:
            changes += _adds(row, form, out)
            prev = {
                "flight": _float(row.flight.flight_time_counter_end),
                "engine": _float(row.flight.engine_time_counter_end),
            }
            continue
        flight, prev = _airframe_flight(row, form, out, prev, aircraft_id, user_id)
        if flight is not None:
            out.created.append(flight)
    pilot = groups.get("pilot") or {}
    for row in [*pilot.get("complete", []), *pilot.get("enriched", [])]:
        changes += _adds(row, form, out)
    for row in pilot.get("new", []):
        included = form.get(f"{row.key}_include") == "1"
        values = _values(row, COLUMNS["pilot"], form, out, included)
        if not included:
            continue
        if values["date"] is None:
            out.errors.setdefault(f"{row.key}_date", _("A flight needs a date."))
            continue
        # As the pilot-logbook import: a standalone entry of the pilot's.
        kwargs = {
            "date": values["date"],
            "departure_icao": values["from"],
            "arrival_icao": values["to"],
            "other_aircraft_registration": values["registration"],
            "source": "import",
            **_pilot_kwargs(values),
        }
        _assign_pilot_identity(kwargs, user_id)
        out.created.append(Flight(**kwargs))
    out.completed = len({id(f) for f, _a, _v in changes})
    return out, changes


def _float(value: Any) -> float | None:
    return float(value) if value is not None else None


def apply(changes: list[tuple[Any, str, Any]], user_id: int) -> None:
    """Fill the recorded flights' empty values (never overwrite one; an
    unknown-airfield placeholder counts as empty). A flight completed from
    the pilot's logbook gets the pilot too, when it has no crew yet."""
    pilot_attrs = {c.attr for c in PILOT_EXTRA}
    for flight, attr, value in changes:
        if getattr(flight, attr) in (None, "ZZZZ"):
            setattr(flight, attr, value)
    for flight in {id(f): f for f, _a, _v in changes}.values():
        if (
            any(a in pilot_attrs for f, a, _v in changes if f is flight)
            and flight.pic_user_id is None
            and flight.second_crew_user_id is None
        ):
            identity: dict[str, Any] = {
                "function_pic": flight.function_pic,
                "function_dual": flight.function_dual,
                "function_copilot": flight.function_copilot,
            }
            _assign_pilot_identity(identity, user_id)
            for key in ("pic_user_id", "second_crew_user_id", "second_crew_role"):
                if key in identity:
                    setattr(flight, key, identity[key])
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
