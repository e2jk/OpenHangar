"""Consistency checks between logged flights and their GPS tracks.

The logbook is authoritative (services.gps_link never changes a recorded
flight), but it is hand-written: an airfield code misread (EDBK for EDRK), a
date off by a day. A flight's GPS track says where and when it really flew,
so crossing the two finds those slips. check_flight() is the one place that
does it; the Data checks page (config.data_checks) lists the findings with a
way to correct the logbook or dismiss them, and the daily checks keep the
count of open findings that the navbar bell and the configuration page show.

The same page also lists counter gaps (check_counters): a flight whose
flight or engine counter starts somewhere else than the previous flight's
ended — a typo, or flights missing from the log. Nothing to apply there:
open the flight, or dismiss it (flights not logged, a counter replaced).
And overlaps (check_overlaps): two flights of one aircraft logged at times
that overlap — one of them has the wrong date or times. And landings
(check_track_landings): the logged count against the touch-and-goes and
full-stop landings the track shows.

A check only reads the first and last track points (and the landing count
stored with the track). Findings are cached
per aircraft with a fingerprint of its
tracked flights (how many, the latest change to any of them, the newest
track); an aircraft is only checked again when that changes — a new flight,
an edit, a new or combined track.
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from itertools import groupby, pairwise
from typing import Any, cast

from models import (  # pyright: ignore[reportMissingImports]
    Aircraft,
    AppSetting,
    DataCheckDismissal,
    Flight,
    GpsTrack,
    Tenant,
    db,
)
from sqlalchemy import (
    JSON,
    DateTime,
    Float,
    Interval,
    and_,
    case,
    func,
    literal,
    not_,
    or_,
    true,
    tuple_,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from services.airfields import (  # pyright: ignore[reportMissingImports]
    airfields_for,
    airfields_for_user,
    fields_stamp,
    user_tenant_ids,
)

# Kinds of finding.
DEPARTURE = "departure"
ARRIVAL = "arrival"
DATE = "date"
OUTSIDE_TIMES = "outside_times"
POSSIBLE_LOCAL_TIMES = "possible_local_times"
FLIGHT_COUNTER = "flight_counter"
ENGINE_COUNTER = "engine_counter"
OVERLAP = "overlap"
TIMES_ORDER = "times_order"
PILOT_LANDINGS = "pilot_landings"
# The logged landings against those the GPS track shows.
GPS_LANDINGS = "gps_landings"
# A field not in the airfield list, checked against the flight before:
# its track should start where the previous one ended.
UNLISTED_FIELD = "unlisted_field"

# A GPS end within this distance of the logged airfield agrees with it
# (same radius services.gps_import uses to name the nearest airfield).
_SAME_FIELD_KM = 5.0
# The GPS track starting or ending this much outside the logged times. A
# logbook records to 0.1 h and the recording usually runs from avionics
# power-on to shutdown, so only a clear gap counts.
_OUTSIDE_TIMES_MARGIN = timedelta(minutes=30)
_CLOCK_OFFSET_TOLERANCE = timedelta(minutes=10)
_UNKNOWN_ICAO = ("", "????")
# A counter start this far from the previous flight's end is a gap (the
# airframe import's own continuity warning uses the same tolerance).
_COUNTER_TOLERANCE = 0.05
# Two flights of one aircraft logged as overlapping by more than this (a
# logbook rounds its times; one flight's arrival is often the next one's
# departure).
_OVERLAP_MARGIN = timedelta(minutes=5)
# A landing logged before its takeoff is a flight across midnight only if
# that makes a plausible flight; longer, one of the two times is wrong (a
# typo), and the flight isn't compared by its times at all.
_MAX_OVERNIGHT = timedelta(hours=12)


def category_labels() -> dict[str, Any]:
    """Each kind of finding's name, translated when shown (lazy): for the
    Data checks page and the weekly digest e-mail."""
    from flask_babel import lazy_gettext as _l  # pyright: ignore[reportMissingImports]

    return {
        DEPARTURE: _l("Departure airfield"),
        ARRIVAL: _l("Arrival airfield"),
        DATE: _l("Date"),
        OUTSIDE_TIMES: _l("GPS track outside the logged times"),
        POSSIBLE_LOCAL_TIMES: _l("Possible local times"),
        FLIGHT_COUNTER: _l("Flight counter start"),
        ENGINE_COUNTER: _l("Engine counter start"),
        OVERLAP: _l("Overlapping flight"),
        TIMES_ORDER: _l("Landing before takeoff"),
        PILOT_LANDINGS: _l("Pilot landings differ from airframe log"),
        GPS_LANDINGS: _l("Landings differ from the GPS track"),
        UNLISTED_FIELD: _l("Airfield not in the list"),
    }


_CACHE_PREFIX = "data_checks:aircraft:"
_COUNT_PREFIX = "data_checks:open:"
_PILOT_CACHE_PREFIX = "data_checks:pilot:"
# A pilot's own findings: those on what they logged. Counter gaps and
# overlaps are about the aircraft's log, so they stay with its owners.
PILOT_KINDS = frozenset(
    {
        DEPARTURE,
        ARRIVAL,
        DATE,
        OUTSIDE_TIMES,
        POSSIBLE_LOCAL_TIMES,
        PILOT_LANDINGS,
        GPS_LANDINGS,
    }
)


@dataclass(frozen=True)
class Finding:
    """One difference between a flight and its GPS track."""

    flight_id: int
    aircraft_id: int
    flight_date: str  # the logged date, ISO
    kind: str
    logged: str  # what the logbook says ("" when empty)
    # What the GPS says ("" when it can't name it) — for a counter gap, the
    # previous flight's end value.
    gps: str
    suggestion: str  # the value "use the GPS value" would set ("" = none)
    distance_km: float | None = None  # departure/arrival: GPS end ↔ logged field
    other_flight_id: int | None = None  # overlaps: the earlier-starting flight

    @property
    def key(self) -> str:
        """Identifies the finding for dismissals: a different GPS value
        (a re-imported or combined track) makes it a new finding."""
        if self.kind in (PILOT_LANDINGS, GPS_LANDINGS, TIMES_ORDER):
            return f"{self.kind}:{self.logged}:{self.gps}"
        return f"{self.kind}:{self.gps}"[:96]


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi, dlambda = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    )
    return 6371.0 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _track_ends(geojson: Any) -> tuple[tuple[float, float], tuple[float, float]] | None:
    """(lat, lon) of a track's first and last point."""
    if not isinstance(geojson, dict):
        return None
    geometry = geojson.get("geometry", geojson)
    coords = geometry.get("coordinates") if isinstance(geometry, dict) else None
    if not isinstance(coords, list) or not coords:
        return None
    return _endpoint_coordinates(coords[0], coords[-1])


