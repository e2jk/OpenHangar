"""Bulk import of a historical airframe logbook (CSV/Excel) for one aircraft.

Reuses the Phase 28 pilot-logbook machinery wholesale — file parsing, header
auto-detection, subtotal-row skipping, value parsers — mapped onto
Flight fields.  Counter continuity is validated with per-row warnings
(historical paper logs often carry small corrections), free-text pilot names
are written to Flight.pic_name (pic_user_id left NULL), and an optional "opening
counters" baseline supports importing from a cutover date forward.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from flask_babel import gettext as _  # pyright: ignore[reportMissingImports]
from pilots.logbook_import import (  # pyright: ignore[reportMissingImports]
    DedupIndex,
    ParsedFile,
    _details_compatible,
    parse_date_value,
    parse_duration_value,
    parse_int_value,
    parse_time_value,
)
from pilots.logbook_import import (  # pyright: ignore[reportMissingImports]
    is_blank_cell as _is_blank_cell,  # "[empty]" marker — see its definition
)
from services.logbook_duration import round_hours

AIRFRAME_TARGET_FIELDS: list[str] = [
    "date",
    "crew_name",
    "departure_icao",
    "arrival_icao",
    "takeoff_time",
    "landing_time",
    "flight_time",
    "flight_counter_start",
    "flight_counter_end",
    "engine_counter_start",
    "engine_counter_end",
    "landing_count",
    "passenger_count",
    "nature_of_flight",
    "notes",
    "fuel_added",
    "fuel_timing",
    "fuel_remaining_fraction",
    "fuel_remaining_by_tank",
]

# Normalised source column name → airframe target field.
_AIRFRAME_ALIASES: dict[str, str] = {
    "date": "date",
    "date dd/mm/yy": "date",
    "pilot": "crew_name",
    "pilot in command": "crew_name",
    "pic": "crew_name",
    "crew": "crew_name",
    "name": "crew_name",
    "from": "departure_icao",
    "departure": "departure_icao",
    "dep": "departure_icao",
    "to": "arrival_icao",
    "arrival": "arrival_icao",
    "arr": "arrival_icao",
    # Airframe-log block/flight times feed takeoff_time/landing_time
    # (flight_time_counter_*/flight_time — airframe-log-facing), never
    # departure_time/arrival_time (engine_time_counter_*/engine_time —
    # pilot-log-facing; see models.py's Flight docstring). The two pairs
    # are never defaulted from each other.
    "time": "takeoff_time",  # first TIME → takeoff
    "time_2": "landing_time",  # second TIME → landing
    "departure time": "takeoff_time",
    "off block": "takeoff_time",
    "off-block": "takeoff_time",
    "arrival time": "landing_time",
    "on block": "landing_time",
    "on-block": "landing_time",
    "flight time": "flight_time",
    "block time": "flight_time",
    "duration": "flight_time",
    "total time": "flight_time",
    "landings": "landing_count",
    "ldg": "landing_count",
    "ldgs": "landing_count",
    "landing count": "landing_count",
    "pax": "passenger_count",
    "passengers": "passenger_count",
    "nature": "nature_of_flight",
    "nature of flight": "nature_of_flight",
    "remarks": "notes",
    "remarks and endorsements": "notes",
    "notes": "notes",
    "observations": "notes",
    "incidents": "notes",
    "incidents/obs": "notes",
    "incidents / observations": "notes",
    "incidents/observations": "notes",
    "hobbs start": "engine_counter_start",
    "hobbs end": "engine_counter_end",
    "hobbs": "engine_counter_end",
    "engine start": "engine_counter_start",
    "engine end": "engine_counter_end",
    "engine counter start": "engine_counter_start",
    "engine counter end": "engine_counter_end",
    "tach start": "engine_counter_start",
    "tach end": "engine_counter_end",
    "flight counter start": "flight_counter_start",
    "flight counter end": "flight_counter_end",
    "flight start": "flight_counter_start",
    "flight end": "flight_counter_end",
    "counter start": "flight_counter_start",
    "counter end": "flight_counter_end",
    "fuel": "fuel_added",
    "fuel (l)": "fuel_added",
    "fuel (gal)": "fuel_added",
    "fuel added": "fuel_added",
    "fuel added (l)": "fuel_added",
    "fuel uplift": "fuel_added",
    "uplift": "fuel_added",
    "refuel": "fuel_timing",
    "refuel timing": "fuel_timing",
    "fuel left": "fuel_remaining_fraction",
    "fuel left (8ths)": "fuel_remaining_fraction",
    "fuel remaining": "fuel_remaining_fraction",
    "fuel left per tank": "fuel_remaining_by_tank",
    "fuel left (l per tank)": "fuel_remaining_by_tank",
    "fuel remaining per tank": "fuel_remaining_by_tank",
}

# Target field → parser (None = keep trimmed string)
_AIRFRAME_PARSERS: dict[str, Any] = {
    "takeoff_time": parse_time_value,
    "landing_time": parse_time_value,
    "flight_time": parse_duration_value,
    "flight_counter_start": parse_duration_value,
    "flight_counter_end": parse_duration_value,
    "engine_counter_start": parse_duration_value,
    "engine_counter_end": parse_duration_value,
    "landing_count": parse_int_value,
    "passenger_count": parse_int_value,
    # The fuel parsers are registered below, after their definitions.
}


# ── Fuel columns ──────────────────────────────────────────────────────────────
# fuel_added: litres (or gallons, when the column header says so) added on
# that line of the log. fuel_timing: the log's note of whether that was
# before or after the flight (e.g. "FFBF" = full fuel before flight, "FFAF"
# = after) — when it doesn't say (or says both, with only the total known),
# it's recorded at the aircraft's usual refuel timing (Aircraft.refuel_timing,
# "after" unless set otherwise: the most common practice).
# fuel_remaining_fraction: fuel left at the end of the flight as a fraction
# of the tanks (0.25, "2/8", or a count of eighths), turned into litres with
# the aircraft's configured tank capacity.

_FUEL_QTY_RE = re.compile(
    r"^\s*(\d+(?:[.,]\d+)?)\s*(l|ltr|litres?|liters?|gal)?\s*$", re.IGNORECASE
)


def _parse_fuel_quantity(raw: Any) -> float | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int | float):
        value = float(raw)
    else:
        match = _FUEL_QTY_RE.match(str(raw)) if raw is not None else None
        if match is None:
            return None
        value = float(match.group(1).replace(",", "."))
    return value if value > 0 else None


_FRACTION_RE = re.compile(r"^\s*(\d+)\s*/\s*(\d+)\s*$")


def _parse_tank_fraction(raw: Any) -> float | None:
    """A tank level as a fraction 0–1: "3/8", 0.375, or 3 (eighths)."""
    if raw is None or isinstance(raw, bool):
        return None
    match = _FRACTION_RE.match(str(raw))
    if match is not None:
        num, den = int(match.group(1)), int(match.group(2))
        value = num / den if den else -1.0
    else:
        try:
            value = float(str(raw).replace(",", "."))
        except ValueError:
            return None
        if 1 < value <= 8:
            value /= 8  # a count of eighths
    return value if 0 <= value <= 1 else None


# fuel_remaining_by_tank: litres left in each tank, in the aircraft's tank
# order, e.g. "9/13" = 9 L left tank, 13 L right tank ("9;13" or "9 | 13"
# too). A single number is a single-tank aircraft's litres.
_TANK_SPLIT_RE = re.compile(r"\s*[/;|]\s*")


def _parse_litres_per_tank(raw: Any) -> list[float] | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int | float):
        values = [float(raw)]
    else:
        try:
            values = [
                float(part.replace(",", "."))
                for part in _TANK_SPLIT_RE.split(str(raw).strip())
            ]
        except ValueError:
            return None
    if all(math.isfinite(v) and v >= 0 for v in values):
        return values
    return None


_AIRFRAME_PARSERS.update(
    {
        "fuel_added": _parse_fuel_quantity,
        "fuel_remaining_fraction": _parse_tank_fraction,
        "fuel_remaining_by_tank": _parse_litres_per_tank,
    }
)


# Two-letter markers count at the end of a word ("FFBF", "6/8 AF"), never
# inside an unrelated word; the spelled-out ones anywhere.
_BEFORE_RE = re.compile(r"BF(?![A-Z])|BEFORE|AVANT|VOOR")
_AFTER_RE = re.compile(r"AF(?![A-Z])|AFTER|APR[EÈ]S|NA(?:DIEN|[ ]?DE VLUCHT)")


def _fuel_added_before_flight(timing: Any, usually_before: bool = False) -> bool:
    """Whether the fuel was added before the flight: as the timing note says
    when it names one side only ("FFBF", "6/8 AF"), else — no note, or both
    sides — as the aircraft is usually refuelled (*usually_before*)."""
    text = str(timing or "").upper()
    before = bool(_BEFORE_RE.search(text))
    after = bool(_AFTER_RE.search(text))
    if before != after:
        return before
    return usually_before


# How far apart a row's start counter may be from the previous row's end
# counter before a continuity warning is raised.
_COUNTER_TOLERANCE = 0.05


@dataclass
class AirframeImportResult:
    imported: int = 0
    subtotals: int = 0
    skipped: list[tuple[int, str]] = field(default_factory=list)
    # (row_num, reason) — rows that matched a flight already in this aircraft's log
    duplicates: list[tuple[int, str]] = field(default_factory=list)
    parse_warnings: list[tuple[int, str, str, str]] = field(default_factory=list)
    # (row_num, counter_label, previous_end, this_start)
    continuity_warnings: list[tuple[int, str, float, float]] = field(
        default_factory=list
    )
    has_opening_counters: bool = False
    # Duplicate rows whose fuel figures were filled in on the existing flight.
    fuel_filled: int = 0


def _num(v: Any) -> float | None:
    # Numeric columns come back as decimal.Decimal; freshly parsed values are
    # plain float — normalise both sides before building/comparing keys (see
    # the matching note in pilots/logbook_import.py for why this matters).
    return None if v is None else float(v)


def _dup_key(fields: dict[str, Any]) -> tuple[Any, ...]:
    """Coarse exact-duplicate key: date + route + duration + landings.
    Re-importing the same airframe logbook file (by mistake, or deliberately
    after appending new rows) must only add genuinely new flights, not
    double up everything already imported. Necessary but not sufficient —
    see _dup_detail and DedupIndex."""
    return (
        fields["date"],
        fields.get("departure_icao") or "ZZZZ",
        fields.get("arrival_icao") or "ZZZZ",
        _num(fields.get("flight_time")),
        fields.get("landing_count"),
    )


def _dup_detail(
    takeoff: Any, landing: Any, flight_end: Any, engine_end: Any
) -> tuple[Any, ...]:
    """What tells apart two flights sharing a _dup_key — e.g. a day of
    identical 0.5 h training circuits: their times and counter readings.
    Only compared where both sides record them."""
    return (takeoff, landing, _num(flight_end), _num(engine_end))


def _fields_dup_detail(fields: dict[str, Any]) -> tuple[Any, ...]:
    return _dup_detail(
        fields.get("takeoff_time"),
        fields.get("landing_time"),
        fields.get("flight_counter_end"),
        fields.get("engine_counter_end"),
    )


def _fetch_existing_dedup_index(aircraft_id: int) -> DedupIndex:
    from models import Flight, db  # pyright: ignore[reportMissingImports]

    index = DedupIndex()
    for row in db.session.query(
        Flight.date,
        Flight.departure_icao,
        Flight.arrival_icao,
        Flight.flight_time,
        Flight.landing_count,
        Flight.takeoff_time,
        Flight.landing_time,
        Flight.flight_time_counter_end,
        Flight.engine_time_counter_end,
    ).filter_by(aircraft_id=aircraft_id):
        index.add(
            (row[0], row[1], row[2], _num(row[3]), row[4]),
            _dup_detail(row[5], row[6], row[7], row[8]),
        )
    return index


def propose_airframe_mapping(
    parsed: ParsedFile, saved: list[Any]
) -> tuple[dict[str, str], str]:
    """Return (mapping, match_type) — exact fingerprint reuse, else aliases."""
    for m in saved:
        if m.source_fingerprint == parsed.fingerprint:
            stored = json.loads(m.column_mapping)
            mapping = {
                col: stored.get(col, "ignore")
                if stored.get(col) in AIRFRAME_TARGET_FIELDS
                else "ignore"
                for col in parsed.norm_cols
            }
            return mapping, "exact"
    mapping = {}
    taken: set[str] = set()
    for idx, col in enumerate(parsed.norm_cols):
        target = _AIRFRAME_ALIASES.get(col, "ignore")
        if target in _PLACE_TO_TIME and _column_holds_times(parsed, idx):
            # "Dep"/"Arr" are as often the departure/arrival *times* as the
            # places — let the data decide.
            target = _PLACE_TO_TIME[target]
        if target in taken:
            # Never propose two columns for one field: the second would
            # silently overwrite the first on every row.
            target = "ignore"
        if target != "ignore":
            taken.add(target)
        mapping[col] = target
    return mapping, "alias"


_PLACE_TO_TIME = {"departure_icao": "takeoff_time", "arrival_icao": "landing_time"}


def _column_holds_times(parsed: ParsedFile, idx: int) -> bool:
    """True when most sampled non-blank cells of column *idx* parse as a
    time of day (an airfield code never does)."""
    sample = [
        row[idx]
        for row in parsed.data_rows[:_HINT_SAMPLE_ROWS]
        if idx < len(row) and not _is_blank_cell(row[idx])
    ]
    times = sum(1 for v in sample if parse_time_value(v) is not None)
    return bool(sample) and times * 2 > len(sample)


_HINT_SAMPLE_ROWS = 25

_TYPE_NAMES: dict[str, str] = {
    "takeoff_time": "time",
    "landing_time": "time",
    "flight_time": "duration",
    "flight_counter_start": "counter value",
    "flight_counter_end": "counter value",
    "engine_counter_start": "counter value",
    "engine_counter_end": "counter value",
    "landing_count": "whole number",
    "passenger_count": "whole number",
    "fuel_added": "fuel quantity",
    "fuel_remaining_fraction": "tank fraction",
    "fuel_remaining_by_tank": "litres per tank",
}


def airframe_type_hints(parsed: ParsedFile, mapping: dict[str, str]) -> dict[str, str]:
    """{col: hint} where sample data fails to parse as the proposed type."""
    col_index = {col: i for i, col in enumerate(parsed.norm_cols)}
    hints: dict[str, str] = {}
    for col, target in mapping.items():
        parser = _AIRFRAME_PARSERS.get(target)
        idx = col_index.get(col)
        if parser is None or idx is None:
            continue
        sample = [
            row[idx]
            for row in parsed.data_rows[:_HINT_SAMPLE_ROWS]
            if idx < len(row) and not _is_blank_cell(row[idx])
        ]
        if not sample:
            continue
        failed = [v for v in sample if parser(v) is None]
        if failed:
            example = str(failed[0])[:30]
            hints[col] = (
                f"Sample data doesn't look like a {_TYPE_NAMES[target]} "
                f"(e.g. {example!r})"
            )
    return hints


def _clean_icao(raw: Any) -> str:
    """Normalise a place cell to the 4-char ICAO field; ZZZZ when unusable."""
    val = str(raw).strip().upper() if raw is not None else ""
    if not val:
        return "ZZZZ"
    return val[:4]


def _is_subtotal(row: list[Any], date_idx: int | None) -> bool:
    from pilots.logbook_import import (
        _is_subtotal_row,  # pyright: ignore[reportMissingImports]
    )

    return _is_subtotal_row(row, date_idx)


def _row_get(row: list[Any], col_index: dict[str, int], col: str) -> Any:
    i = col_index.get(col)
    val = row[i] if i is not None and i < len(row) else None
    return None if _is_blank_cell(val) else val


def _parse_row_date(
    row: list[Any], mapping: dict[str, str], col_index: dict[str, int]
) -> date | None:
    for col, target in mapping.items():
        if target == "date":
            return parse_date_value(_row_get(row, col_index, col))
    return None


def _build_airframe_fields(
    row: list[Any],
    mapping: dict[str, str],
    col_index: dict[str, int],
    date_val: date,
    tanks: list[tuple[str, float]] | None = None,
    usually_before: bool = False,
) -> tuple[dict[str, Any], str | None, list[tuple[str, str, str]]]:
    """Build Flight field values (+ crew name) for one data row.

    Returns (fields, crew_name, parse_warnings), where parse_warnings is a
    list of (col, target, raw_repr) for non-empty cells that couldn't be
    parsed as their target field's type. Shared by the normal import pass
    and the near-match conflict finder below, so the two can never compute a
    row's fields differently.
    """
    fields: dict[str, Any] = {"date": date_val}
    crew_name: str | None = None
    parse_warnings: list[tuple[str, str, str]] = []
    for col, target in mapping.items():
        if target in ("ignore", "date"):
            continue
        raw = _row_get(row, col_index, col)
        if target == "crew_name":
            crew_name = str(raw).strip() if raw is not None else None
            crew_name = crew_name or None
            continue
        if target in ("departure_icao", "arrival_icao"):
            fields[target] = _clean_icao(raw)
            continue
        parser = _AIRFRAME_PARSERS.get(target)
        if parser is not None:
            parsed_val = parser(raw)
            if parsed_val is None and raw is not None and str(raw).strip():
                parse_warnings.append((col, target, repr(str(raw)[:40])))
            fields[target] = parsed_val
        else:  # nature_of_flight, notes — free text
            val = str(raw).strip() if raw is not None else None
            fields[target] = val or None
    # The flight counters are the authoritative airborne figure, as on the
    # flight form (flights/form_parsing.py): a logged duration is often the
    # block time (departure to arrival) instead — on paper logs typically
    # by exactly the aircraft's block-to-airborne offset.
    ctr_start = fields.get("flight_counter_start")
    ctr_end = fields.get("flight_counter_end")
    if ctr_start is not None and ctr_end is not None and ctr_end >= ctr_start:
        fields["flight_time"] = round_hours(ctr_end - ctr_start)
    # Likewise the engine counters give the engine time — the log has no
    # engine start/stop times to take it from.
    eng_start = fields.get("engine_counter_start")
    eng_end = fields.get("engine_counter_end")
    if eng_start is not None and eng_end is not None and eng_end >= eng_start:
        fields["engine_time"] = round_hours(eng_end - eng_start)
    unmatched = _apply_fuel_fields(fields, mapping, tanks, usually_before)
    if unmatched is not None:
        col = next(c for c, t in mapping.items() if t == "fuel_remaining_by_tank")
        parse_warnings.append(
            (
                col,
                "fuel_remaining_by_tank",
                repr(str(_row_get(row, col_index, col))[:40]),
            )
        )
    return fields, crew_name, parse_warnings


def _apply_fuel_fields(
    fields: dict[str, Any],
    mapping: dict[str, str],
    tanks: list[tuple[str, float]] | None,
    usually_before: bool = False,
) -> list[float] | None:
    """Turn the fuel mapping targets into Flight fuel fields (see the "Fuel
    columns" note above): the quantity goes to fuel added before or after
    the flight; the tank fraction, or the litres per tank, to the fuel
    remaining at the end of it — only with the aircraft's tanks known,
    never guessed. *tanks* is the aircraft's (name, capacity) list in tank
    order. Returns the per-tank litres when they couldn't be matched to the
    tanks (a different number of values than tanks), else None."""
    qty = fields.pop("fuel_added", None)
    timing = fields.pop("fuel_timing", None)
    if qty is not None:
        qty_col = next((c for c, t in mapping.items() if t == "fuel_added"), "")
        unit = "gal" if "gal" in qty_col else "L"
        side = (
            "before" if _fuel_added_before_flight(timing, usually_before) else "after"
        )
        fields[f"fuel_added_{side}_qty"] = qty
        fields[f"fuel_added_{side}_unit"] = unit
    fraction = fields.pop("fuel_remaining_fraction", None)
    capacity = sum(cap for _name, cap in tanks or [])
    if fraction is not None and capacity:
        fields["fuel_remaining_qty"] = round(fraction * capacity, 1)
    per_tank: list[float] | None = fields.pop("fuel_remaining_by_tank", None)
    if per_tank is None or not tanks:
        return None
    if len(per_tank) != len(tanks):
        return per_tank
    fields["fuel_remaining_by_tank"] = [
        {"tank": name, "liters": liters}
        for (name, _cap), liters in zip(tanks, per_tank, strict=True)
    ]
    fields["fuel_remaining_qty"] = round(sum(per_tank), 2)
    return None


def aircraft_tanks(aircraft: Any) -> list[tuple[str, float]]:
    """The aircraft's fuel tanks as (name, capacity in litres), in order."""
    return [(t.name, float(t.capacity_liters or 0)) for t in aircraft.fuel_tanks]


def aircraft_tank_capacity_l(aircraft: Any) -> float | None:
    """Total configured fuel tank capacity in litres, or None if unknown."""
    total = sum(float(t.capacity_liters or 0) for t in aircraft.fuel_tanks)
    return total or None


def _fields_to_flight_entry_kwargs(fields: dict[str, Any]) -> dict[str, Any]:
    """Map parsed row *fields* (mapping-target-field keys) to Flight
    constructor kwargs (model-column keys) — the two differ for the counter
    fields (flight_counter_end → flight_time_counter_end etc). Shared by the
    normal insert path and the review step's overwrite/new-entry handling.

    Only ever touches the airframe-facing takeoff_time/landing_time pair —
    never departure_time/arrival_time, which is pilot-log-facing (fed by
    pilots/logbook_import.py instead) and must not be clobbered when this
    row is merged onto an existing placeholder created from that side."""
    return {
        "date": fields["date"],
        "departure_icao": fields.get("departure_icao") or "ZZZZ",
        "arrival_icao": fields.get("arrival_icao") or "ZZZZ",
        "takeoff_time": fields.get("takeoff_time"),
        "landing_time": fields.get("landing_time"),
        "flight_time": fields.get("flight_time"),
        "flight_time_counter_start": fields.get("flight_counter_start"),
        "flight_time_counter_end": fields.get("flight_counter_end"),
        "engine_time_counter_start": fields.get("engine_counter_start"),
        "engine_time_counter_end": fields.get("engine_counter_end"),
        "engine_time": fields.get("engine_time"),
        "landing_count": fields.get("landing_count"),
        "passenger_count": fields.get("passenger_count"),
        "nature_of_flight": fields.get("nature_of_flight"),
        "notes": fields.get("notes"),
        "fuel_added_before_qty": fields.get("fuel_added_before_qty"),
        "fuel_added_before_unit": fields.get("fuel_added_before_unit"),
        "fuel_added_after_qty": fields.get("fuel_added_after_qty"),
        "fuel_added_after_unit": fields.get("fuel_added_after_unit"),
        "fuel_remaining_qty": fields.get("fuel_remaining_qty"),
        "fuel_remaining_by_tank": fields.get("fuel_remaining_by_tank"),
    }


_FUEL_ADDED_FIELDS = (
    "fuel_added_before_qty",
    "fuel_added_before_unit",
    "fuel_added_after_qty",
    "fuel_added_after_unit",
)
_FUEL_FIELDS = (*_FUEL_ADDED_FIELDS, "fuel_remaining_qty")


def _fill_fuel_on_duplicate(aircraft_id: int, fields: dict[str, Any]) -> bool:
    """A row already in the log (an exact duplicate) still brings its fuel
    figures to that flight where they're missing — e.g. flights imported
    before the fuel columns were mapped, or first logged from the pilot
    side. Fill-only, and nothing else on the flight changes. The fuel added
    is only filled when the flight has none recorded at all (before or
    after), so a figure already entered by hand can never be counted twice;
    the fuel remaining is filled whenever it's still empty. Returns True if
    anything was filled in."""
    from models import Flight  # pyright: ignore[reportMissingImports]

    new_fuel = {k: fields[k] for k in _FUEL_FIELDS if fields.get(k) is not None}
    if not new_fuel:
        return False
    key = _dup_key(fields)
    detail = _fields_dup_detail(fields)
    for flight in Flight.query.filter_by(aircraft_id=aircraft_id, date=fields["date"]):
        flight_key = (
            flight.date,
            flight.departure_icao,
            flight.arrival_icao,
            _num(flight.flight_time),
            flight.landing_count,
        )
        flight_detail = _dup_detail(
            flight.takeoff_time,
            flight.landing_time,
            flight.flight_time_counter_end,
            flight.engine_time_counter_end,
        )
        if flight_key != key or not _details_compatible(detail, flight_detail):
            continue
        filled = False
        if flight.fuel_added_before_qty is None and flight.fuel_added_after_qty is None:
            for k in _FUEL_ADDED_FIELDS:
                if k in new_fuel:
                    setattr(flight, k, new_fuel[k])
                    filled = True
        if flight.fuel_remaining_qty is None and "fuel_remaining_qty" in new_fuel:
            flight.fuel_remaining_qty = new_fuel["fuel_remaining_qty"]
            flight.fuel_remaining_by_tank = fields.get("fuel_remaining_by_tank")
            filled = True
        return filled
    return False


def execute_airframe_import(
    parsed: ParsedFile,
    mapping: dict[str, str],
    aircraft: Any,
    batch_id: int,
    opening_counters: dict[str, float | None] | None = None,
    skip_row_nums: set[int] | None = None,
) -> AirframeImportResult:
    """Create Flight rows from *parsed* using *mapping*.

    Rows are added to db.session but NOT committed — the caller commits after
    updating the batch record.  Counter continuity is checked in date order
    against the previous imported row (and the opening counters, if given),
    producing warnings rather than errors. *skip_row_nums* lets the caller
    carve out rows it's handling separately — near-match conflicts routed to
    the interactive review step in app/flights/routes.py — so they're
    excluded entirely from this pass.
    """
    from models import Flight, db  # pyright: ignore[reportMissingImports]

    result = AirframeImportResult()
    col_index = {col: i for i, col in enumerate(parsed.norm_cols)}
    date_idx = next(
        (col_index[c] for c, t in mapping.items() if t == "date" and c in col_index),
        None,
    )
    skip_row_nums = skip_row_nums or set()

    existing = _fetch_existing_dedup_index(aircraft.id)
    tanks = aircraft_tanks(aircraft)
    usually_before = aircraft.refuel_timing == "before"
    rows: list[tuple[int, dict[str, Any], str | None]] = []
    for row_num, row in enumerate(parsed.data_rows, start=1):
        if row_num in skip_row_nums:
            continue
        if _is_subtotal(row, date_idx):
            result.subtotals += 1
            continue

        date_val = _parse_row_date(row, mapping, col_index)
        if date_val is None:
            raw_date = (
                row[date_idx] if date_idx is not None and date_idx < len(row) else None
            )
            result.skipped.append((row_num, f"unparseable date: {raw_date!r}"))
            continue

        fields, crew_name, parse_warnings = _build_airframe_fields(
            row, mapping, col_index, date_val, tanks, usually_before
        )
        for col, target, raw_repr in parse_warnings:
            result.parse_warnings.append((row_num, col, target, raw_repr))

        dup_key = _dup_key(fields)
        dup_detail = _fields_dup_detail(fields)
        if existing.contains(dup_key, dup_detail):
            if _fill_fuel_on_duplicate(aircraft.id, fields):
                result.fuel_filled += 1
            result.duplicates.append(
                (
                    row_num,
                    _(
                        "matches a flight already in this aircraft's log "
                        "(same date, route, duration and landings)"
                    ),
                )
            )
            continue
        existing.add(dup_key, dup_detail)

        rows.append((row_num, fields, crew_name))

    # Continuity checks run in chronological order (file order as tiebreaker).
    rows.sort(key=lambda item: (item[1]["date"], item[0]))
    prev_end: dict[str, float | None] = {
        "flight": (opening_counters or {}).get("flight"),
        "engine": (opening_counters or {}).get("engine"),
    }
    for row_num, fields, _crew in rows:
        for kind, start_key, end_key in (
            ("flight", "flight_counter_start", "flight_counter_end"),
            ("engine", "engine_counter_start", "engine_counter_end"),
        ):
            start = fields.get(start_key)
            prev = prev_end[kind]
            if (
                start is not None
                and prev is not None
                and abs(start - prev) > _COUNTER_TOLERANCE
            ):
                result.continuity_warnings.append((row_num, kind, prev, start))
            if fields.get(end_key) is not None:
                prev_end[kind] = fields[end_key]

    earliest = rows[0][1]["date"] if rows else date.today()
    if opening_counters and any(v is not None for v in opening_counters.values()):
        # Baseline entry seeding the counters: zero-length deltas so hours
        # statistics are unaffected, dated before the first imported flight.
        baseline = Flight(
            aircraft_id=aircraft.id,
            airframe_import_batch_id=batch_id,
            source="import",
            date=earliest - timedelta(days=1),
            departure_icao="ZZZZ",
            arrival_icao="ZZZZ",
            flight_time_counter_start=opening_counters.get("flight"),
            flight_time_counter_end=opening_counters.get("flight"),
            engine_time_counter_start=opening_counters.get("engine"),
            engine_time_counter_end=opening_counters.get("engine"),
            notes="Opening counters (imported)",
        )
        db.session.add(baseline)
        result.has_opening_counters = True

    for _row_num, fields, crew_name in rows:
        fe = Flight(
            aircraft_id=aircraft.id,
            airframe_import_batch_id=batch_id,
            source="import",
            pic_name=crew_name,
            **_fields_to_flight_entry_kwargs(fields),
        )
        db.session.add(fe)
        result.imported += 1

    return result


# ── Near-match conflict detection (possible corrections) ───────────────────────

_CANDIDATE_MIN_SCORE = 3
_CANDIDATE_DURATION_TOLERANCE = 1.0
_CANDIDATE_COUNTER_TOLERANCE = 0.3


@dataclass
class AirframeConflictRow:
    """A parsed row that isn't an exact duplicate but scores highly enough
    against one or more existing Flight rows to plausibly be an edited
    version of one of them — needs a human decision, not a guess."""

    row_num: int
    fields: dict[str, Any]
    crew_name: str | None
    candidates: list[tuple[float, int]]  # (score, existing_flight_id), best first


def _score_airframe_non_time_signals(fields: dict[str, Any], existing: Any) -> float:
    """The 5 of 7 _score_airframe_candidate signals that aren't a time of
    day: departure, arrival, duration, landings, flight counter reading.
    Factored out so aircraft/gps_import.py's fuzzy match can reuse them with
    its own time-matching logic (a GPS track's single recorded start/end
    instant needs a wider comparison than a same-source re-import does —
    see _score_airframe_candidate below) instead of duplicating this.
    """
    score: float = 0.0

    dep_new = (fields.get("departure_icao") or "ZZZZ").strip().upper()
    dep_old = (existing.departure_icao or "ZZZZ").strip().upper()
    if dep_new != "ZZZZ" and dep_old != "ZZZZ" and dep_new == dep_old:
        score += 1

    arr_new = (fields.get("arrival_icao") or "ZZZZ").strip().upper()
    arr_old = (existing.arrival_icao or "ZZZZ").strip().upper()
    if arr_new != "ZZZZ" and arr_old != "ZZZZ" and arr_new == arr_old:
        score += 1

    dur_new = _num(fields.get("flight_time"))
    dur_old = _num(existing.flight_time)
    if (
        dur_new is not None
        and dur_old is not None
        and abs(dur_new - dur_old) <= _CANDIDATE_DURATION_TOLERANCE
    ):
        score += 1

    land_new = fields.get("landing_count")
    land_old = existing.landing_count
    if land_new is not None and land_old is not None and land_new == land_old:
        score += 1

    ctr_new = _num(fields.get("flight_counter_end"))
    ctr_old = _num(existing.flight_time_counter_end)
    if (
        ctr_new is not None
        and ctr_old is not None
        and abs(ctr_new - ctr_old) <= _CANDIDATE_COUNTER_TOLERANCE
    ):
        score += 1

    return score


def _score_airframe_candidate(
    fields: dict[str, Any], existing: Any, offset_hours: float
) -> float:
    """Score how likely *existing* (a Flight row) is the same real-world
    flight as *fields* (a freshly parsed row), across 7 points: departure,
    arrival, takeoff time, landing time, duration, landings, flight
    counter reading. A point only counts toward the score if both sides
    have meaningful data for it — "ZZZZ" (unmapped ICAO) and missing values
    are neutral, never a mismatch. The two time points can be fractional —
    see services.time_band_matching.
    """
    from services.time_band_matching import (  # pyright: ignore[reportMissingImports]
        offset_ring_step_minutes,
        taxi_in_score,
        taxi_out_score,
        time_band_score,
    )

    score = _score_airframe_non_time_signals(fields, existing)

    # Both same-pair (existing.takeoff_time/landing_time set — likely a
    # previous airframe import) and cross-pair (existing only has
    # departure_time/arrival_time — a pilot-import placeholder) use the same
    # ring width: 1/3 of this aircraft's flight_counter_offset. Pilots log
    # to a fixed precision (0.1h/6min at the 0.3h default) — a flat few-
    # minutes tolerance would put an ordinary rounding difference in the
    # wrong ring, so the same offset-derived step is used for both instead
    # of a separate hardcoded constant. Cross-pair instead checks the time
    # falls within the taxi window the offset allows — see
    # services.time_band_matching.taxi_out_score.
    offset_step = offset_ring_step_minutes(offset_hours)

    takeoff_new = fields.get("takeoff_time")
    if existing.takeoff_time is not None:
        score += time_band_score(takeoff_new, (existing.takeoff_time,), offset_step)
    else:
        score += taxi_out_score(existing.departure_time, takeoff_new, offset_hours)

    landing_new = fields.get("landing_time")
    if existing.landing_time is not None:
        score += time_band_score(landing_new, (existing.landing_time,), offset_step)
    else:
        score += taxi_in_score(landing_new, existing.arrival_time, offset_hours)

    return score


def find_conflicting_airframe_rows(
    parsed: ParsedFile,
    mapping: dict[str, str],
    aircraft_id: int,
    exclude_row_nums: set[int] | None = None,
) -> list[AirframeConflictRow]:
    """Find rows that aren't an exact duplicate but plausibly match an
    existing Flight row closely enough (score >= _CANDIDATE_MIN_SCORE) to
    need a human decision: keep the existing entry, overwrite it with the
    new data, or import as a genuinely separate new flight.

    Skips subtotal rows, rows with an unparseable date, and exact duplicates
    (same as execute_airframe_import's own dedup), plus any row_num in
    *exclude_row_nums* — typically rows already resolved in an earlier pass
    of this same review.
    """
    from models import Aircraft, Flight, db  # pyright: ignore[reportMissingImports]

    exclude_row_nums = exclude_row_nums or set()
    col_index = {col: i for i, col in enumerate(parsed.norm_cols)}
    date_idx = next(
        (col_index[c] for c, t in mapping.items() if t == "date" and c in col_index),
        None,
    )
    aircraft = db.session.get(Aircraft, aircraft_id)
    offset_hours = float(aircraft.flight_counter_offset) if aircraft else 0.0
    tanks = aircraft_tanks(aircraft) if aircraft else None
    usually_before = aircraft is not None and aircraft.refuel_timing == "before"
    existing = _fetch_existing_dedup_index(aircraft_id)
    conflicts: list[AirframeConflictRow] = []

    for row_num, row in enumerate(parsed.data_rows, start=1):
        if row_num in exclude_row_nums:
            continue
        if _is_subtotal(row, date_idx):
            continue
        date_val = _parse_row_date(row, mapping, col_index)
        if date_val is None:
            continue

        fields, crew_name, _parse_warnings = _build_airframe_fields(
            row, mapping, col_index, date_val, tanks, usually_before
        )
        if existing.contains(_dup_key(fields), _fields_dup_detail(fields)):
            continue  # exact duplicate — execute_airframe_import's own dedup handles this

        same_day = Flight.query.filter_by(aircraft_id=aircraft_id, date=date_val).all()
        scored = []
        for candidate in same_day:
            score = _score_airframe_candidate(fields, candidate, offset_hours)
            # A cancelled-before-takeoff engine run has no clock times on
            # either side, so it can't reach the usual score — still offer
            # it (and let split_airframe_auto_merges merge it).
            if _is_no_takeoff_match(fields, candidate):
                score = max(score, float(_CANDIDATE_MIN_SCORE))
            if score >= _CANDIDATE_MIN_SCORE:
                scored.append((score, candidate.id))
        if scored:
            scored.sort(key=lambda t: -t[0])
            conflicts.append(
                AirframeConflictRow(
                    row_num=row_num,
                    fields=fields,
                    crew_name=crew_name,
                    candidates=scored,
                )
            )

    return conflicts


# ── Merging a row into an existing flight ────────────────────────────────────

# Fields a merge never takes from the parsed row: the date and route are
# what matched it to the existing flight in the first place.
_MERGE_SKIP_FIELDS = frozenset({"date", "departure_icao", "arrival_icao"})


def merge_airframe_into_existing(
    existing: Any, fields: dict[str, Any], crew_name: str | None, *, fill_only: bool
) -> None:
    """Apply a parsed airframe-log row onto *existing* (a Flight), as the
    same real-world flight. Caller must commit.

    *fill_only* (an automatic merge with a flight logged from the pilot
    side) only fills fields that are still empty. Otherwise (the review
    step's "overwrite") the row's values replace the existing ones. Either
    way an empty or unmapped cell never clears data already on the flight
    — e.g. the engine counters, or the pilot's departure/arrival times and
    remarks, which an airframe log row typically doesn't carry.
    """
    for field_name, value in _fields_to_flight_entry_kwargs(fields).items():
        if value is None or field_name in _MERGE_SKIP_FIELDS:
            continue
        current = getattr(existing, field_name)
        if field_name == "notes" and current and current != value:
            if fill_only and value not in current:
                existing.notes = f"{current}\n{value}"
            elif not fill_only:
                existing.notes = value
            continue
        if not fill_only or current is None:
            setattr(existing, field_name, value)
    if crew_name and not existing.pic_name:
        existing.pic_name = crew_name


def _is_pilot_only(existing: Any) -> bool:
    """A flight logged only from the pilot side (e.g. promoted from a
    personal logbook import): nothing airframe-facing recorded yet."""
    return (
        existing.takeoff_time is None
        and existing.landing_time is None
        and existing.flight_time is None
        and existing.flight_time_counter_start is None
        and existing.flight_time_counter_end is None
    )


# Combined score of the two cross-pair time checks (takeoff vs block-off,
# landing vs block-on, each 0–1) needed to merge automatically: both inside
# their offset band, or one inside and the other within the first ring.
_AUTO_MERGE_MIN_TIME_SCORE = 1.75


def _is_no_takeoff_match(fields: dict[str, Any], existing: Any) -> bool:
    """*fields* (a parsed airframe-log row) and *existing* (a flight logged
    only from the pilot side) are the same engine run that never took off —
    see services.no_takeoff_matching."""
    from services.no_takeoff_matching import (  # pyright: ignore[reportMissingImports]
        AirframeSide,
        is_no_takeoff_pair,
        pilot_side_of_flight,
    )

    if not _is_pilot_only(existing):
        return False
    airframe = AirframeSide(
        departure_icao=fields.get("departure_icao"),
        arrival_icao=fields.get("arrival_icao"),
        takeoff_time=fields.get("takeoff_time"),
        landing_time=fields.get("landing_time"),
        flight_time=fields.get("flight_time"),
        landing_count=fields.get("landing_count"),
        engine_time=fields.get("engine_time"),
    )
    return is_no_takeoff_pair(airframe, pilot_side_of_flight(existing))


def _is_strong_cross_match(
    fields: dict[str, Any], existing: Any, offset_hours: float
) -> bool:
    """Same known route, and both takeoff/landing times within the taxi
    window (the aircraft's block-to-airborne offset) of the pilot-side
    departure/arrival times — strong enough to merge without asking."""
    from services.time_band_matching import (  # pyright: ignore[reportMissingImports]
        taxi_in_score,
        taxi_out_score,
    )

    dep = (fields.get("departure_icao") or "ZZZZ").upper()
    arr = (fields.get("arrival_icao") or "ZZZZ").upper()
    if "ZZZZ" in (dep, arr):
        return False
    if (dep, arr) != (
        (existing.departure_icao or "").upper(),
        (existing.arrival_icao or "").upper(),
    ):
        return False
    score = taxi_out_score(
        existing.departure_time, fields.get("takeoff_time"), offset_hours
    ) + taxi_in_score(fields.get("landing_time"), existing.arrival_time, offset_hours)
    return score >= _AUTO_MERGE_MIN_TIME_SCORE


def split_airframe_auto_merges(
    conflicts: list[AirframeConflictRow], aircraft: Any
) -> tuple[list[tuple[AirframeConflictRow, int]], list[AirframeConflictRow]]:
    """Split near-match *conflicts* into (auto_merges, needs_review).

    A row merges automatically — no human decision needed — when exactly
    one of its candidates is a flight logged only from the pilot side (see
    _is_pilot_only) and that candidate is a strong match (see
    _is_strong_cross_match, or _is_no_takeoff_match for an engine run that
    never took off): the two sides then simply complement each
    other, there's nothing to choose between. Each existing flight is
    claimed by at most one row; anything else goes to review.
    """
    from models import Flight, db  # pyright: ignore[reportMissingImports]

    offset_hours = float(aircraft.flight_counter_offset)
    auto: list[tuple[AirframeConflictRow, int]] = []
    review: list[AirframeConflictRow] = []
    claimed: set[int] = set()
    for conflict in conflicts:
        strong = [
            cid
            for _score, cid in conflict.candidates
            if (existing := db.session.get(Flight, cid)) is not None
            and _is_pilot_only(existing)
            and (
                _is_strong_cross_match(conflict.fields, existing, offset_hours)
                or _is_no_takeoff_match(conflict.fields, existing)
            )
        ]
        if len(strong) == 1 and strong[0] not in claimed:
            claimed.add(strong[0])
            auto.append((conflict, strong[0]))
        else:
            review.append(conflict)
    return auto, review
