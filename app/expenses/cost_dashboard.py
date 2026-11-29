"""Phase 36: aircraft operating cost dashboard.

Pure calculation functions, kept independent of Flask routing so they can be
unit-tested deterministically (mirrors the style of app/pilots/currency.py).
"""

from datetime import date as _date
from datetime import timedelta
from typing import Any

from models import Aircraft, Expense, ExpenseCategory, ExpenseType, Flight, db

DEFAULT_PERIOD_MONTHS = 12
RATE_CURRENCY = "EUR"  # Booking rates and overhaul reserves are recorded in EUR.
PERIOD_OPTIONS = (3, 6, 12, 24, 0)  # 0 = all time


def resolve_period(period_months: int, today: _date) -> tuple[_date | None, _date]:
    """Return (period_start, period_end) for a given period-in-months selector.

    period_months <= 0 means "all time" (period_start is None). Otherwise the
    window is `round(period_months * 365 / 12)` days ending today, so the
    default 12-month option is exactly a rolling 365-day window.
    """
    period_end = today
    if period_months <= 0:
        return None, period_end
    days = round(period_months * 365 / 12)
    return period_end - timedelta(days=days), period_end


def hours_flown(
    aircraft_id: int, period_start: _date | None, period_end: _date
) -> float:
    """Sum of flight hours for flights within [period_start, period_end].

    Prefers each flight's directly-logged flight_time over the counter
    delta, matching how duration is resolved everywhere else a Flight's
    hours are shown (a counters-only sum would silently exclude flights
    logged without a Hobbs reading, e.g. GPS/logbook imports)."""
    query = Flight.query.filter(
        Flight.aircraft_id == aircraft_id,
        Flight.date <= period_end,
    )
    if period_start is not None:
        query = query.filter(Flight.date >= period_start)
    flights = query.all()
    return sum(
        float(f.flight_time)
        if f.flight_time is not None
        else float(f.flight_time_counter_end) - float(f.flight_time_counter_start)
        for f in flights
        if f.flight_time is not None
        or (
            f.flight_time_counter_end is not None
            and f.flight_time_counter_start is not None
        )
    )


def oil_added(aircraft_id: int, period_start: _date | None, period_end: _date) -> float:
    """Sum of oil top-ups (L) logged on flights within [period_start, period_end],
    combining independent before-flight and after-flight top-ups."""
    query = Flight.query.filter(
        Flight.aircraft_id == aircraft_id,
        Flight.date <= period_end,
        db.or_(
            Flight.oil_added_before_l.isnot(None), Flight.oil_added_after_l.isnot(None)
        ),
    )
    if period_start is not None:
        query = query.filter(Flight.date >= period_start)
    total = sum(
        (float(f.oil_added_before_l) if f.oil_added_before_l is not None else 0.0)
        + (float(f.oil_added_after_l) if f.oil_added_after_l is not None else 0.0)
        for f in query.all()
    )
    return round(total, 2)


def _in_period(expense: Expense, period_start: _date | None, period_end: _date) -> bool:
    """True if the expense (or its coverage span) overlaps [period_start, period_end]."""
    if expense.coverage_start and expense.coverage_end:
        if expense.coverage_start > period_end:
            return False
        return not (period_start is not None and expense.coverage_end < period_start)
    if expense.date > period_end:
        return False
    return not (period_start is not None and expense.date < period_start)


def _prorated_amount(
    expense: Expense, period_start: _date | None, period_end: _date
) -> float:
    """Amount attributable to the report period, pro-rated by coverage-span overlap."""
    amount = float(expense.amount)
    coverage_start: _date | None = expense.coverage_start
    coverage_end: _date | None = expense.coverage_end
    if coverage_start is None or coverage_end is None:
        return amount

    coverage_days = (coverage_end - coverage_start).days + 1
    if coverage_days <= 0:
        return amount

    overlap_start = (
        coverage_start if period_start is None else max(coverage_start, period_start)
    )
    overlap_end = min(coverage_end, period_end)
    overlap_days = (overlap_end - overlap_start).days + 1
    if overlap_days <= 0:
        return 0.0
    return round(amount * overlap_days / coverage_days, 2)