def _endpoint_coordinates(
    first: Any, last: Any
) -> tuple[tuple[float, float], tuple[float, float]] | None:
    try:
        return (float(first[1]), float(first[0])), (float(last[1]), float(last[0]))
    except (TypeError, ValueError, IndexError):
        return None


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _logged_window(flight: Any) -> tuple[datetime, datetime] | None:
    start_t = flight.departure_time or flight.takeoff_time
    end_t = flight.arrival_time or flight.landing_time
    if flight.date is None or start_t is None or end_t is None:
        return None
    start = datetime.combine(flight.date, start_t, tzinfo=UTC)
    end = datetime.combine(flight.date, end_t, tzinfo=UTC)
    if end < start:  # past midnight UTC
        end += timedelta(days=1)
        if end - start > _MAX_OVERNIGHT:
            return None  # landing before takeoff: check_times_order
    return start, end


def check_times_order(flights: list[Any]) -> list[Finding]:
    """Flights whose landing is logged before their takeoff, and not as a
    plausible flight across midnight (_MAX_OVERNIGHT): one of the two times
    is wrong. Such a flight isn't compared by its times (no overlap with the
    next day's flight)."""
    found = []
    for flight in flights:
        start_t = flight.departure_time or flight.takeoff_time
        end_t = flight.arrival_time or flight.landing_time
        if flight.date is None or start_t is None or end_t is None:
            continue
        if end_t < start_t and _logged_window(flight) is None:
            found.append(
                Finding(
                    flight_id=flight.id,
                    aircraft_id=flight.aircraft_id,
                    flight_date=flight.date.isoformat(),
                    kind=TIMES_ORDER,
                    logged=f"{start_t:%H:%M}–{end_t:%H:%M}",
                    gps="",
                    suggestion="",
                )
            )
    return found


def _possible_local_times(
    window: tuple[datetime, datetime], off: datetime, on: datetime
) -> bool:
    """Both endpoints must support the same likely UTC offset."""
    if window[0] >= window[1] or off >= on:
        return False
    start_offset, end_offset = window[0] - off, window[1] - on
    return any(
        abs(start_offset - offset) <= _CLOCK_OFFSET_TOLERANCE
        and abs(end_offset - offset) <= _CLOCK_OFFSET_TOLERANCE
        for offset in (timedelta(hours=1), timedelta(hours=2))
    )


def check_flight(
    flight: Any, track: Any, airports: dict[str, tuple[float, float]]
) -> list[Finding]:
    """The differences between *flight* and its GPS *track*."""
    return _check_flight(
        flight,
        track.block_off_utc,
        track.block_on_utc,
        _track_ends(track.geojson),
        airports,
        # A segment still under review (the GPS import's hints) has none.
        getattr(track, "landing_count", None),
    )


def _check_flight(
    flight: Any,
    block_off: datetime | None,
    block_on: datetime | None,
    ends: tuple[tuple[float, float], tuple[float, float]] | None,
    airports: dict[str, tuple[float, float]],
    track_landings: int | None = None,
) -> list[Finding]:
    from aircraft.gps_import import resolve_icao  # pyright: ignore[reportMissingImports]

    def finding(
        kind: str, logged: str, gps: str, suggestion: str, **kw: Any
    ) -> Finding:
        return Finding(
            flight_id=flight.id,
            aircraft_id=flight.aircraft_id,
            flight_date=flight.date.isoformat() if flight.date else "",
            kind=kind,
            logged=logged,
            gps=gps,
            suggestion=suggestion,
            **kw,
        )

    found: list[Finding] = []
    if ends is not None:
        for kind, logged_icao, (lat, lon) in (
            (DEPARTURE, flight.departure_icao, ends[0]),
            (ARRIVAL, flight.arrival_icao, ends[1]),
        ):
            logged = (logged_icao or "").strip().upper()
            field = airports.get(logged)
            if field is None and logged not in _UNKNOWN_ICAO:
                continue  # not in the airfield list: nothing to measure against
            distance = _haversine_km(lat, lon, field[0], field[1]) if field else None
            if distance is not None and distance <= _SAME_FIELD_KM:
                continue
            # Only now name the GPS end (the nearest-airfield search is the
            # slow part of a check).
            gps_icao = resolve_icao(lat, lon, airports) or ""
            if distance is None and not gps_icao:
                continue  # blank in the logbook, no airfield there either
            found.append(
                finding(
                    kind,
                    logged if field else "",
                    gps_icao,
                    gps_icao,
                    distance_km=round(distance, 1) if distance is not None else None,
                )
            )

    if block_off is not None and flight.date is not None:
        off = _utc(block_off)
        window = _logged_window(flight)
        on = _utc(block_on) if block_on is not None else None
        if (
            window is not None
            and on is not None
            and _possible_local_times(window, off, on)
        ):
            found.append(
                finding(
                    POSSIBLE_LOCAL_TIMES,
                    f"{window[0]:%Y-%m-%d %H:%M}–{window[1]:%H:%M}",
                    f"{off:%Y-%m-%d %H:%M}–{on:%H:%M}",
                    "",
                )
            )
        elif off.date() != flight.date:
            found.append(
                finding(
                    DATE,
                    flight.date.isoformat(),
                    off.date().isoformat(),
                    off.date().isoformat(),
                )
            )
        elif (
            window is not None
            and on is not None
            and (
                off < window[0] - _OUTSIDE_TIMES_MARGIN
                or on > window[1] + _OUTSIDE_TIMES_MARGIN
            )
        ):
            found.append(
                finding(
                    OUTSIDE_TIMES,
                    f"{window[0]:%H:%M}–{window[1]:%H:%M}",
                    f"{off:%H:%M}–{on:%H:%M}",
                    "",
                )
            )
    landings = check_track_landings(flight, track_landings)
    if landings is not None:
        found.append(landings)
    return found


