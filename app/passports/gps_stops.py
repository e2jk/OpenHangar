"""Intermediate stops a participant's own GPS tracks suggest (#635).

Suggestions only: nothing here awards a stamp. A candidate is shown with its
evidence on the airfield's passport page and becomes a visit only when the
participant confirms it (a PassportVisit of kind "confirmed_gps", with the
flight as its support). The departure and the final arrival are the
logbook's own evidence (an arrival code earns the stamp), so only stops
*between* two airborne stretches of one flight's track are looked for: the
landing on a cross-country flight logged as one entry, or a full-stop
landing in a training flight.

Stored tracks keep positions only (services.gps_link: parts with start, end
and point count, no per-point times or speeds), so a point's time is spread
evenly over its part and each speed is derived from two consecutive
positions. A stop then needs all of:

- airborne before and after: a run of slow movement (below
  _AIRBORNE_KT) with fast movement sustained for _SUSTAIN_S on both sides
  (a shorter fast stretch is a position glitch);
- dwell: at least STOP_MIN_MINUTES from its first to its last point, so a
  touch-and-go (still fast on the runway) or one slow sample never counts;
- a standstill: somewhere at or below _STANDSTILL_KT;
- recorded slow on both sides of a recording gap (the logger stopped with
  the engine, say): a gap in flight is never read as time on the ground;
- every point of it within STOP_RADIUS_KM of one passport airfield, and no
  other known airfield (the bundled list, the viewer's hangars' own fields,
  the passport's other airfields) about as close — two parallel fields next
  to each other give no suggestion rather than a wrong one.

Only the viewer's own logbook flights (the pilot-logbook identity slots, as
for logged arrivals) within the passport dates are read.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from typing import Any

from flask_babel import gettext as _
from models import (
    Flight,
    Passport,
    PassportGpsStopDismissal,
    PassportParticipant,
    PassportVisit,
    db,
)
from services.photo_hints import AMBIGUOUS_RATIO
from sqlalchemy.orm import selectinload

from passports.eligibility import eligible_flight
from passports.evidence import visit_values
from passports.management import BuilderError

STOP_MIN_MINUTES = 3.0
STOP_RADIUS_KM = 3.0
_AIRBORNE_KT = 30.0
_STANDSTILL_KT = 5.0
_SUSTAIN_S = 30.0
# A longer time between two recorded points is a recording gap.
_GAP_S = 60.0
# Another airfield this close to the passport airfield is the same field
# listed twice (a code change), not a competitor.
_SAME_FIELD_KM = 0.5
_KM_TO_NM = 1 / 1.852
_KT_TO_KMH = 1.852


@dataclass
class _Point:
    lat: float
    lon: float
    at: datetime
    part: int


def _km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    )
    return 6371.0 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _when(raw: Any) -> datetime | None:
    try:
        value = datetime.fromisoformat(raw) if isinstance(raw, str) else raw
    except ValueError:
        return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _coords(geojson: Any) -> list[tuple[float, float]]:
    geometry = geojson.get("geometry") if isinstance(geojson, dict) else None
    raw = geometry.get("coordinates") if isinstance(geometry, dict) else None
    coords = []
    for item in raw if isinstance(raw, list) else []:
        try:
            coords.append((float(item[1]), float(item[0])))
        except (TypeError, ValueError, IndexError):
            return []
    return coords


def track_points(track: Any) -> list[_Point]:
    """The track's positions with their (estimated) times, in time order.
    Empty when the track doesn't say when it was recorded."""
    coords = _coords(track.geojson)
    props = track.geojson.get("properties") if isinstance(track.geojson, dict) else {}
    stored = props.get("parts") if isinstance(props, dict) else None
    spans: list[tuple[int, datetime | None, datetime | None]] = []
    if isinstance(stored, list) and stored:
        try:
            spans = [
                (int(part["n"]), _when(part.get("start")), _when(part.get("end")))
                for part in stored
            ]
        except (TypeError, KeyError, ValueError):
            spans = []
        if sum(n for n, _start, _end in spans) != len(coords):
            spans = []
    if not spans:
        spans = [(len(coords), _when(track.block_off_utc), _when(track.block_on_utc))]
    points: list[_Point] = []
    at = 0
    for index, (n, start, end) in enumerate(spans):
        if start is None or end is None or end < start:
            return []
        step = (end - start) / (n - 1) if n > 1 else timedelta(0)
        points += [
            _Point(lat, lon, start + step * k, index)
            for k, (lat, lon) in enumerate(coords[at : at + n])
        ]
        at += n
    points.sort(key=lambda p: p.at)
    return points


