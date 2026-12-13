"""Entering several flights at once in a spreadsheet-like grid (#885).

Each line of the grid is one flight, with the columns of the two paper
logbooks side by side. A line on an aircraft of the fleet becomes an
airframe flight (with its counters); a line on any other registration goes
only into the user's own pilot logbook. The page carries values down from
one line to the next (date, registration, pilot, the next departure, the
counters' start) and warns about missing values without blocking: only a
value that can't be understood stops the save, and then nothing is saved.
"""

import contextlib
import re
from dataclasses import dataclass, field
from datetime import date, time
from typing import Any

from flask_babel import gettext as _
from logbook_photos.review import (  # pyright: ignore[reportMissingImports]
    Column,
    Invalid,
    _parse,
)
from models import Aircraft, Flight  # pyright: ignore[reportMissingImports]
from services.logbook_duration import round_hours, round_seconds

MAX_LINES = 200
ROLES = ("pic", "dual", "none")
_FRACTION = re.compile(r"^(\d{1,2})\s*/\s*(\d{1,2})$")
_COUNTERS = ("flight", "engine")


@dataclass(frozen=True)
class GridColumn:
    name: str
    kind: str  # how it is parsed (logbook_photos.review's kinds, role, fuel)
    carried: bool  # filled in from the line above; doesn't make a line used


# The columns, in their order on the page: the airframe logbook's, then the
# pilot logbook's.
COLUMNS: tuple[GridColumn, ...] = (
    GridColumn("date", "date", True),
    GridColumn("registration", "registration", True),
    GridColumn("pilot", "name", True),
    GridColumn("role", "role", True),
    GridColumn("from", "icao", True),
    GridColumn("to", "icao", False),
    GridColumn("off", "time", False),
    GridColumn("takeoff", "time", False),
    GridColumn("landing", "time", False),
    GridColumn("on", "time", False),
    GridColumn("flight_start", "counter", True),
    GridColumn("flight_end", "counter", False),
    GridColumn("flight_time", "duration", False),
    GridColumn("engine_start", "counter", True),
    GridColumn("engine_end", "counter", False),
    GridColumn("engine_time", "duration", False),
    GridColumn("landings", "count", False),
    GridColumn("night_landings", "count", False),
    GridColumn("night", "duration", False),
    GridColumn("pax", "count", False),
    GridColumn("fuel", "fuel", False),
    GridColumn("notes", "notes", False),
)
NOTES_MAX = 1000
_BY_NAME = {c.name: c for c in COLUMNS}


def labels() -> dict[str, str]:
    return {
        "date": _("Date"),
        "registration": _("Registration"),
        "pilot": _("Pilot"),
        "role": _("My role"),
        "from": _("From"),
        "to": _("To"),
        "off": _("Block off"),
        "takeoff": _("Takeoff time"),
        "landing": _("Landing time"),
        "on": _("Block on"),
        "flight_start": _("Flight counter start"),
        "flight_end": _("Flight counter end"),
        "flight_time": _("Flight time"),
        "engine_start": _("Engine counter start"),
        "engine_end": _("Engine counter end"),
        "engine_time": _("Engine time"),
        "landings": _("Landings"),
        "night_landings": _("Night landings"),
        "night": _("Night"),
        "pax": _("Passengers"),
        "fuel": _("Fuel left"),
        "notes": _("Notes"),
    }


def short_labels() -> dict[str, str]:
    """The column headers: short, under their group (the full names are
    the inputs' labels)."""
    return {
        "date": _("Date"),
        "registration": _("Reg."),
        "pilot": _("Pilot"),
        "role": _("Me"),
        "from": _("From"),
        "to": _("To"),
        "off": _("Off"),
        "takeoff": _("T/O"),
        "landing": _("Ldg"),
        "on": _("On"),
        "flight_start": _("Start"),
        "flight_end": _("End"),
        "flight_time": _("Time"),
        "engine_start": _("Start"),
        "engine_end": _("End"),
        "engine_time": _("Time"),
        "landings": _("All"),
        "night_landings": _("Night"),
        "night": _("Night (h)"),
        "pax": _("Pax"),
        "fuel": _("Fuel"),
        "notes": _("Notes"),
    }


# Header groups over the short labels: (label, number of columns).
def groups() -> list[tuple[str, int]]:
    return [
        ("", 6),
        (_("Clock"), 4),
        (_("Flight counter"), 3),
        (_("Engine counter"), 3),
        (_("Landings"), 2),
        ("", 4),
    ]


def separators() -> set[str]:
    """The columns that start a header group: a line before them, down the
    whole grid."""
    starts, index = set(), 0
    for _label, span in groups():
        starts.add(COLUMNS[index].name)
        index += span
    return starts - {COLUMNS[0].name}