def check_track_landings(flight: Any, track_landings: int | None) -> Finding | None:
    """Flag logged landings that differ from those the GPS track shows
    (GpsTrack.landing_count, touch-and-goes included). The logged count is
    the airframe total, else the pilot's day and night landings; nothing
    is compared when either side is unknown. No GPS value to apply: a
    touch-and-go somewhere the recording never stood still isn't counted
    (see services.gps_import), so the track can be the one that's short."""
    if track_landings is None:
        return None
    logged = flight.landing_count
    if logged is None and (
        flight.landings_day is not None or flight.landings_night is not None
    ):
        logged = (flight.landings_day or 0) + (flight.landings_night or 0)
    if logged is None or logged == track_landings:
        return None
    return Finding(
        flight_id=flight.id,
        aircraft_id=flight.aircraft_id,
        flight_date=flight.date.isoformat() if flight.date else "",
        kind=GPS_LANDINGS,
        logged=str(logged),
        gps=str(track_landings),
        suggestion="",
    )


_COUNTERS = (
    (FLIGHT_COUNTER, "flight_time_counter_start", "flight_time_counter_end"),
    (ENGINE_COUNTER, "engine_time_counter_start", "engine_time_counter_end"),
)


def _departure_time(flight: Any) -> time | None:
    return cast("time | None", flight.departure_time or flight.takeoff_time)


def _counter_differences(previous: Any, following: Any) -> list[float]:
    return [
        abs(float(start) - float(end))
        for _, start_name, end_name in _COUNTERS
        if (start := getattr(following, start_name)) is not None
        and (end := getattr(previous, end_name)) is not None
    ]


def _continuous(first: Any, second: Any) -> bool:
    differences = _counter_differences(first, second)
    return bool(differences) and max(differences) <= _COUNTER_TOLERANCE


def _counter_order(day: list[Any]) -> list[Any]:
    """Reorder a day only when the available counters support one sequence."""
    timed = [flight.id for flight in day if flight.departure_time is not None]
    if len(timed) == len(day) or all(_continuous(a, b) for a, b in pairwise(day)):
        return day

    candidates: dict[tuple[int, ...], list[Any]] = {}

    def consider(candidate: list[Any]) -> None:
        if [f.id for f in candidate if f.departure_time is not None] != timed:
            return
        if all(_continuous(a, b) for a, b in pairwise(candidate)):
            candidates[tuple(f.id for f in candidate)] = candidate

    if all(_departure_time(f) is not None for f in day):
        consider(sorted(day, key=lambda f: (_departure_time(f) or time.min, f.id)))

    for _, start_attr, end_attr in _COUNTERS:
        readings = [
            (getattr(flight, start_attr), getattr(flight, end_attr)) for flight in day
        ]
        if any(start is None or end is None for start, end in readings):
            continue
        # Equal readings cannot establish an order on this counter alone.
        if len(set(readings)) != len(day):
            continue
        readings_by_id = dict(zip((f.id for f in day), readings))
        consider(sorted(day, key=lambda f: readings_by_id[f.id]))

    return next(iter(candidates.values())) if len(candidates) == 1 else day


def check_counters(flights: list[Any]) -> list[Finding]:
    """Report gaps between successive flights, with conservative same-day ordering.

    Preserve known departure times and use takeoff times or counter sequences
    when the available counters support a continuous order. Missing ends break the counter chain.
    """
    by_time = sorted(
        flights,
        key=lambda f: (
            f.date or date.min,
            f.departure_time is None,
            f.departure_time or time.min,
            f.id,
        ),
    )
    ordered = [
        flight
        for _, day in groupby(by_time, key=lambda f: f.date)
        for flight in _counter_order(list(day))
    ]
    found: list[Finding] = []
    for kind, start_attr, end_attr in _COUNTERS:
        previous_end: float | None = None
        for flight in ordered:
            start = getattr(flight, start_attr)
            end = getattr(flight, end_attr)
            if (
                start is not None
                and previous_end is not None
                and abs(float(start) - previous_end) > _COUNTER_TOLERANCE
            ):
                found.append(
                    Finding(
                        flight_id=flight.id,
                        aircraft_id=flight.aircraft_id,
                        flight_date=flight.date.isoformat() if flight.date else "",
                        kind=kind,
                        logged=f"{float(start):.1f}",
                        gps=f"{previous_end:.1f}",
                        suggestion="",
                    )
                )
            previous_end = float(end) if end is not None else None
    return found


