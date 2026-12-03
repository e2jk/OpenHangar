"""Shared validation for the standalone Flight (pilot-only, aircraft_id NULL)
editable field set.

``parse_pilot_fields`` / ``apply_pilot_fields`` hold the validation used by
the pilot-logbook form (``new_entry`` / ``edit_entry`` in
``pilots/routes.py``) — the full, standalone-entry set. A *linked* entry (aircraft_id set) only ever exposes
``PILOT_LINKED_EDITABLE_FIELDS``, handled separately by
``apply_pilot_identity`` in ``flights/routes.py``.
"""

import math
from collections.abc import Mapping
from datetime import date as _date
from datetime import time as _time
from typing import Any

from flask_babel import gettext as _  # pyright: ignore[reportMissingImports]
from models import (  # pyright: ignore[reportMissingImports]
    Flight,
    FstdType,
    LogbookEntryType,
    fits_column,
)
from services.logbook_duration import (  # pyright: ignore[reportMissingImports]
    round_hours,
    round_seconds,
)
from utils import DB_INT_MAX  # pyright: ignore[reportMissingImports]


def _parse_time(val: str, field: str) -> tuple[_time | None, str | None]:
    val = val.strip()
    if not val:
        return None, None
    try:
        h, m = val.split(":")
        t = _time(int(h), int(m))
        return t, None
    except (ValueError, AttributeError, OverflowError):
        # int(h)/int(m) accept arbitrary-precision digit strings, but
        # datetime.time() is C-backed and raises OverflowError (not
        # ValueError) once the value no longer fits a C long — e.g. an
        # hour string of 20+ digits.
        return None, _("%(field)s: enter a valid HH:MM time.", field=field)


# Every hours field of this form has the same column type (NUMERIC(4, 1):
# up to 999.9 h); tests check that they still do.
_HOURS_COLUMN = Flight.__table__.c.night_time


def _parse_decimal(val: str, field: str) -> tuple[float | None, str | None]:
    val = val.strip()
    if not val:
        return None, None
    try:
        n = float(val)
        if not math.isfinite(n):
            return None, _("%(field)s: must be a number.", field=field)
        if n < 0:
            return None, _("%(field)s: must be non-negative.", field=field)
        if not fits_column(_HOURS_COLUMN, n):
            return None, _("%(field)s: number too large.", field=field)
        return round_hours(n), None
    except ValueError:
        return None, _("%(field)s: must be a number.", field=field)


def _parse_int(val: str, field: str) -> tuple[int | None, str | None]:
    val = val.strip()
    if not val:
        return None, None
    try:
        n = int(val)
        if n < 0:
            return None, _("%(field)s: must be non-negative.", field=field)
        if n > DB_INT_MAX:
            return None, _("%(field)s: number too large.", field=field)
        return n, None
    except ValueError:
        return None, _("%(field)s: must be a whole number.", field=field)


def _parse_date(val: str, field: str) -> tuple[_date | None, str | None]:
    val = val.strip()
    if not val:
        return None, None
    try:
        return _date.fromisoformat(val), None
    except ValueError:
        return None, _("%(field)s: enter a valid date (YYYY-MM-DD).", field=field)


def _session_hours(start: _time | None, end: _time | None) -> float | None:
    """Hours between two UTC clock times, to one decimal, wrapping past
    midnight; None unless both are given and differ."""
    if start is None or end is None:
        return None
    minutes = (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)
    if minutes < 0:
        minutes += 24 * 60
    return round_seconds(minutes * 60) if minutes else None