_DAY_FIRST = re.compile(r"^(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2}|\d{4}))?$")


def parse_date(text: str) -> date | None:
    """A date typed as YYYY-MM-DD, DD/MM/YYYY, DD.MM.YY or DD/MM (this
    year)."""
    text = text.strip()
    if not text:
        return None
    with contextlib.suppress(ValueError):  # not ISO: tried day first below
        return date.fromisoformat(text)
    m = _DAY_FIRST.match(text)
    if m:
        year = int(m.group(3)) if m.group(3) else date.today().year
        if year < 100:
            year += 2000
        with contextlib.suppress(ValueError):  # no such day: refused below
            return date(year, int(m.group(2)), int(m.group(1)))
    raise Invalid(_("Enter a date as DD/MM/YYYY."))


def registration_key(text: str) -> str:
    """A registration as compared: no case, spaces or dashes."""
    return re.sub(r"[\s-]", "", text).upper()


def fuel_capacity(aircraft: Aircraft) -> float | None:
    """The aircraft's total tank capacity in litres (None without tanks)."""
    total = sum(float(t.capacity_liters) for t in list(aircraft.fuel_tanks))
    return total or None


def parse_fuel(text: str, capacity: float | None) -> float | None:
    """Fuel left in litres, from litres or a fraction of the tanks (rounded
    to the nearest 5 L, like the flight form's fraction buttons)."""
    text = text.strip()
    if not text:
        return None
    m = _FRACTION.match(text)
    if m:
        numerator, denominator = int(m.group(1)), int(m.group(2))
        if denominator == 0 or numerator > denominator:
            raise Invalid(_("Enter a fraction like 3/8."))
        if capacity is None:
            raise Invalid(
                _("This aircraft has no fuel tank defined: enter the litres.")
            )
        return float(round(capacity * numerator / denominator / 5) * 5)
    try:
        litres = float(text.replace(",", "."))
    except ValueError:
        raise Invalid(_("Enter litres, or a fraction like 3/8.")) from None
    if not 0 <= litres < 100_000:
        raise Invalid(_("Enter litres, or a fraction like 3/8."))
    return round(litres, 1)


def lines_from(form: Any) -> list[dict[str, str]]:
    """The grid's lines as typed (text, stripped)."""
    try:
        count = min(max(int(form.get("rows", "0")), 0), MAX_LINES)
    except ValueError:
        count = 0
    return [
        {c.name: (form.get(f"r{i}_{c.name}") or "").strip() for c in COLUMNS}
        for i in range(count)
    ]


def used(line: dict[str, str]) -> bool:
    """Whether a line holds a flight: something typed beyond the values
    carried down from the line above."""
    return any(line.get(c.name) for c in COLUMNS if not c.carried)


def _clock_hours(start: time | None, end: time | None) -> float | None:
    """Hours between two clock times (past midnight when end < start)."""
    if start is None or end is None:
        return None
    minutes = (end.hour * 60 + end.minute - start.hour * 60 - start.minute) % 1440
    return round_seconds(minutes * 60)


@dataclass
class Outcome:
    created: list[tuple[Any, Aircraft | None, str]] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)


@dataclass
class _Line:
    index: int
    text: dict[str, str]
    out: Outcome
    values: dict[str, Any] = field(default_factory=dict)

    def error(self, name: str, message: str) -> None:
        self.out.errors.setdefault(f"r{self.index}_{name}", message)

    def parse(self) -> None:
        for column in COLUMNS:
            if column.kind in ("role", "fuel", "notes"):
                continue
            try:
                if column.kind == "date":
                    self.values[column.name] = parse_date(
                        self.text.get(column.name, "")
                    )
                    continue
                self.values[column.name] = _parse(
                    Column(column.name, "", "", column.kind),
                    self.text.get(column.name, ""),
                )
            except Invalid as exc:
                self.values[column.name] = None
                self.error(column.name, str(exc))


def _counters(
    line: _Line,
    aircraft: Aircraft,
    ends: dict[int, dict[str, float | None]],
    hint: Any,
) -> dict[str, Any]:
    """The line's counters and the times they give, and where the next line
    on this aircraft starts."""
    v = line.values
    known = ends.get(aircraft.id) or hint(aircraft.id)
    fields: dict[str, Any] = {}
    after: dict[str, float | None] = {}
    clocks = {
        "flight": _clock_hours(v["takeoff"], v["landing"]),
        "engine": _clock_hours(v["off"], v["on"]),
    }
    for counter in _COUNTERS:
        start = v[f"{counter}_start"]
        if start is None:
            start = known.get(counter)
        end = v[f"{counter}_end"]
        if start is not None and end is not None and end < start:
            line.error(
                f"{counter}_end",
                _("Lower than the counter's start (%(start)s).", start=f"{start:.1f}"),
            )
        length = v[f"{counter}_time"]
        if length is None and start is not None and end is not None and end >= start:
            length = round_hours(end - start)
        if length is None:
            length = clocks[counter]
        fields[f"{counter}_time_counter_start"] = start if end is not None else None
        fields[f"{counter}_time_counter_end"] = end
        fields[f"{counter}_time"] = length
        after[counter] = end if end is not None else known.get(counter)
    ends[aircraft.id] = after
    return fields