def _aircraft_counter_gaps(aircraft_id: int, flights: list[Any]) -> list[Finding]:
    """Use SQL ordering except where an untimed flight can move within a day."""
    untimed_days = {f.date for f in flights if f.departure_time is None}
    if sum(f.date in untimed_days for f in flights) > len(untimed_days):
        return check_counters(flights)

    windows = (
        db.select(
            Flight.id,
            Flight.date,
            *(
                column
                for kind, start, end in _COUNTERS
                for column in (
                    getattr(Flight, start).cast(Float).label(f"{kind}_start"),
                    func.lag(getattr(Flight, end).cast(Float))
                    .over(
                        order_by=(
                            Flight.date,
                            Flight.departure_time.asc().nullslast(),
                            Flight.id,
                        )
                    )
                    .label(f"{kind}_previous"),
                )
            ),
        )
        .where(Flight.aircraft_id == aircraft_id)
        .subquery()
    )
    findings: list[Finding] = []
    for kind, _, _ in _COUNTERS:
        start = windows.c[f"{kind}_start"]
        previous = windows.c[f"{kind}_previous"]
        rows = db.session.execute(
            db.select(windows.c.id, windows.c.date, start, previous)
            .where(func.abs(start - previous) > _COUNTER_TOLERANCE)
            .order_by(windows.c.date, windows.c.id)
        )
        findings.extend(
            Finding(
                flight_id=flight_id,
                aircraft_id=aircraft_id,
                flight_date=day.isoformat(),
                kind=kind,
                logged=f"{logged:.1f}",
                gps=f"{expected:.1f}",
                suggestion="",
            )
            for flight_id, day, logged, expected in rows
        )
    return findings


def check_overlaps(flights: list[Any]) -> list[Finding]:
    """Flights of one aircraft logged at overlapping times (by more than
    _OVERLAP_MARGIN): listed on the later-starting one, with the window of
    the one it overlaps. Flights without both times aren't compared."""
    windows = sorted(
        ((w, f) for f in flights if (w := _logged_window(f)) is not None),
        key=lambda pair: (pair[0], pair[1].id),
    )
    found: list[Finding] = []
    for i, ((start, end), flight) in enumerate(windows):
        for (other_start, other_end), other in windows[:i]:
            if min(end, other_end) - max(start, other_start) > _OVERLAP_MARGIN:
                found.append(
                    Finding(
                        flight_id=flight.id,
                        aircraft_id=flight.aircraft_id,
                        flight_date=flight.date.isoformat(),
                        kind=OVERLAP,
                        logged=f"{start:%H:%M}–{end:%H:%M}",
                        gps=f"{other_start:%H:%M}–{other_end:%H:%M}",
                        suggestion="",
                        other_flight_id=other.id,
                    )
                )
                break
    return found


def _aircraft_overlaps(aircraft_id: int, flights: list[Any]) -> list[Finding]:
    """Find the earliest prior intersecting interval, including nested flights."""
    if db.engine.dialect.name != "postgresql":
        return check_overlaps(flights)

    departure = func.coalesce(Flight.departure_time, Flight.takeoff_time)
    arrival = func.coalesce(Flight.arrival_time, Flight.landing_time)
    end_date = case((arrival < departure, Flight.date.op("+")(1)), else_=Flight.date)
    # Landing before takeoff by less than 12 h means more than 12 h across
    # midnight: a wrong time, left out (check_times_order reports it).
    implausible = and_(
        arrival < departure,
        (departure - arrival)
        < literal(timedelta(hours=24) - _MAX_OVERNIGHT, type_=Interval()),
    )
    windows = (
        db.select(
            Flight.id,
            Flight.date,
            Flight.date.op("+", return_type=DateTime())(departure).label("off"),
            end_date.op("+", return_type=DateTime())(arrival).label("on"),
        )
        .where(
            Flight.aircraft_id == aircraft_id,
            departure.is_not(None),
            arrival.is_not(None),
            not_(implausible),
        )
        .cte("flight_windows")
    )
    window_order = (windows.c.off, windows.c.on, windows.c.id)
    candidates = db.select(
        windows,
        func.max(windows.c.on)
        .over(order_by=window_order, rows=(None, -1))
        .label("last_prior_arrival"),
    ).subquery("candidates")
    previous = windows.alias("previous")
    margin = literal(_OVERLAP_MARGIN, type_=Interval())
    first_overlap = (
        db.select(previous.c.id, previous.c.off, previous.c.on)
        .where(
            tuple_(previous.c.off, previous.c.on, previous.c.id)
            < tuple_(candidates.c.off, candidates.c.on, candidates.c.id),
            previous.c.on > candidates.c.off + margin,
        )
        .order_by(previous.c.off, previous.c.on, previous.c.id)
        .limit(1)
        .correlate(candidates)
        .lateral()
    )
    rows = db.session.execute(
        db.select(
            candidates.c.id,
            candidates.c.date,
            candidates.c.off,
            candidates.c.on,
            first_overlap.c.id,
            first_overlap.c.off,
            first_overlap.c.on,
        )
        .select_from(candidates.join(first_overlap, true()))
        .where(
            candidates.c.on > candidates.c.off + margin,
            candidates.c.last_prior_arrival > candidates.c.off + margin,
        )
        .order_by(candidates.c.off, candidates.c.on, candidates.c.id)
    )
    return [
        Finding(
            flight_id=flight_id,
            aircraft_id=aircraft_id,
            flight_date=day.isoformat(),
            kind=OVERLAP,
            logged=f"{off:%H:%M}–{on:%H:%M}",
            gps=f"{previous_off:%H:%M}–{previous_on:%H:%M}",
            suggestion="",
            other_flight_id=previous_id,
        )
        for flight_id, day, off, on, previous_id, previous_off, previous_on in rows
    ]


