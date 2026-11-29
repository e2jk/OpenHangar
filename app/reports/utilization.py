"""Backlog: annual utilization & insurance-renewal summary.

Pure calculation functions, kept independent of Flask routing so they can be
unit-tested deterministically (mirrors the style of expenses/cost_dashboard.py,
whose resolve_period() this module reuses directly).
"""

from datetime import date as _date
from datetime import timedelta
from typing import Any

from expenses.cost_dashboard import resolve_period  # pyright: ignore[reportMissingImports]
from models import Flight, Refuel, db  # pyright: ignore[reportMissingImports]
from sqlalchemy import union_all

DEFAULT_PERIOD_MONTHS = 12
PERIOD_OPTIONS = (3, 6, 12, 24, 0)  # months; 0 = all time

__all__ = [
    "DEFAULT_PERIOD_MONTHS",
    "PERIOD_OPTIONS",
    "compute_utilization_report",
    "engine_hours_flown",
    "flight_hours_flown",
    "flights_in_period",
    "fuel_added",
    "hours_total",
    "resolve_period",
]


def _flight_period(
    aircraft_id: int, period_start: _date | None, period_end: _date
) -> Any:
    query = Flight.query.filter(
        Flight.aircraft_id == aircraft_id, Flight.date <= period_end
    )
    if period_start is not None:
        query = query.filter(Flight.date >= period_start)
    return query


def flights_in_period(
    aircraft_id: int, period_start: _date | None, period_end: _date
) -> list[Flight]:
    return _flight_period(aircraft_id, period_start, period_end).all()  # type: ignore[no-any-return]


def hours_total(logged: Any, start: Any, end: Any) -> Any:
    """SQL sum preferring directly logged hours over the counter delta."""
    return db.func.sum(db.func.coalesce(logged, end - start))


def engine_hours_flown(
    aircraft_id: int, period_start: _date | None, period_end: _date
) -> float:
    """Sum of engine hours for flights within [period_start, period_end].

    Mirrors cost_dashboard.hours_flown()'s "prefer the directly-logged
    figure over the counter delta" rule, applied to engine_time instead of
    flight_time."""
    total = (
        _flight_period(aircraft_id, period_start, period_end)
        .with_entities(
            hours_total(
                Flight.engine_time,
                Flight.engine_time_counter_start,
                Flight.engine_time_counter_end,
            )
        )
        .scalar()
    )
    return float(total or 0)


def flight_hours_flown(
    aircraft_id: int, period_start: _date | None, period_end: _date
) -> float:
    """Sum of flight hours for flights within [period_start, period_end].

    Mirrors engine_hours_flown()'s "prefer the directly-logged figure over
    the counter delta" rule, applied to flight_time instead of engine_time.
    """
    total = (
        _flight_period(aircraft_id, period_start, period_end)
        .with_entities(
            hours_total(
                Flight.flight_time,
                Flight.flight_time_counter_start,
                Flight.flight_time_counter_end,
            )
        )
        .scalar()
    )
    return float(total or 0)


def fuel_added(
    aircraft_id: int, period_start: _date | None, period_end: _date
) -> dict[str, float]:
    """Total fuel added within [period_start, period_end], keyed by unit.

    Combines a flight's independent before/after top-ups with standalone
    Refuel records (not tied to any flight) — both are equally "fuel
    added" for a utilization report. Kept per-unit rather than converted,
    since a mix of L and gal entries has no unambiguous single total."""
    flights = _flight_period(aircraft_id, period_start, period_end)
    refuel_query = Refuel.query.filter(
        Refuel.aircraft_id == aircraft_id, Refuel.date <= period_end
    )
    if period_start is not None:
        refuel_query = refuel_query.filter(Refuel.date >= period_start)
    additions = union_all(
        flights.with_entities(
            Flight.fuel_added_before_unit.label("unit"),
            Flight.fuel_added_before_qty.label("quantity"),
        )
        .filter(Flight.fuel_added_before_qty.isnot(None))
        .statement,
        flights.with_entities(Flight.fuel_added_after_unit, Flight.fuel_added_after_qty)
        .filter(Flight.fuel_added_after_qty.isnot(None))
        .statement,
        refuel_query.with_entities(Refuel.unit, Refuel.quantity).statement,
    ).subquery()
    unit = db.func.coalesce(db.func.nullif(additions.c.unit, ""), "L")
    return {
        name: round(float(quantity), 1)
        for name, quantity in db.session.execute(
            db.select(unit, db.func.sum(additions.c.quantity))
            .group_by(unit)
            .order_by(unit)
        ).all()
    }


def _period_stats(
    aircraft_id: int, period_start: _date | None, period_end: _date
) -> dict[str, Any]:
    flight_count, flight_hours, engine_hours, landings, oil = (
        _flight_period(aircraft_id, period_start, period_end)
        .with_entities(
            db.func.count(Flight.id),
            hours_total(
                Flight.flight_time,
                Flight.flight_time_counter_start,
                Flight.flight_time_counter_end,
            ),
            hours_total(
                Flight.engine_time,
                Flight.engine_time_counter_start,
                Flight.engine_time_counter_end,
            ),
            db.func.sum(Flight.landing_count),
            db.func.sum(
                db.func.coalesce(Flight.oil_added_before_l, 0)
                + db.func.coalesce(Flight.oil_added_after_l, 0)
            ),
        )
        .one()
    )
    return {
        "period_start": period_start,
        "period_end": period_end,
        "flight_count": flight_count,
        "flight_hours": round(float(flight_hours or 0), 1),
        "engine_hours": round(float(engine_hours or 0), 1),
        "landings": int(landings or 0),
        "fuel_added": fuel_added(aircraft_id, period_start, period_end),
        "oil_added_l": round(float(oil or 0), 2),
    }


def compute_utilization_report(
    aircraft_id: int, period_start: _date | None, period_end: _date
) -> dict[str, Any]:
    """Utilization for [period_start, period_end], plus the immediately
    preceding period of the same length for comparison — insurers commonly
    ask for both hours flown in the past policy year and expected hours
    for the next; the prior-period figure is the honest baseline for that
    without inventing a forecast."""
    current = _period_stats(aircraft_id, period_start, period_end)

    previous = None
    if period_start is not None:
        length_days = (period_end - period_start).days
        prev_end = period_start - timedelta(days=1)
        prev_start = prev_end - timedelta(days=length_days)
        previous = _period_stats(aircraft_id, prev_start, prev_end)

    return {
        "period_start": period_start,
        "period_end": period_end,
        "current": current,
        "previous": previous,
    }