def compute_cost_dashboard(
    aircraft: Aircraft,
    period_months: int,
    today: _date | None = None,
    *,
    currency: str | None = None,
) -> dict[str, Any]:
    """Compute the fixed/operating/reserve cost breakdown for one aircraft."""
    if today is None:
        today = _date.today()
    period_start, period_end = resolve_period(period_months, today)

    all_expenses = Expense.query.filter_by(aircraft_id=aircraft.id).all()
    in_period = [e for e in all_expenses if _in_period(e, period_start, period_end)]

    cost_currencies = {e.currency for e in in_period if not e.is_flight_expense}
    currencies = {e.currency for e in all_expenses}
    if aircraft.reserve_hourly_rate is not None or not currencies:
        currencies.add(RATE_CURRENCY)
    if currency not in currencies:
        currency = RATE_CURRENCY if RATE_CURRENCY in currencies else min(currencies)

    selected = [e for e in in_period if e.currency == currency]
    per_flight = [e for e in selected if e.is_flight_expense]
    counted = [e for e in selected if not e.is_flight_expense]

    fixed_total = round(
        sum(
            _prorated_amount(e, period_start, period_end)
            for e in counted
            if e.expense_category == ExpenseCategory.FIXED
        ),
        2,
    )
    operating = [e for e in counted if e.expense_category != ExpenseCategory.FIXED]
    operating_total = round(
        sum(_prorated_amount(e, period_start, period_end) for e in operating), 2
    )
    fuel_total = round(
        sum(
            _prorated_amount(e, period_start, period_end)
            for e in operating
            if e.expense_type == ExpenseType.FUEL
        ),
        2,
    )
    maintenance_total = round(
        sum(
            _prorated_amount(e, period_start, period_end)
            for e in operating
            if e.expense_type == ExpenseType.PARTS
        ),
        2,
    )
    excluded_per_flight_total = round(sum(float(e.amount) for e in per_flight), 2)

    hours = hours_flown(aircraft.id, period_start, period_end)

    oil_total_l = oil_added(aircraft.id, period_start, period_end)
    oil_per_hour = (
        round(oil_total_l / hours, 2) if hours > 0 and oil_total_l > 0 else None
    )
    oil_warning = (
        aircraft.oil_warning_lph is not None
        and oil_per_hour is not None
        and oil_per_hour > float(aircraft.oil_warning_lph)
    )

    reserve_rate = (
        float(aircraft.reserve_hourly_rate)
        if currency == RATE_CURRENCY and aircraft.reserve_hourly_rate is not None
        else None
    )
    reserve_total = round(reserve_rate * hours, 2) if reserve_rate is not None else 0.0
    wet_total = round(fixed_total + operating_total + reserve_total, 2)

    def _per_hour(total: float) -> float | None:
        return round(total / hours, 2) if hours > 0 else None

    return {
        "currency": currency,
        "currencies": sorted(currencies),
        "cost_currencies": cost_currencies,
        "period_start": period_start,
        "period_end": period_end,
        "hours_flown": hours,
        "fixed_total": fixed_total,
        "fixed_per_hour": _per_hour(fixed_total),
        "operating_total": operating_total,
        "operating_per_hour": _per_hour(operating_total),
        "fuel_total": fuel_total,
        "fuel_per_hour": _per_hour(fuel_total),
        "maintenance_total": maintenance_total,
        "maintenance_per_hour": _per_hour(maintenance_total),
        "reserve_per_hour": reserve_rate,
        "reserve_total": reserve_total,
        "wet_total": wet_total,
        "wet_per_hour": _per_hour(wet_total),
        "excluded_per_flight_total": excluded_per_flight_total,
        "oil_total_l": oil_total_l,
        "oil_per_hour": oil_per_hour,
        "oil_warning": oil_warning,
    }