def check_pilot_landings(flight: Any) -> Finding | None:
    """Flag an airframe total that disagrees with recorded pilot landings."""
    if flight.landing_count is None:
        return None
    day, night = flight.landings_day, flight.landings_night
    if day is None and night is None:
        return None
    minimum = (day or 0) + (night or 0)
    complete = day is not None and night is not None
    if minimum <= flight.landing_count and (
        not complete or minimum == flight.landing_count
    ):
        return None
    return Finding(
        flight_id=flight.id,
        aircraft_id=flight.aircraft_id,
        flight_date=flight.date.isoformat(),
        kind=PILOT_LANDINGS,
        logged=str(flight.landing_count),
        gps=str(minimum) if complete else f"≥{minimum}",
        suggestion="",
    )


# ── Per-aircraft cache ────────────────────────────────────────────────────────


def _fingerprint(aircraft_id: int) -> str:
    """Changes whenever a flight of the aircraft is added, edited or removed
    (its counters), or a track is added or combined (the flight changes
    too)."""
    count, last_change, newest_track = (
        db.session.query(
            db.func.count(Flight.id),
            db.func.max(Flight.updated_at),
            db.func.max(Flight.gps_track_id),
        )
        .filter(Flight.aircraft_id == aircraft_id)
        .one()
    )
    stamp = _utc(last_change).isoformat() if last_change else ""
    tenant_id = db.session.scalar(
        db.select(Aircraft.tenant_id).where(Aircraft.id == aircraft_id)
    )
    fields = fields_stamp([tenant_id] if tenant_id is not None else [])
    # Version 7 adds the comparison of unlisted fields with the flight
    # before; 8 the hangar's own airfields (and their stamp); 9 the
    # comparison of logged landings with the track's; 10 the landings
    # logged before their takeoff.
    return f"10|{count}|{stamp}|{newest_track or ''}|{fields}"


_FLIGHT_CHECK_COLUMNS = (
    Flight.id,
    Flight.aircraft_id,
    Flight.date,
    Flight.departure_icao,
    Flight.arrival_icao,
    Flight.departure_time,
    Flight.arrival_time,
    Flight.takeoff_time,
    Flight.landing_time,
    Flight.flight_time_counter_start,
    Flight.flight_time_counter_end,
    Flight.engine_time_counter_start,
    Flight.engine_time_counter_end,
    Flight.landing_count,
    Flight.landings_day,
    Flight.landings_night,
)


def _flight_check_rows(aircraft_id: int) -> list[Any]:
    return list(
        db.session.execute(
            db.select(*_FLIGHT_CHECK_COLUMNS).where(Flight.aircraft_id == aircraft_id)
        )
    )


def _gps_endpoint_columns(postgresql: bool) -> tuple[Any, Any]:
    geojson = GpsTrack.geojson
    geometry = func.coalesce(geojson.op("->", return_type=JSON())("geometry"), geojson)
    coords = geometry.op("->", return_type=JSON())("coordinates")
    json_type = func.json_typeof if postgresql else func.json_type
    # Keep malformed coordinate values away from PostgreSQL's array-length
    # function. The operator returns JSON null for an explicit null geometry,
    # so COALESCE only falls back for the legacy bare-geometry shape.
    array = case((json_type(coords) == "array", coords))
    point_at = array.op("->", return_type=JSON())
    # SQLite before 3.47 rejects a negative integer operand. Its JSON path
    # syntax returns NULL for an empty array on both older and newer versions.
    last_index = (
        (func.json_array_length(array) - 1).self_group() if postgresql else "$[#-1]"
    )
    return point_at(0), point_at(last_index)


def _tracked_rows(aircraft_id: int) -> list[Any]:
    """The aircraft's flights, with their track's times and end points."""
    first, last = _gps_endpoint_columns(db.engine.dialect.name == "postgresql")
    return list(
        db.session.execute(
            db.select(
                *_FLIGHT_CHECK_COLUMNS,
                GpsTrack.id.label("track_id"),
                GpsTrack.block_off_utc,
                GpsTrack.block_on_utc,
                GpsTrack.landing_count.label("track_landings"),
                first.label("first_point"),
                last.label("last_point"),
            )
            .outerjoin(GpsTrack, Flight.gps_track_id == GpsTrack.id)
            .where(Flight.aircraft_id == aircraft_id)
        )
    )