def _flight(
    line: _Line,
    fleet: dict[str, Aircraft],
    ends: dict[int, dict[str, float | None]],
    hint: Any,
) -> tuple[Any, Aircraft | None, str] | None:
    """The line's flight, its aircraft (None: another aircraft) and the
    user's role on it; None when the line has an error."""
    line.parse()
    v = line.values
    role = line.text.get("role") or "pic"
    if role not in ROLES:
        line.error("role", _("Choose PIC, dual or not in my logbook."))
        role = "none"
    registration = v["registration"]
    aircraft = fleet.get(registration_key(registration)) if registration else None
    if not registration:
        line.error("registration", _("Enter the registration."))
    if v["date"] is None:
        line.error("date", _("A flight needs a date."))
    elif v["date"] > date.today():
        line.error("date", _("This date is in the future."))
    notes = line.text.get("notes", "") or None
    if notes is not None and len(notes) > NOTES_MAX:
        line.error("notes", _("This note is too long."))
    try:
        fuel = parse_fuel(
            line.text.get("fuel", ""),
            fuel_capacity(aircraft) if aircraft is not None else None,
        )
    except Invalid as exc:
        line.error("fuel", str(exc))
        fuel = None
    kwargs: dict[str, Any] = {
        "date": v["date"],
        "pic_name": v["pilot"],
        "departure_icao": v["from"] or "ZZZZ",
        "arrival_icao": v["to"] or "ZZZZ",
        "departure_time": v["off"],
        "takeoff_time": v["takeoff"],
        "landing_time": v["landing"],
        "arrival_time": v["on"],
        "passenger_count": v["pax"],
        "landing_count": v["landings"],
        "landings_night": v["night_landings"],
        "night_time": v["night"],
        "notes": notes,
    }
    if v["landings"] is not None:
        if v["night_landings"] is not None and v["night_landings"] > v["landings"]:
            line.error("night_landings", _("More night landings than landings in all."))
        else:
            kwargs["landings_day"] = v["landings"] - (v["night_landings"] or 0)
    if aircraft is not None:
        kwargs["aircraft_id"] = aircraft.id
        kwargs["fuel_remaining_qty"] = fuel
        kwargs.update(_counters(line, aircraft, ends, hint))
    else:
        if role == "none":
            line.error(
                "role",
                _(
                    "This aircraft is not in the fleet: the flight can only "
                    "go in your own logbook (PIC or dual)."
                ),
            )
        for name in ("flight_start", "flight_end", "engine_start", "engine_end"):
            if v[name] is not None:
                line.error(name, _("Counters are only kept for fleet aircraft."))
        if fuel is not None:
            line.error("fuel", _("Fuel is only kept for fleet aircraft."))
        kwargs["other_aircraft_registration"] = registration
        kwargs["flight_time"] = v["flight_time"] or _clock_hours(
            v["takeoff"], v["landing"]
        )
        kwargs["engine_time"] = v["engine_time"] or _clock_hours(v["off"], v["on"])
    if any(k.startswith(f"r{line.index}_") for k in line.out.errors):
        return None
    return Flight(**kwargs), aircraft, role


def save(
    form: Any,
    fleet: dict[str, Aircraft],
    hint: Any,
    skip: set[int] | frozenset[int] = frozenset(),
    out: Outcome | None = None,
) -> tuple[Outcome, list[dict[str, str]]]:
    """Check the grid; when every used line is valid, the flights to add
    (not yet committed) with their aircraft and the user's role. *fleet*
    maps registration keys to the aircraft the user can log flights on;
    *hint* gives an aircraft's latest saved counters. Lines in *skip* are
    handled by the caller (recorded flights of a logbook-photo grid), which
    may pass its *out* to collect their errors too."""
    out = out if out is not None else Outcome()
    lines = lines_from(form)
    ends: dict[int, dict[str, float | None]] = {}
    for index, text in enumerate(lines):
        if index in skip or not used(text):
            continue
        made = _flight(_Line(index, text, out), fleet, ends, hint)
        if made is not None:
            out.created.append(made)
    if out.errors:
        out.created = []
    return out, lines
