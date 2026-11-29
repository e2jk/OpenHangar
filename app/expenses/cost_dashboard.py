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
    logged without a Hobbs reading, e.g. GPS/logbook imports). Summed in
    SQL (reports.utilization)."""
    # Imported here: reports.utilization imports resolve_period from this module.
    from reports.utilization import flight_hours_flown

    return flight_hours_flown(aircraft_id, period_start, period_end)


def oil_added(aircraft_id: int, period_start: _date | None, period_end: _date) -> float:
    """Sum of oil top-ups (L) logged on flights within [period_start, period_end],
    combining independent before-flight and after-flight top-ups."""
    query = db.session.query(
        db.func.sum(
            db.func.coalesce(Flight.oil_added_before_l, 0)
            + db.func.coalesce(Flight.oil_added_after_l, 0)
        )
    ).filter(Flight.aircraft_id == aircraft_id, Flight.date <= period_end)
    if period_start is not None:
        query = query.filter(Flight.date >= period_start)
    return round(float(query.scalar() or 0), 2)


def _has_coverage() -> Any:
    return db.and_(Expense.coverage_start.isnot(None), Expense.coverage_end.isnot(None))


def _sql_in_period(period_start: _date | None, period_end: _date) -> Any:
    """The expense (or, when it has one, its coverage span) overlaps
    [period_start, period_end]."""
    covered = [_has_coverage(), Expense.coverage_start <= period_end]
    dated = [db.not_(_has_coverage()), Expense.date <= period_end]
    if period_start is not None:
        covered.append(Expense.coverage_end >= period_start)
        dated.append(Expense.date >= period_start)
    return db.or_(db.and_(*covered), db.and_(*dated))


def _sql_counts_in_full(period_start: _date | None, period_end: _date) -> Any:
    """Expenses whose whole amount belongs to the period (no coverage span,
    an empty/inverted span, or a span inside the period): _prorated_amount
    returns their amount unchanged, so SQL can sum them."""
    inside = [Expense.coverage_end <= period_end]
    if period_start is not None:
        inside.append(Expense.coverage_start >= period_start)
    return db.or_(
        db.not_(_has_coverage()),
        Expense.coverage_end < Expense.coverage_start,
        db.and_(*inside),
    )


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

    # Totals are summed in SQL. Only expenses whose coverage span crosses a
    # period boundary are loaded, to be pro-rated row by row as before (#679).
    in_period = db.and_(
        Expense.aircraft_id == aircraft.id, _sql_in_period(period_start, period_end)
    )
    currencies = {
        c
        for (c,) in db.session.query(Expense.currency)
        .filter(Expense.aircraft_id == aircraft.id)
        .distinct()
    }
    cost_currencies = {
        c
        for (c,) in db.session.query(Expense.currency)
        .filter(in_period, Expense.is_flight_expense.is_(False))
        .distinct()
    }
    if aircraft.reserve_hourly_rate is not None or not currencies:
        currencies.add(RATE_CURRENCY)
    if currency not in currencies:
        currency = RATE_CURRENCY if RATE_CURRENCY in currencies else min(currencies)

    selected = db.and_(in_period, Expense.currency == currency)
    # (is per-flight, category, type) -> amount summed in full
    totals: dict[tuple[bool, str, str], float] = {}
    full = db.and_(selected, _sql_counts_in_full(period_start, period_end))
    for per_flight, category, kind, amount in (
        db.session.query(
            Expense.is_flight_expense,
            Expense.expense_category,
            Expense.expense_type,
            db.func.sum(Expense.amount),
        )
        .filter(full)
        .group_by(
            Expense.is_flight_expense, Expense.expense_category, Expense.expense_type
        )
    ):
        totals[(bool(per_flight), category, kind)] = float(amount or 0)
    # Per-flight expenses are reported in full (never pro-rated), so their
    # boundary-crossing rows add their whole amount too.
    per_flight_partial = (
        db.session.query(db.func.sum(Expense.amount))
        .filter(
            selected,
            Expense.is_flight_expense.is_(True),
            db.not_(_sql_counts_in_full(period_start, period_end)),
        )
        .scalar()
    )
    partial = Expense.query.filter(
        selected,
        Expense.is_flight_expense.is_(False),
        db.not_(_sql_counts_in_full(period_start, period_end)),
    ).all()

    def _counted_sum(fixed: bool | None, kind: str | None = None) -> float:
        """Non-flight expenses: FIXED only (fixed=True), all but FIXED
        (fixed=False), optionally of one type; full rows + pro-rated rows."""
        total = sum(
            v
            for (per_flight, category, t), v in totals.items()
            if not per_flight
            and (category == ExpenseCategory.FIXED) == fixed
            and (kind is None or t == kind)
        )
        total += sum(
            _prorated_amount(e, period_start, period_end)
            for e in partial
            if (e.expense_category == ExpenseCategory.FIXED) == fixed
            and (kind is None or e.expense_type == kind)
        )
        return round(total, 2)

    fixed_total = _counted_sum(True)
    operating_total = _counted_sum(False)
    fuel_total = _counted_sum(False, ExpenseType.FUEL)
    maintenance_total = _counted_sum(False, ExpenseType.PARTS)
    excluded_per_flight_total = round(
        sum(v for (per_flight, _c, _t), v in totals.items() if per_flight)
        + float(per_flight_partial or 0),
        2,
    )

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