def check_unlisted_fields(
    rows: list[Any], airports: dict[str, tuple[float, float]]
) -> list[Finding]:
    """A flight from a field not in the airfield list (a private strip)
    can't be measured against it, but the aircraft is still where the
    previous flight's track ended. Of two successive tracked flights, one
    side of the hand-over not in the list: logged as the same field but
    the tracks more than _SAME_FIELD_KM apart, or logged as two fields at
    the same place, is a finding on the later flight."""
    tracked = sorted(
        (
            (r, ends)
            for r in rows
            if r.track_id is not None
            and (ends := _endpoint_coordinates(r.first_point, r.last_point))
        ),
        key=lambda pair: (
            pair[0].date or date.min,
            pair[0].departure_time is None,
            pair[0].departure_time or time.min,
            pair[0].id,
        ),
    )
    found: list[Finding] = []
    for (before, before_ends), (after, after_ends) in pairwise(tracked):
        arrived = (before.arrival_icao or "").strip().upper()
        departs = (after.departure_icao or "").strip().upper()
        if arrived in _UNKNOWN_ICAO or departs in _UNKNOWN_ICAO:
            continue
        if arrived in airports and departs in airports:
            continue  # both measured against the list already
        km = _haversine_km(*before_ends[1], *after_ends[0])
        if (arrived == departs) == (km <= _SAME_FIELD_KM):
            continue
        found.append(
            Finding(
                flight_id=after.id,
                aircraft_id=after.aircraft_id,
                flight_date=after.date.isoformat() if after.date else "",
                kind=UNLISTED_FIELD,
                logged=departs,
                gps=arrived,
                suggestion="",
                distance_km=round(km, 1),
                other_flight_id=before.id,
            )
        )
    return found


def _aircraft_airfields(aircraft_id: int | None) -> dict[str, tuple[float, float]]:
    """The airfield list plus the fields of the aircraft's hangar."""
    tenant_id = (
        db.session.scalar(
            db.select(Aircraft.tenant_id).where(Aircraft.id == aircraft_id)
        )
        if aircraft_id is not None
        else None
    )
    return airfields_for(tenant_id)


def _check_aircraft(aircraft_id: int) -> list[Finding]:
    airports = _aircraft_airfields(aircraft_id)
    every = _tracked_rows(aircraft_id)
    gps = [
        finding
        for row in every
        if row.track_id is not None
        for finding in _check_flight(
            row,
            row.block_off_utc,
            row.block_on_utc,
            _endpoint_coordinates(row.first_point, row.last_point),
            airports,
            row.track_landings,
        )
    ]
    return sorted(
        gps
        + _aircraft_counter_gaps(aircraft_id, every)
        + _aircraft_overlaps(aircraft_id, every)
        + check_times_order(every)
        + check_unlisted_fields(every, airports)
        + [
            finding
            for flight in every
            if (finding := check_pilot_landings(flight)) is not None
        ],
        key=lambda f: (f.flight_date, f.flight_id),
        reverse=True,
    )


def _cached_aircraft(
    setting: AppSetting | None,
) -> tuple[str, list[Finding]] | None:
    if setting is not None and setting.value:
        try:
            cached = json.loads(setting.value)
            return cached["fingerprint"], [Finding(**f) for f in cached["findings"]]
        except (ValueError, TypeError, KeyError):
            pass  # unreadable cache: check again in the next run
    return None


def _cached_findings(
    key: str, fingerprint: str, check: Any, force: bool
) -> list[Finding]:
    """The findings cached under *key*, or *check*() when its fingerprint
    changed (or *force*), stored back. Caller commits."""
    setting = db.session.get(AppSetting, key)
    cached = _cached_aircraft(setting) if not force else None
    if cached is not None and cached[0] == fingerprint:
        return cached[1]
    findings: list[Finding] = check()
    value = json.dumps(
        {"fingerprint": fingerprint, "findings": [asdict(f) for f in findings]}
    )
    if setting is None:
        db.session.add(AppSetting(key=key, value=value))
    else:
        setting.value = value
    return findings


def aircraft_findings(aircraft_id: int, force: bool = False) -> list[Finding]:
    """All findings for the aircraft's tracked flights, dismissed ones
    included — from the cache when nothing changed since the last check,
    unless *force* (the "Run data checks" tool: e.g. after the airfield
    database was updated, which the cache's fingerprint doesn't see).
    Caller commits (a refreshed cache is added to the session)."""
    return _cached_findings(
        f"{_CACHE_PREFIX}{aircraft_id}",
        _fingerprint(aircraft_id),
        lambda: _check_aircraft(aircraft_id),
        force,
    )


def _pilot_flights(user_id: int) -> Any:
    return or_(Flight.pic_user_id == user_id, Flight.second_crew_user_id == user_id)


def _pilot_fingerprint(user_id: int) -> str:
    """As _fingerprint, over the flights the pilot is crew on."""
    count, last_change, newest_track = (
        db.session.query(
            db.func.count(Flight.id),
            db.func.max(Flight.updated_at),
            db.func.max(Flight.gps_track_id),
        )
        .filter(_pilot_flights(user_id))
        .one()
    )
    stamp = _utc(last_change).isoformat() if last_change else ""
    fields = fields_stamp(user_tenant_ids(user_id))
    # Version 2 adds the pilot's hangars' own airfields; 3 the comparison
    # of logged landings with the track's.
    return f"3|{count}|{stamp}|{newest_track or ''}|{fields}"