@dataclass
class _Run:
    points: list[_Point]
    slowest_kt: float
    gap: bool


def ground_stops(points: list[_Point]) -> list[_Run]:
    """Slow stretches between two airborne ones that pass the dwell,
    standstill and recording-gap rules above (any airfield)."""
    speeds: list[float] = []
    gaps: list[bool] = []
    for a, b in pairwise(points):
        seconds = (b.at - a.at).total_seconds()
        gaps.append(a.part != b.part or seconds > _GAP_S)
        distance = _km(a.lat, a.lon, b.lat, b.lon)
        speeds.append(
            distance / _KT_TO_KMH / (seconds / 3600) if seconds > 0 else math.inf
        )
    fast = [speed >= _AIRBORNE_KT for speed in speeds]
    # A fast stretch shorter than _SUSTAIN_S is a position glitch, not flight.
    k = 0
    while k < len(fast):
        if not fast[k]:
            k += 1
            continue
        first = k
        while k < len(fast) and fast[k]:
            k += 1
        if (points[k].at - points[first].at).total_seconds() < _SUSTAIN_S:
            fast[first:k] = [False] * (k - first)
    runs: list[_Run] = []
    k = 0
    while k < len(speeds):
        if fast[k]:
            k += 1
            continue
        first = k
        while k < len(speeds) and not fast[k]:
            k += 1
        last = k - 1
        if first == 0 or k == len(speeds):
            continue  # taxi before departure or after the final arrival
        if gaps[first] or gaps[last]:
            continue  # not recorded slow on both sides of a gap
        run_points = points[first : last + 2]
        dwell = (run_points[-1].at - run_points[0].at).total_seconds()
        slowest = min(speeds[first : last + 1])
        if dwell < STOP_MIN_MINUTES * 60 or slowest > _STANDSTILL_KT:
            continue
        runs.append(_Run(run_points, slowest, any(gaps[first : last + 1])))
    return runs


def _matching_target(
    run: _Run,
    targets: list[dict[str, Any]],
    airfields: dict[str, tuple[float, float]],
) -> tuple[dict[str, Any], float] | None:
    lat = sum(p.lat for p in run.points) / len(run.points)
    lon = sum(p.lon for p in run.points) / len(run.points)
    located = [
        (_km(lat, lon, float(t["latitude"]), float(t["longitude"])), t)
        for t in targets
        if t.get("latitude") is not None and t.get("longitude") is not None
    ]
    if not located:
        return None
    distance, target = min(located, key=lambda item: item[0])
    t_lat, t_lon = float(target["latitude"]), float(target["longitude"])
    if any(_km(p.lat, p.lon, t_lat, t_lon) > STOP_RADIUS_KM for p in run.points):
        return None
    codes = {
        str(code).strip().upper()
        for code in (target.get("ident"), target.get("icao_code"))
        if code
    }
    limit = max(distance, 0.2) * AMBIGUOUS_RATIO
    others = [
        (o_lat, o_lon)
        for code, (o_lat, o_lon) in airfields.items()
        if code not in codes and abs(o_lat - lat) < 0.2 and abs(o_lon - lon) < 0.3
    ] + [
        (float(t["latitude"]), float(t["longitude"]))
        for _d, t in located
        if t is not target
    ]
    for o_lat, o_lon in others:
        if (
            _km(o_lat, o_lon, t_lat, t_lon) > _SAME_FIELD_KM
            and _km(lat, lon, o_lat, o_lon) < limit
        ):
            return None  # a second field about as close: no suggestion
    return target, distance


def _own_tracked_flights(
    user_id: int, start: date | None, end: date | None
) -> list[Flight]:
    today = date.today()
    query = (
        Flight.query.options(
            selectinload(Flight.gps_track),  # type: ignore[arg-type]
            selectinload(Flight.aircraft),  # type: ignore[arg-type]
        )
        .filter(
            db.or_(
                Flight.pic_user_id == user_id, Flight.second_crew_user_id == user_id
            ),
            Flight.gps_track_id.is_not(None),
            Flight.date <= (min(end, today) if end is not None else today),
        )
        .order_by(Flight.date.desc(), Flight.id.desc())
    )
    if start is not None:
        query = query.filter(Flight.date >= start)
    return [flight for flight in query.all() if eligible_flight(flight)]


