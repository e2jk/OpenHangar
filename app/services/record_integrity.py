"""A per-aircraft summary of how complete its logbook chain is.

The Data checks page lists what is still to review; this summary is what an
owner shows at a handoff or a sale: how far the log goes back, which flights
can't be checked against the counters, and every counter gap — the ones
dismissed on the Data checks page included, shown as acknowledged rather than
hidden, since a dismissal only says the gap was looked at, not that the hours
are accounted for. Read-only, from logged times and counters. No GPS track is read.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from models import (  # pyright: ignore[reportMissingImports]
    Aircraft,
    DataCheckDismissal,
    Flight,
    db,
)
from sqlalchemy import and_, func

from services.data_checks import (  # pyright: ignore[reportMissingImports]
    ENGINE_COUNTER,
    FLIGHT_COUNTER,
    Finding,
    record_findings,
)


@dataclass(frozen=True)
class CounterGap:
    """A flight whose counter doesn't start where the previous one ended."""

    flight_id: int
    flight_date: str
    kind: str  # FLIGHT_COUNTER or ENGINE_COUNTER
    previous_end: float
    start: float
    acknowledged: bool  # dismissed on the Data checks page

    @property
    def difference(self) -> float:
        """Positive: counter time with no flight logged; negative: the
        counter went back (time counted twice, or flights out of order)."""
        return round(self.start - self.previous_end, 1)


@dataclass(frozen=True)
class AirborneMismatch:
    flight_id: int
    flight_date: date
    counter_hours: float
    airborne_hours: float


def _airborne_mismatch(flight: Any) -> AirborneMismatch | None:
    start = flight.flight_time_counter_start
    end = flight.flight_time_counter_end
    takeoff = flight.takeoff_time
    landing = flight.landing_time
    if start is None or end is None or takeoff is None or landing is None:
        return None
    if takeoff == landing:
        return None

    airborne = datetime.combine(flight.date, landing) - datetime.combine(
        flight.date, takeoff
    )
    if airborne < timedelta():
        airborne += timedelta(days=1)
    counter_hours = end - start
    # Each reading is stored to a tenth of an hour. Allow one full tick for
    # the combined rounding of the readings before reporting a difference.
    if abs(int(counter_hours * 3600) - airborne.total_seconds()) <= 360:
        return None
    return AirborneMismatch(
        flight.id, flight.date, float(counter_hours), airborne.total_seconds() / 3600
    )


@dataclass(frozen=True)
class AircraftRecord:
    aircraft: Any
    flights: int
    first_date: date | None
    last_date: date | None
    without_counters: int  # flights with no counter reading at all
    gaps: list[CounterGap] = field(default_factory=list)
    overlaps: list[Finding] = field(default_factory=list)
    acknowledged_overlaps: set[tuple[int, str]] = field(default_factory=set)
    airborne_mismatches: list[AirborneMismatch] = field(default_factory=list)

    def _total(self, kind: str, forward: bool) -> float:
        return round(
            sum(
                abs(g.difference)
                for g in self.gaps
                if g.kind == kind and (g.difference > 0) == forward
            ),
            1,
        )

    def unlogged(self, kind: str) -> float:
        """Hours the counter advanced with no flight logged."""
        return self._total(kind, True)

    def backwards(self, kind: str) -> float:
        """Hours the counter went back between flights."""
        return self._total(kind, False)

    @property
    def acknowledged(self) -> int:
        return sum(g.acknowledged for g in self.gaps)

    @property
    def kinds(self) -> list[str]:
        """The counters that have gaps, flight counter first."""
        present = {g.kind for g in self.gaps}
        return [k for k in (FLIGHT_COUNTER, ENGINE_COUNTER) if k in present]


_NO_COUNTERS = and_(
    Flight.flight_time_counter_start.is_(None),
    Flight.flight_time_counter_end.is_(None),
    Flight.engine_time_counter_start.is_(None),
    Flight.engine_time_counter_end.is_(None),
)


def aircraft_record(aircraft: Any) -> AircraftRecord | None:
    """The aircraft's logbook summary, or None when nothing is logged."""
    flights, first, last, without = db.session.execute(
        db.select(
            func.count(Flight.id),
            func.min(Flight.date),
            func.max(Flight.date),
            func.count(Flight.id).filter(_NO_COUNTERS),
        ).where(Flight.aircraft_id == aircraft.id)
    ).one()
    if not flights:
        return None
    findings, overlaps, flight_rows = record_findings(aircraft.id)
    tracked = findings + overlaps
    dismissed: set[tuple[int, str]] = set()
    if tracked:
        dismissed = {
            (row.flight_id, row.key)
            for row in db.session.execute(
                db.select(DataCheckDismissal.flight_id, DataCheckDismissal.key).where(
                    DataCheckDismissal.flight_id.in_({f.flight_id for f in tracked})
                )
            )
        }
    gaps = [
        CounterGap(
            flight_id=f.flight_id,
            flight_date=f.flight_date,
            kind=f.kind,
            previous_end=float(f.gps),
            start=float(f.logged),
            acknowledged=(f.flight_id, f.key) in dismissed,
        )
        for f in sorted(findings, key=lambda f: (f.flight_date, f.flight_id))
    ]
    mismatches = [
        mismatch
        for flight in sorted(flight_rows, key=lambda row: (row.date, row.id))
        if (mismatch := _airborne_mismatch(flight)) is not None
    ]
    return AircraftRecord(
        aircraft, flights, first, last, without, gaps, overlaps, dismissed, mismatches
    )


def tenant_records(tenant_id: int) -> list[AircraftRecord]:
    """The summary of each of the tenant's aircraft with flights logged, by
    registration."""
    return [
        record
        for ac in Aircraft.query.filter_by(tenant_id=tenant_id).order_by(
            Aircraft.registration
        )
        if (record := aircraft_record(ac)) is not None
    ]