def _check_pilot(user_id: int) -> list[Finding]:
    """The GPS-track and pilot-landing findings on the pilot's flights, on
    the hangar's aircraft or not (a standalone logbook entry) — measured
    against the airfield list plus the fields of every hangar the pilot
    belongs to (their logbook spans them all)."""
    airports = airfields_for_user(user_id)
    first, last = _gps_endpoint_columns(db.engine.dialect.name == "postgresql")
    rows = list(
        db.session.execute(
            db.select(
                *_FLIGHT_CHECK_COLUMNS,
                GpsTrack.id.label("track_id"),
                GpsTrack.block_off_utc,
                GpsTrack.block_on_utc,
                GpsTrack.landing_count.label("track_landings"),
                first.label("first_point"),
                last.label("last_point"),
            )
            .outerjoin(GpsTrack, Flight.gps_track_id == GpsTrack.id)
            .where(_pilot_flights(user_id))
        )
    )
    found = [
        finding
        for row in rows
        if row.track_id is not None
        for finding in _check_flight(
            row,
            row.block_off_utc,
            row.block_on_utc,
            _endpoint_coordinates(row.first_point, row.last_point),
            airports,
            row.track_landings,
        )
    ] + [finding for row in rows if (finding := check_pilot_landings(row)) is not None]
    return sorted(found, key=lambda f: (f.flight_date, f.flight_id), reverse=True)


def pilot_open_findings(user_id: int) -> list[Finding]:
    """The findings on the flights the pilot is crew on, newest first, not
    dismissed (by anyone: a dismissal is the flight's) — checked again only
    when one of those flights or their tracks changed. Caller commits."""
    findings = _cached_findings(
        f"{_PILOT_CACHE_PREFIX}{user_id}",
        _pilot_fingerprint(user_id),
        lambda: _check_pilot(user_id),
        False,
    )
    dismissed = _dismissed(sorted({f.flight_id for f in findings}))
    return [f for f in findings if (f.flight_id, f.key) not in dismissed]


def _dismissed(flight_ids: list[int]) -> set[tuple[int, str]]:
    if not flight_ids:
        return set()
    rows = DataCheckDismissal.query.filter(
        DataCheckDismissal.flight_id.in_(flight_ids)
    ).all()
    return {(r.flight_id, r.key) for r in rows}


def open_findings(
    tenant_id: int, force: bool = False
) -> list[tuple[Any, list[Finding]]]:
    """(aircraft, its findings not dismissed) for each of the tenant's
    aircraft that has any, by registration — every aircraft checked anew
    when *force* (see aircraft_findings). Caller commits."""
    result: list[tuple[Any, list[Finding]]] = []
    for ac in (
        Aircraft.query.filter_by(tenant_id=tenant_id)
        .order_by(Aircraft.registration)
        .all()
    ):
        findings = aircraft_findings(ac.id, force=force)
        dismissed = _dismissed(sorted({f.flight_id for f in findings}))
        kept = [f for f in findings if (f.flight_id, f.key) not in dismissed]
        if kept:
            result.append((ac, kept))
    return result


def cached_open_findings(
    tenant_id: int,
) -> tuple[list[tuple[Any, list[Finding]]], bool]:
    """Return the last completed findings and whether a refresh is needed.

    A page or dismissal can read this without analysing flight tracks. Drop
    cached references to a flight that has been deleted or moved meanwhile.
    """
    groups: list[tuple[Any, list[Finding]]] = []
    stale = False
    aircraft = Aircraft.query.filter_by(tenant_id=tenant_id).order_by(
        Aircraft.registration
    )
    for ac in aircraft:
        cached = _cached_aircraft(db.session.get(AppSetting, f"{_CACHE_PREFIX}{ac.id}"))
        if cached is None:
            stale = True
            continue
        fingerprint, findings = cached
        stale = stale or fingerprint != _fingerprint(ac.id)
        if not findings:
            continue
        active = set(
            db.session.scalars(db.select(Flight.id).where(Flight.aircraft_id == ac.id))
        )
        dismissed = _dismissed(sorted(active & {f.flight_id for f in findings}))
        visible = [
            f
            for f in findings
            if f.flight_id in active and (f.flight_id, f.key) not in dismissed
        ]
        if visible:
            groups.append((ac, visible))
    return groups, stale


def needs_refresh(tenant_id: int) -> bool:
    """Whether an aircraft's flights changed since its findings were last
    checked: the fingerprints only, no findings read (cheap enough for the
    Configuration page to start a check in advance)."""
    aircraft_ids = db.session.scalars(
        db.select(Aircraft.id).where(Aircraft.tenant_id == tenant_id)
    ).all()
    for aircraft_id in aircraft_ids:
        cached = _cached_aircraft(
            db.session.get(AppSetting, f"{_CACHE_PREFIX}{aircraft_id}")
        )
        if cached is None or cached[0] != _fingerprint(aircraft_id):
            return True
    return False


def dismiss_findings(findings: list[Finding], user_id: int) -> int:
    """Save dismissals once, even if the same findings are submitted concurrently."""
    table = DataCheckDismissal.__table__
    insert = pg_insert if db.engine.dialect.name == "postgresql" else sqlite_insert
    dismissed = 0
    # Bound the number of parameters in each statement, including on SQLite.
    for start in range(0, len(findings), 200):
        rows = [
            {"flight_id": f.flight_id, "key": f.key, "dismissed_by_user_id": user_id}
            for f in findings[start : start + 200]
        ]
        result = db.session.execute(
            insert(table)
            .values(rows)
            .on_conflict_do_nothing(index_elements=[table.c.flight_id, table.c.key])
            .returning(table.c.id)
        )
        dismissed += len(result.scalars().all())
    return dismissed


def record_findings(aircraft_id: int) -> tuple[list[Finding], list[Finding], list[Any]]:
    """Read the recorded flight fields once for the integrity report, without GPS."""
    flights = _flight_check_rows(aircraft_id)
    return (
        _aircraft_counter_gaps(aircraft_id, flights),
        _aircraft_overlaps(aircraft_id, flights),
        flights,
    )