def stop_candidates(
    passport: Passport,
    user_id: int,
    rows: list[dict[str, Any]],
    airfields: dict[str, tuple[float, float]],
) -> dict[int, list[dict[str, Any]]]:
    """{target_id: [candidate, newest first]} for the viewer's own tracked
    flights. A flight already among an airfield's evidence (its logged
    arrival — excluded or not — or a visit it supports) isn't suggested
    there again, nor one the viewer dismissed there; one flight's several
    stops at one airfield are one candidate, the longest."""
    known = {
        row["target_id"]: {e["flight_id"] for e in row["events"] if e["flight_id"]}
        for row in rows
    }
    dismissed: dict[int, set[int]] = {}
    for airfield_id, flight_id in db.session.execute(
        db.select(
            PassportGpsStopDismissal.airfield_id, PassportGpsStopDismissal.flight_id
        ).where(PassportGpsStopDismissal.user_id == user_id)
    ):
        dismissed.setdefault(airfield_id, set()).add(flight_id)
    for row in rows:
        known[row["target_id"]] |= dismissed.get(row["id"], set())
    found: dict[int, dict[int, dict[str, Any]]] = {}
    for flight in _own_tracked_flights(user_id, passport.start_date, passport.end_date):
        for run in ground_stops(track_points(flight.gps_track)):
            match = _matching_target(run, rows, airfields)
            if match is None:
                continue
            target, distance = match
            if flight.id in known.get(target["target_id"], set()):
                continue
            minutes = (run.points[-1].at - run.points[0].at).total_seconds() / 60
            per_flight = found.setdefault(target["target_id"], {})
            previous = per_flight.get(flight.id)
            if previous is None or minutes > previous["minutes"]:
                per_flight[flight.id] = {
                    "flight": flight,
                    "flight_id": flight.id,
                    "date": flight.date,
                    "minutes": round(minutes),
                    "slowest_kt": round(run.slowest_kt),
                    "distance_km": round(distance, 1),
                    "distance_nm": round(distance * _KM_TO_NM, 1),
                    "points": len(run.points),
                    "gap": run.gap,
                }
    return {
        target_id: list(per_flight.values()) for target_id, per_flight in found.items()
    }


def candidates_for(
    passport: Passport, user_id: int, rows: list[dict[str, Any]]
) -> dict[int, list[dict[str, Any]]]:
    """stop_candidates against the bundled airfield list and the fields of
    every hangar the viewer belongs to."""
    from services.airfields import airfields_for_user

    return stop_candidates(passport, user_id, rows, airfields_for_user(user_id))


def _suggested(
    passport: Passport,
    participant: PassportParticipant,
    rows: list[dict[str, Any]],
    target_id: int,
    flight_id: int | None,
) -> dict[str, Any]:
    candidate = next(
        (
            candidate
            for candidate in candidates_for(passport, participant.user_id, rows).get(
                target_id, []
            )
            if candidate["flight_id"] == flight_id
        ),
        None,
    )
    if candidate is None:
        raise BuilderError(_("This GPS stop is no longer suggested."), 409)
    return candidate


def dismiss(
    passport: Passport,
    participant: PassportParticipant,
    rows: list[dict[str, Any]],
    target_id: int,
    flight_id: int | None,
) -> None:
    """Record that a suggested stop was not a stop: that flight is no longer
    suggested at this airfield to this pilot, in any of their passports."""
    candidate = _suggested(passport, participant, rows, target_id, flight_id)
    airfield_id = next(row["id"] for row in rows if row["target_id"] == target_id)
    db.session.add(
        PassportGpsStopDismissal(
            user_id=participant.user_id,
            airfield_id=airfield_id,
            flight_id=candidate["flight_id"],
        )
    )


def confirm(
    passport: Passport,
    participant: PassportParticipant,
    rows: list[dict[str, Any]],
    target_id: int,
    flight_id: int | None,
) -> None:
    """Record a suggested stop as the participant's confirmed GPS visit.
    Only a flight still suggested for this airfield can be confirmed."""
    candidate = _suggested(passport, participant, rows, target_id, flight_id)
    values = visit_values(
        passport,
        participant,
        {
            "visit_date": candidate["date"].isoformat(),
            "supporting_flight": str(candidate["flight_id"]),
        },
    )
    db.session.add(
        PassportVisit(
            passport_id=passport.id,
            participant_id=participant.id,
            target_id=target_id,
            author_user_id=participant.user_id,
            evidence_kind="confirmed_gps",
            **values,
        )
    )