def parse_pilot_fields(f: Mapping[str, str]) -> tuple[dict[str, Any], list[str]]:
    """Parse + validate the editable standalone PilotLogbookEntry fields.

    Mirrors ``_entry_from_form``'s existing logic exactly: date required/ISO;
    times ``HH:MM``; decimals/ints non-negative. An FSTD session keeps its
    device (``other_aircraft_*`` = device make/model + optional identifier),
    route and session start/end times — so toggling a flight to FSTD (or
    back) never drops them — and only nulls what can't apply to a
    simulator: landings and the single/multi-pilot flight-time columns.
    An empty FSTD duration is derived from the session start/end times.
    A flight nulls ``fstd_type``/``fstd_duration``.
    """
    errors: list[str] = []

    entry_type = (f.get("entry_type") or "").strip() or LogbookEntryType.FLIGHT
    if entry_type not in LogbookEntryType.ALL:
        entry_type = LogbookEntryType.FLIGHT
    is_fstd = entry_type == LogbookEntryType.FSTD

    fstd_type = (f.get("fstd_type") or "").strip() or None
    if fstd_type not in FstdType.ALL:
        fstd_type = None
    fstd_duration, err = _parse_decimal(f.get("fstd_duration", ""), "Sim duration")
    if err:
        errors.append(err)

    date_val, err = _parse_date(f.get("date", ""), "Date")
    if err:
        errors.append(err)
    elif date_val is None:
        from flask_babel import gettext as _  # pyright: ignore[reportMissingImports]

        errors.append(_("Date is required."))

    dep_time, err = _parse_time(f.get("departure_time", ""), "Departure time")
    if err:
        errors.append(err)
    arr_time, err = _parse_time(f.get("arrival_time", ""), "Arrival time")
    if err:
        errors.append(err)
    takeoff_time, err = _parse_time(f.get("takeoff_time", ""), "Takeoff time")
    if err:
        errors.append(err)
    landing_time, err = _parse_time(f.get("landing_time", ""), "Landing time")
    if err:
        errors.append(err)

    night_time, err = _parse_decimal(f.get("night_time", ""), "Night time")
    if err:
        errors.append(err)
    instrument_time, err = _parse_decimal(
        f.get("instrument_time", ""), "Instrument time"
    )
    if err:
        errors.append(err)
    landings_day, err = _parse_int(f.get("landings_day", ""), "Day landings")
    if err:
        errors.append(err)
    landings_night, err = _parse_int(f.get("landings_night", ""), "Night landings")
    if err:
        errors.append(err)
    sp_se, err = _parse_decimal(f.get("single_pilot_se", ""), "S/E time")
    if err:
        errors.append(err)
    sp_me, err = _parse_decimal(f.get("single_pilot_me", ""), "M/E time")
    if err:
        errors.append(err)
    multi_pilot, err = _parse_decimal(f.get("multi_pilot", ""), "Multi-pilot time")
    if err:
        errors.append(err)
    fn_pic, err = _parse_decimal(f.get("function_pic", ""), "PIC function")
    if err:
        errors.append(err)
    fn_co, err = _parse_decimal(f.get("function_copilot", ""), "Co-pilot function")
    if err:
        errors.append(err)
    fn_dual, err = _parse_decimal(f.get("function_dual", ""), "Dual function")
    if err:
        errors.append(err)
    fn_inst, err = _parse_decimal(
        f.get("function_instructor", ""), "Instructor function"
    )
    if err:
        errors.append(err)

    if is_fstd and fstd_duration is None:
        fstd_duration = _session_hours(dep_time, arr_time)

    values: dict[str, Any] = {
        "date": date_val,
        "other_aircraft_type": (f.get("aircraft_type") or "").strip() or None,
        "other_aircraft_type_icao": (f.get("aircraft_type_icao") or "").strip() or None,
        "other_aircraft_registration": (f.get("aircraft_registration") or "").strip()
        or None,
        "departure_icao": (f.get("departure_place") or "").strip() or None,
        "departure_time": dep_time,
        "arrival_icao": (f.get("arrival_place") or "").strip() or None,
        "arrival_time": arr_time,
        "takeoff_time": takeoff_time,
        "landing_time": landing_time,
        "pic_name": (f.get("pic_name") or "").strip() or None,
        "night_time": night_time,
        "instrument_time": instrument_time,
        "landings_day": None if is_fstd else landings_day,
        "landings_night": None if is_fstd else landings_night,
        "single_pilot_se": None if is_fstd else sp_se,
        "single_pilot_me": None if is_fstd else sp_me,
        "multi_pilot": None if is_fstd else multi_pilot,
        "function_pic": fn_pic,
        "function_copilot": fn_co,
        "function_dual": fn_dual,
        "function_instructor": fn_inst,
        "notes": (f.get("remarks") or "").strip() or None,
        "entry_type": entry_type,
        "fstd_type": fstd_type if is_fstd else None,
        "fstd_duration": fstd_duration if is_fstd else None,
    }
    return values, errors


def parse_linked_pilot_fields(f: Mapping[str, str]) -> tuple[dict[str, Any], list[str]]:
    """Parse + validate the user-entered subset of a *linked* PilotLogbookEntry.

    An empty ``departure_time``/``arrival_time`` parses to ``None``, meaning
    "mirror the flight's corresponding time" — resolved by the caller
    (``flights.routes.apply_linked_pilot_entry``) against the current flight.
    """
    errors: list[str] = []
    night_time, err = _parse_decimal(f.get("night_time", ""), "Night time")
    if err:
        errors.append(err)
    instrument_time, err = _parse_decimal(
        f.get("instrument_time", ""), "Instrument time"
    )
    if err:
        errors.append(err)
    landings_day, err = _parse_int(f.get("landings_day", ""), "Day landings")
    if err:
        errors.append(err)
    landings_night, err = _parse_int(f.get("landings_night", ""), "Night landings")
    if err:
        errors.append(err)
    multi_pilot, err = _parse_decimal(f.get("multi_pilot", ""), "Multi-pilot time")
    if err:
        errors.append(err)
    dep_time, err = _parse_time(f.get("departure_time", ""), "Departure time")
    if err:
        errors.append(err)
    arr_time, err = _parse_time(f.get("arrival_time", ""), "Arrival time")
    if err:
        errors.append(err)

    values: dict[str, Any] = {
        "night_time": night_time,
        "instrument_time": instrument_time,
        "landings_day": landings_day,
        "landings_night": landings_night,
        "multi_pilot": multi_pilot,
        "pic_name": (f.get("pic_name") or "").strip() or None,
        "departure_time": dep_time,
        "arrival_time": arr_time,
    }
    return values, errors


def apply_pilot_fields(entry: Flight, values: dict[str, Any]) -> None:
    """Assign parsed editable-field values onto ``entry`` (a standalone
    Flight row, aircraft_id NULL).

    Mirrors ``edit_entry``'s pre-existing behaviour exactly: ``cross_country``
    has no form field anywhere, so it is always nulled on a standalone save
    (this matches copying *all* table columns from a freshly-built entry,
    which is what the online form did before this extraction).
    """
    for key, value in values.items():
        setattr(entry, key, value)
    entry.cross_country = None