def counter_gaps(aircraft_id: int) -> list[Finding]:
    """The aircraft's counter gaps (check_counters), dismissed ones included
    — counters only, so no GPS track is read and nothing cached."""
    return _aircraft_counter_gaps(aircraft_id, _flight_check_rows(aircraft_id))


def open_counter_gaps(aircraft_id: int) -> list[Finding]:
    """The aircraft's counter gaps not dismissed, for its own page — taken
    from the aircraft's cached findings while they are current (the same
    check made them), else found from its counters."""
    cached = _cached_aircraft(
        db.session.get(AppSetting, f"{_CACHE_PREFIX}{aircraft_id}")
    )
    if cached is not None and cached[0] == _fingerprint(aircraft_id):
        gaps = [f for f in cached[1] if f.kind in (FLIGHT_COUNTER, ENGINE_COUNTER)]
    else:
        gaps = counter_gaps(aircraft_id)
    dismissed = _dismissed(sorted({f.flight_id for f in gaps}))
    return [f for f in gaps if (f.flight_id, f.key) not in dismissed]


def refresh_open_count(tenant_id: int, force: bool = False) -> int:
    """Re-count the tenant's open findings (checking aircraft whose flights
    changed — or all of them when *force*) and store it for the navbar
    bell. Caller commits."""
    return _store_open_count(tenant_id, open_findings(tenant_id, force=force))


def refresh_cached_open_count(tenant_id: int) -> int:
    """Update the navbar from the last scan after dismissing findings."""
    groups, _stale = cached_open_findings(tenant_id)
    return _store_open_count(tenant_id, groups)


def _store_open_count(tenant_id: int, groups: list[tuple[Any, list[Finding]]]) -> int:
    count = sum(len(f) for _ac, f in groups)
    key = f"{_COUNT_PREFIX}{tenant_id}"
    setting = db.session.get(AppSetting, key)
    if setting is None:
        db.session.add(AppSetting(key=key, value=str(count)))
    else:
        setting.value = str(count)
    return count


def open_count_key(tenant_id: int | None) -> str:
    """The AppSetting holding the hangar's count of open findings."""
    return f"{_COUNT_PREFIX}{tenant_id}"


def open_count(tenant_id: int | None, prefetched: dict[str, Any] | None = None) -> int:
    """The stored count of open findings (as of the last refresh).
    *prefetched*: see utils.read_setting."""
    if tenant_id is None:
        return 0
    from utils import read_setting  # pyright: ignore[reportMissingImports]

    setting = read_setting(open_count_key(tenant_id), prefetched)
    try:
        return int(setting.value) if setting and setting.value else 0
    except ValueError:
        return 0


def refresh_all_open_counts() -> None:
    """Refresh each hangar from the daily scheduler under the manual-run lock."""
    from services.data_check_runner import run

    for (tenant_id,) in db.session.query(Tenant.id).all():
        run(tenant_id)


def find(
    flight: Any, key: str, airports: dict[str, tuple[float, float]] | None = None
) -> Finding | None:
    """The finding *key* for *flight* as its data stands now (None when it
    no longer applies — already corrected, or the track changed).
    *airports*: the lookup it was found with — by default the airfield list
    plus the fields of the flight's aircraft's hangar (a pilot's own checks
    pass airfields_for_user, as _check_pilot does)."""
    if airports is None:
        airports = _aircraft_airfields(flight.aircraft_id)
    if key.startswith(f"{PILOT_LANDINGS}:"):
        finding = check_pilot_landings(flight)
        return finding if finding is not None and finding.key == key else None
    if key.startswith(f"{TIMES_ORDER}:"):
        found = check_times_order([flight])
        return found[0] if found and found[0].key == key else None
    if key.startswith(f"{UNLISTED_FIELD}:"):
        found = [
            f
            for f in check_unlisted_fields(_tracked_rows(flight.aircraft_id), airports)
            if f.flight_id == flight.id
        ]
    elif key.startswith((f"{FLIGHT_COUNTER}:", f"{ENGINE_COUNTER}:", f"{OVERLAP}:")):
        siblings = _flight_check_rows(flight.aircraft_id)
        found = [
            f
            for f in _aircraft_counter_gaps(flight.aircraft_id, siblings)
            + _aircraft_overlaps(flight.aircraft_id, siblings)
            if f.flight_id == flight.id
        ]
    elif flight.gps_track is not None:
        found = check_flight(flight, flight.gps_track, airports)
    else:
        return None
    return next((f for f in found if f.key == key), None)


def apply_suggestion(flight: Any, finding: Finding) -> bool:
    """Correct the electronic logbook with the GPS value of *finding*, and
    note on the flight what the paper logbook says — the paper one stays as
    written, so the two can still be reconciled. False when there's no GPS
    value to apply."""
    from flask_babel import gettext as _  # pyright: ignore[reportMissingImports]

    if not finding.suggestion:
        return False
    paper = finding.logged or "—"
    if finding.kind == DEPARTURE:
        flight.departure_icao = finding.suggestion
        note = _(
            "Departure airfield corrected from the GPS track; the paper logbook says %(value)s.",
            value=paper,
        )
    elif finding.kind == ARRIVAL:
        flight.arrival_icao = finding.suggestion
        note = _(
            "Arrival airfield corrected from the GPS track; the paper logbook says %(value)s.",
            value=paper,
        )
    elif finding.kind == DATE:
        flight.date = date.fromisoformat(finding.suggestion)
        note = _(
            "Date corrected from the GPS track; the paper logbook says %(value)s.",
            value=paper,
        )
    else:
        return False
    flight.notes = f"{flight.notes.rstrip()}\n{note}" if flight.notes else note
    return True
