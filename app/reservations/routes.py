"""
Reservations blueprint — aircraft booking calendar, create/edit/cancel,
owner approval workflow, and per-aircraft booking settings.
"""

import calendar
from datetime import UTC, datetime, time, timedelta
from datetime import date as _date
from decimal import Decimal, InvalidOperation
from typing import Any, cast
from urllib.parse import urlparse

from expenses.cost_dashboard import (  # pyright: ignore[reportMissingImports]
    DEFAULT_PERIOD_MONTHS,
    RATE_CURRENCY,
    compute_cost_dashboard,
)
from flask import (  # pyright: ignore[reportMissingImports]
    Blueprint,
    abort,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_babel import gettext as _  # pyright: ignore[reportMissingImports]
from flask_babel import ngettext  # pyright: ignore[reportMissingImports]
from models import (  # pyright: ignore[reportMissingImports]
    Aircraft,
    AircraftBookingSettings,
    DispatchRecord,
    MaintenanceDowntime,
    RateBasis,
    RateType,
    RentalCharge,
    RentalChargeStatus,
    Reservation,
    ReservationStatus,
    Role,
    TenantUser,
    db,
)
from services.hangar_time import booking_time, hangar_local, hangar_today, hangar_zone
from services.recurring_expense_service import (  # pyright: ignore[reportMissingImports]
    add_months,
)
from sqlalchemy import CursorResult, update  # pyright: ignore[reportMissingImports]
from utils import (  # pyright: ignore[reportMissingImports]
    calendar_month,
    calendar_year,
    current_membership,
    login_required,
    months_back,
    require_role,
    user_can_access_aircraft,
)

reservations_bp = Blueprint("reservations", __name__)

_OWNER_ROLES = (Role.ADMIN, Role.OWNER)
_BOOKING_ROLES = (Role.ADMIN, Role.OWNER, Role.PILOT)
_DOWNTIME_ROLES = (Role.ADMIN, Role.OWNER, Role.MAINTENANCE)

# How far the manually-set booking rate may drift from the computed cost
# dashboard's wet rate before the owner is nudged to review it.
RATE_DIVERGENCE_WARN_PCT = 0.10


def _booking_number(
    raw: str, precision: int, scale: int, *, signed: bool = False
) -> Decimal:
    """Validate before rounding; bound values to the destination NUMERIC column."""
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError from exc
    limit = Decimal(10) ** (precision - scale) - Decimal(10) ** -scale
    if not value.is_finite() or value.copy_abs() > limit or (not signed and value < 0):
        raise ValueError
    return value.quantize(Decimal(10) ** -scale)


def _safe_next(next_url: str, fallback: str) -> str:
    """Return next_url only when it is a safe relative path, otherwise fallback."""
    next_url = next_url.replace("\\", "")
    try:
        parsed = urlparse(next_url)
    except ValueError:
        # e.g. "//[" — urlparse rejects malformed IPv6-bracket syntax.
        return fallback
    if (
        next_url
        and not parsed.scheme
        and not parsed.netloc
        and next_url.startswith("/")
        # "//host" and "///host" are read by browsers as another site.
        and not next_url.startswith("//")
    ):
        return next_url
    return fallback


# ── Helpers ───────────────────────────────────────────────────────────────────


def _tenant_id() -> int:
    tu = current_membership()
    if not tu:
        # Unreachable: require_role refuses a user without a membership first (every caller).
        abort(403)  # pragma: no cover
    return tu.tenant_id


def _get_aircraft_or_404(aircraft_id: int, *, for_update: bool = False) -> Aircraft:
    ac = db.session.get(Aircraft, aircraft_id)
    if (
        not ac
        or ac.tenant_id != _tenant_id()
        or not user_can_access_aircraft(aircraft_id)
    ):
        abort(404)
    if for_update:
        # All booking/downtime/dispatch writers lock the same stable row before
        # reading state, including when no conflicting booking/dispatch exists.
        # READ COMMITTED then sees the preceding writer's committed state. Refresh
        # the identity map too: the URL converter may already have loaded aircraft.
        ac = (
            Aircraft.query.filter_by(id=aircraft_id)
            .populate_existing()
            .with_for_update()
            .one()
        )
    return ac


def _get_reservation_or_404(ac: Aircraft, res_id: int) -> Reservation:
    r = db.session.get(Reservation, res_id, populate_existing=True)
    if not r or r.aircraft_id != ac.id:
        abort(404)
    return r


def _has_conflict(
    aircraft_id: int,
    start_dt: datetime,
    end_dt: datetime,
    exclude_id: int | None = None,
) -> bool:
    """Return True if any confirmed reservation or maintenance downtime
    overlaps [start_dt, end_dt)."""
    q = Reservation.query.filter(
        Reservation.aircraft_id == aircraft_id,
        Reservation.status == ReservationStatus.CONFIRMED,
        Reservation.start_dt < end_dt,
        Reservation.end_dt > start_dt,
    )
    if exclude_id is not None:
        q = q.filter(Reservation.id != exclude_id)
    if q.first() is not None:
        return True
    dq = MaintenanceDowntime.query.filter(
        MaintenanceDowntime.aircraft_id == aircraft_id,
        MaintenanceDowntime.start_dt < end_dt,
        MaintenanceDowntime.end_dt > start_dt,
    )
    return dq.first() is not None


# Bookings and downtimes must start and end within this many years of today.
# Anything further out is a typo (or 9999-12-31), and the calendars would
# otherwise have to step through every day of it.
_DATE_REACH_YEARS = 10


def _out_of_reach(*moments: datetime | None) -> bool:
    """True when one of the given moments lies further than
    _DATE_REACH_YEARS from now (missing ones are checked elsewhere)."""
    reach = timedelta(days=366 * _DATE_REACH_YEARS)
    now = datetime.now(UTC)
    return any(m is not None and abs(m - now) > reach for m in moments)


def _days_in_month(
    start: datetime, end: datetime, month_start: datetime, month_end: datetime
) -> list[_date]:
    """Local days touched by a booking, clipped to one displayed month."""
    first = max(hangar_local(start).date(), month_start.date())
    local_end = hangar_local(end)
    last = min(
        local_end.date() - timedelta(days=local_end.time() == time.min),
        month_end.date() - timedelta(days=1),
    )
    return [first + timedelta(days=n) for n in range((last - first).days + 1)]


def _date_reach_error() -> str:
    return str(
        ngettext(
            "Dates must be within one year of today.",
            "Dates must be within %(n)s years of today.",
            _DATE_REACH_YEARS,
            n=_DATE_REACH_YEARS,
        )
    )


def _computed_rate(ac: Aircraft) -> float | None:
    """The cost dashboard's wet rate for this aircraft, or None with no history yet."""
    dashboard = compute_cost_dashboard(
        ac, DEFAULT_PERIOD_MONTHS, currency=RATE_CURRENCY
    )
    # A partial EUR rate would understate costs when expenses use another currency.
    if dashboard["cost_currencies"] - {RATE_CURRENCY}:
        return None
    return dashboard["wet_per_hour"]


def _effective_rate(
    ac: Aircraft, settings: AircraftBookingSettings | None
) -> tuple[float | None, str | None]:
    """Return (rate, source): the manually-set rate wins when configured;
    otherwise fall back to the computed cost dashboard rate, if available."""
    if settings and settings.hourly_rate is not None:
        return float(settings.hourly_rate), "manual"
    computed = _computed_rate(ac)
    if computed is not None:
        return computed, "computed"
    return None, None


def _rate_terms_label(settings: AircraftBookingSettings | None) -> str:
    """e.g. 'Wet (Engine time)' — falls back to the column defaults when no
    settings row exists yet, matching AircraftBookingSettings' own defaults.

    Labels are literal _() calls, not a RateType.LABELS[...] dict lookup —
    pybabel's static extractor cannot see a translatable string reached
    through a dynamic key, so a dict-lookup version would silently never
    get translated in any locale.
    """
    rate_type = settings.rate_type if settings else RateType.WET
    rate_basis = settings.rate_basis if settings else RateBasis.ENGINE_TIME
    type_label = _("Wet") if rate_type == RateType.WET else _("Dry")
    basis_label = (
        _("Engine time") if rate_basis == RateBasis.ENGINE_TIME else _("Flight time")
    )
    return f"{type_label} ({basis_label})"


def _is_owner_role(user_id: int, tenant_id: int) -> bool:
    tu = db.session.get(TenantUser, (user_id, tenant_id))
    return tu is not None and tu.role in _OWNER_ROLES


def _rental_authorization_policy(tenant_id: int) -> str:
    from models import TenantProfile  # pyright: ignore[reportMissingImports]

    profile = TenantProfile.query.filter_by(tenant_id=tenant_id).first()
    return profile.rental_authorization_policy if profile else "warn"


def _grounded_reservation_policy(tenant_id: int) -> str:
    from models import TenantProfile  # pyright: ignore[reportMissingImports]

    profile = TenantProfile.query.filter_by(tenant_id=tenant_id).first()
    return profile.grounded_reservation_policy if profile else "warn"


def _has_open_grounding_snag(ac: Aircraft) -> bool:
    return any(s.is_grounding and s.is_open for s in ac.snags)


def _renter_authorization_ok(aircraft_id: int, pilot_user_id: int) -> bool:
    from models import RenterAuthorization  # pyright: ignore[reportMissingImports]

    return RenterAuthorization.valid_for(pilot_user_id, aircraft_id) is not None


def _rate_divergence_warning(
    ac: Aircraft, settings: AircraftBookingSettings | None
) -> str | None:
    """Warn when the manual rate has drifted from the computed cost-basis rate."""
    if not settings or settings.hourly_rate is None:
        return None
    computed = _computed_rate(ac)
    if computed is None or computed == 0:
        return None
    manual = float(settings.hourly_rate)
    pct_diff = abs(manual - computed) / computed
    if pct_diff <= RATE_DIVERGENCE_WARN_PCT:
        return None
    return str(
        _(
            "Your manual rate (%(manual)s EUR/h) differs from the computed "
            "cost-dashboard rate (%(computed)s EUR/h) by more than %(pct)s%% — "
            "consider reviewing it.",
            manual=f"{manual:.2f}",
            computed=f"{computed:.2f}",
            pct=int(RATE_DIVERGENCE_WARN_PCT * 100),
        )
    )


def _chargeable_days(start_dt: datetime, end_dt: datetime) -> int:
    """Number of distinct calendar dates touched by the half-open interval
    [start_dt, end_dt) (in the hangar time zone).

    A booking ending exactly at midnight does not touch that calendar date
    (the interval is half-open), so e.g. 23:00 day1 → 00:00 day2 touches
    only day1, while 23:00 day1 → 00:01 day2 touches both.
    """
    end = hangar_local(end_dt)
    last_day = end.date() - timedelta(days=end.time() == time.min)
    return (last_day - hangar_local(start_dt).date()).days + 1


def _estimated_hours(
    start_dt: datetime, end_dt: datetime, settings: AircraftBookingSettings | None
) -> float:
    """Wall-clock duration, floored at chargeable_days × min_hours_per_day
    when that per-aircraft minimum is configured (standard multi-day rental
    practice: a booking spanning N calendar days bills at least N days'
    worth of minimum hours, even if the wall-clock duration is shorter)."""
    wall_clock_hours = (end_dt - start_dt).total_seconds() / 3600
    if settings and settings.min_hours_per_day:
        floor_hours = _chargeable_days(start_dt, end_dt) * float(
            settings.min_hours_per_day
        )
        return max(wall_clock_hours, floor_hours)
    return wall_clock_hours


def _compute_cost(
    start_dt: datetime,
    end_dt: datetime,
    settings: AircraftBookingSettings | None,
    ac: Aircraft,
) -> tuple[float | None, float | None]:
    """Return (hourly_rate, estimated_cost) or (None, None) if no rate available."""
    rate, _source = _effective_rate(ac, settings)
    if rate is None:
        return None, None
    hours = _estimated_hours(start_dt, end_dt, settings)
    return rate, round(rate * hours, 2)


def _build_calendar_grid(year: int, month: int):
    """Return a list of weeks; each week is a list of date objects (Mon–Sun).
    Days outside the month are included to complete the grid."""
    cal = calendar.Calendar(firstweekday=0)  # Monday first
    return cal.monthdatescalendar(year, month)


# ── Fleet reservations overview (admin/owner) ─────────────────────────────────


# How far back the fleet overview shows past reservations by default.
_FLEET_HISTORY_DAYS = 90


def _overlapping_reservation_ids(reservations: list[Any]) -> set[int]:
    """Ids of reservations overlapping another one on the same aircraft.

    Sorted by start, each booking is compared only with the following ones
    that start before it ends — the same pairs as comparing every pair
    (touching bookings, end == next start, do not overlap), without the
    quadratic work over an aircraft's whole history.
    """
    overlapping: set[int] = set()
    by_aircraft: dict[int, list[Any]] = {}
    for r in reservations:
        by_aircraft.setdefault(r.aircraft_id, []).append(r)
    for group in by_aircraft.values():
        group.sort(key=lambda r: (r.start_dt, r.end_dt))
        for i, first in enumerate(group):
            for later in group[i + 1 :]:
                if later.start_dt >= first.end_dt:
                    break
                overlapping.update((first.id, later.id))
    return overlapping


def _past_reservations_without_flight(past: list[Any]) -> set[int]:
    """Ids of past reservations with no flight logged on that aircraft during
    them (by date) — one query for all of them, not one per reservation."""
    from bisect import bisect_left

    from models import Flight  # pyright: ignore[reportMissingImports]

    if not past:
        return set()
    rows = (
        db.session.query(Flight.aircraft_id, Flight.date)
        .filter(
            Flight.aircraft_id.in_({r.aircraft_id for r in past}),
            Flight.date >= hangar_local(min(r.start_dt for r in past)).date(),
            Flight.date <= hangar_local(max(r.end_dt for r in past)).date(),
        )
        .distinct()
        .all()
    )
    dates: dict[int, list[_date]] = {}
    for aircraft_id, day in rows:
        dates.setdefault(aircraft_id, []).append(day)
    for days in dates.values():
        days.sort()
    missing: set[int] = set()
    for r in past:
        days = dates.get(r.aircraft_id, [])
        i = bisect_left(days, hangar_local(r.start_dt).date())
        if i == len(days) or days[i] > hangar_local(r.end_dt).date():
            missing.add(r.id)
    return missing


@reservations_bp.route("/reservations/fleet/")
@login_required
@require_role(*_OWNER_ROLES)
def fleet_reservations():
    tu = current_membership()
    if not tu:
        # Unreachable: require_role refuses a user without a membership first.
        abort(403)  # pragma: no cover

    role = tu.role
    from utils import accessible_aircraft  # pyright: ignore[reportMissingImports]

    aircraft_qs = accessible_aircraft(tu.tenant_id)
    if role == Role.OWNER:
        # Owners only see planes they explicitly have access to
        from models import (  # pyright: ignore[reportMissingImports]
            UserAircraftAccess,
            UserAllAircraftAccess,
        )

        all_access = UserAllAircraftAccess.query.filter_by(user_id=tu.user_id).first()
        if not all_access:
            owned_ids = [
                r.aircraft_id
                for r in UserAircraftAccess.query.filter_by(user_id=tu.user_id).all()
            ]
            aircraft_qs = aircraft_qs.filter(Aircraft.id.in_(owned_ids))

    aircraft_list = aircraft_qs.order_by(Aircraft.registration).all()
    aircraft_ids = [a.id for a in aircraft_list]

    now = datetime.now(UTC)
    expired_cutoff = now - timedelta(days=60)
    # History is bounded by default: the overview is about what is coming and
    # what just happened, and an old fleet's lifetime of bookings would
    # otherwise be loaded and compared on every visit. ?history=all shows it.
    show_all_history = request.args.get("history") == "all"
    history_cutoff = now - timedelta(days=_FLEET_HISTORY_DAYS)

    filters = [
        Reservation.aircraft_id.in_(aircraft_ids),
        # Exclude expired-pending older than 60 days — they're just noise
        db.or_(
            Reservation.status != ReservationStatus.PENDING,
            Reservation.start_dt >= expired_cutoff,
        ),
    ]
    if not show_all_history:
        filters.append(Reservation.end_dt >= history_cutoff)
    reservations = (
        Reservation.query.filter(*filters).order_by(Reservation.start_dt).all()
        if aircraft_ids
        else []
    )
    older_count = (
        Reservation.query.filter(
            Reservation.aircraft_id.in_(aircraft_ids),
            Reservation.end_dt < history_cutoff,
            Reservation.status != ReservationStatus.PENDING,
        ).count()
        if aircraft_ids and not show_all_history
        else 0
    )

    # SQLite returns naive datetimes even for DateTime(timezone=True) columns;
    # PostgreSQL returns timezone-aware.  Normalize `now` to match so that
    # Python comparisons and Jinja2 template filters stay compatible with both.
    if reservations and reservations[0].start_dt.tzinfo is None:
        now = now.replace(tzinfo=None)

    confirmed = [r for r in reservations if r.status == ReservationStatus.CONFIRMED]
    overlapping_ids = _overlapping_reservation_ids(confirmed)
    missing_flight_ids = _past_reservations_without_flight(
        [r for r in confirmed if r.end_dt <= now]
    )

    aircraft_map = {a.id: a for a in aircraft_list}

    return render_template(
        "reservations/fleet.html",
        reservations=reservations,
        aircraft_map=aircraft_map,
        overlapping_ids=overlapping_ids,
        missing_flight_ids=missing_flight_ids,
        now=now,
        ReservationStatus=ReservationStatus,
        show_all_history=show_all_history,
        history_days=_FLEET_HISTORY_DAYS,
        older_count=older_count,
    )


# ── Calendar view ─────────────────────────────────────────────────────────────


@reservations_bp.route("/aircraft/<aircraft_ref:aircraft_id>/reservations/")
@login_required
def calendar_view(aircraft_id: int):
    ac = _get_aircraft_or_404(aircraft_id)
    today = hangar_today()

    year = request.args.get("year", today.year, type=calendar_year)
    month = request.args.get("month", today.month, type=calendar_month)

    # Clamp to valid range
    if month < 1:
        year -= 1
        month = 12
    if month > 12:
        year += 1
        month = 1

    zone = hangar_zone()
    month_start = datetime(year, month, 1, tzinfo=zone)
    last_day = calendar.monthrange(year, month)[1]
    month_end = datetime(year, month, last_day, tzinfo=zone) + timedelta(days=1)
    storage_start = month_start.astimezone(UTC)
    storage_end = month_end.astimezone(UTC)

    reservations = (
        Reservation.query.filter(
            Reservation.aircraft_id == ac.id,
            Reservation.start_dt < storage_end,
            Reservation.end_dt > storage_start,
        )
        .order_by(Reservation.start_dt)
        .all()
    )

    downtimes = (
        MaintenanceDowntime.query.filter(
            MaintenanceDowntime.aircraft_id == ac.id,
            MaintenanceDowntime.start_dt < storage_end,
            MaintenanceDowntime.end_dt > storage_start,
        )
        .order_by(MaintenanceDowntime.start_dt)
        .all()
    )

    # Build a dict day → list of reservations for fast template lookup
    from collections import defaultdict

    day_reservations: dict = defaultdict(list)
    for r in reservations:
        # A reservation may span multiple days — add it to each shown day it touches
        for day in _days_in_month(r.start_dt, r.end_dt, month_start, month_end):
            day_reservations[day].append(r)

    day_downtimes: dict = defaultdict(list)
    for d in downtimes:
        for day in _days_in_month(d.start_dt, d.end_dt, month_start, month_end):
            day_downtimes[day].append(d)

    # Prev / next month navigation
    prev_month = month - 1 or 12
    prev_year = year - 1 if month == 1 else year
    next_month = month % 12 + 1
    next_year = year + 1 if month == 12 else year

    weeks = _build_calendar_grid(year, month)

    return render_template(
        "reservations/calendar.html",
        aircraft=ac,
        weeks=weeks,
        day_reservations=day_reservations,
        day_downtimes=day_downtimes,
        all_downtimes=downtimes,
        year=year,
        month=month,
        month_name=datetime(year, month, 1).strftime("%B %Y"),
        today=today,
        prev_year=prev_year,
        prev_month=prev_month,
        next_year=next_year,
        next_month=next_month,
        ReservationStatus=ReservationStatus,
    )


# ── Maintenance downtime (Phase 37f) ──────────────────────────────────────────


def _get_downtime_or_404(ac: Aircraft, downtime_id: int) -> MaintenanceDowntime:
    d = db.session.get(MaintenanceDowntime, downtime_id, populate_existing=True)
    if not d or d.aircraft_id != ac.id:
        abort(404)
    return d


def _save_downtime(ac: Aircraft, d: MaintenanceDowntime | None):
    start_raw = request.form.get("start_dt", "").strip()
    end_raw = request.form.get("end_dt", "").strip()
    reason = request.form.get("reason", "").strip() or None
    start_dt = booking_time(start_raw, d.start_dt if d else None)
    end_dt = booking_time(end_raw, d.end_dt if d else None)

    errors = []
    if not start_dt:
        errors.append(
            _("Start date/time is required.")
            if not start_raw
            else _("Enter a valid local date and time outside the clock-change period.")
        )
    if not end_dt:
        errors.append(
            _("End date/time is required.")
            if not end_raw
            else _("Enter a valid local date and time outside the clock-change period.")
        )
    if start_dt and end_dt and end_dt <= start_dt:
        errors.append(_("End must be after start."))
    if _out_of_reach(start_dt, end_dt):
        errors.append(_date_reach_error())

    if errors:
        for msg in errors:
            flash(msg, "danger")
        return render_template(
            "reservations/downtime_form.html", aircraft=ac, downtime=d, conflicts=[]
        )

    assert start_dt is not None and end_dt is not None
    conflicting = (
        Reservation.query.filter(
            Reservation.aircraft_id == ac.id,
            Reservation.status == ReservationStatus.CONFIRMED,
            Reservation.start_dt < end_dt,
            Reservation.end_dt > start_dt,
        )
        .order_by(Reservation.start_dt)
        .all()
    )
    if conflicting and not request.form.get("confirm_conflicts"):
        return render_template(
            "reservations/downtime_form.html",
            aircraft=ac,
            downtime=d,
            conflicts=conflicting,
        )

    is_new = d is None
    if d is None:
        d = MaintenanceDowntime(
            aircraft_id=ac.id, created_by_id=int(session["user_id"])
        )
        db.session.add(d)
    d.start_dt = start_dt
    d.end_dt = end_dt
    d.reason = reason
    db.session.commit()
    flash(
        _("Downtime saved.") if is_new else _("Downtime updated."),
        "success",
    )
    return redirect(url_for("reservations.calendar_view", aircraft_id=ac.id))


@reservations_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/downtimes/new", methods=["GET", "POST"]
)
@login_required
@require_role(*_DOWNTIME_ROLES)
def downtime_new(aircraft_id: int):
    ac = _get_aircraft_or_404(aircraft_id, for_update=request.method == "POST")
    if request.method == "POST":
        return _save_downtime(ac, None)
    return render_template(
        "reservations/downtime_form.html", aircraft=ac, downtime=None, conflicts=[]
    )


@reservations_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/downtimes/<int:downtime_id>/edit",
    methods=["GET", "POST"],
)
@login_required
@require_role(*_DOWNTIME_ROLES)
def downtime_edit(aircraft_id: int, downtime_id: int):
    ac = _get_aircraft_or_404(aircraft_id, for_update=request.method == "POST")
    d = _get_downtime_or_404(ac, downtime_id)
    if request.method == "POST":
        return _save_downtime(ac, d)
    return render_template(
        "reservations/downtime_form.html", aircraft=ac, downtime=d, conflicts=[]
    )


@reservations_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/downtimes/<int:downtime_id>/delete",
    methods=["POST"],
)
@login_required
@require_role(*_DOWNTIME_ROLES)
def downtime_delete(aircraft_id: int, downtime_id: int):
    ac = _get_aircraft_or_404(aircraft_id, for_update=request.method == "POST")
    d = _get_downtime_or_404(ac, downtime_id)
    db.session.delete(d)
    db.session.commit()
    flash(_("Downtime removed."), "success")
    return redirect(url_for("reservations.calendar_view", aircraft_id=ac.id))


# ── Create reservation ────────────────────────────────────────────────────────


@reservations_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/reservations/new", methods=["GET", "POST"]
)
@login_required
@require_role(*_BOOKING_ROLES)
def new_reservation(aircraft_id: int):
    ac = _get_aircraft_or_404(aircraft_id, for_update=request.method == "POST")
    if ac.is_archived:
        abort(404)
    settings = ac.booking_settings
    if request.method == "POST":
        return _save_reservation(ac, None, settings)
    # Pre-fill start from query string (clicked day on calendar)
    prefill_start = request.args.get("date", "")
    effective_rate, rate_source = _effective_rate(ac, settings)
    uid = int(session["user_id"])
    renter_auth_blocked = (
        not _is_owner_role(uid, _tenant_id())
        and _rental_authorization_policy(ac.tenant_id) == "block"
        and not _renter_authorization_ok(ac.id, uid)
    )
    aircraft_grounded = _has_open_grounding_snag(ac)
    grounded_blocked = (
        aircraft_grounded
        and not _is_owner_role(uid, _tenant_id())
        and _grounded_reservation_policy(ac.tenant_id) == "block"
    )
    return render_template(
        "reservations/form.html",
        aircraft=ac,
        reservation=None,
        settings=settings,
        prefill_start=prefill_start,
        effective_rate=effective_rate,
        rate_source=rate_source,
        rate_terms_label=_rate_terms_label(settings),
        renter_auth_blocked=renter_auth_blocked,
        aircraft_grounded=aircraft_grounded,
        grounded_blocked=grounded_blocked,
    )


# ── Edit reservation ──────────────────────────────────────────────────────────


@reservations_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/reservations/<int:res_id>/edit",
    methods=["GET", "POST"],
)
@login_required
def edit_reservation(aircraft_id: int, res_id: int):
    ac = _get_aircraft_or_404(aircraft_id, for_update=request.method == "POST")
    r = _get_reservation_or_404(ac, res_id)

    # Pilots may only edit their own pending reservations
    role = current_membership()
    user_role = role.role if role else None
    is_owner_role = user_role in _OWNER_ROLES
    if not is_owner_role and (
        r.pilot_user_id != session["user_id"] or r.status != ReservationStatus.PENDING
    ):
        abort(403)

    settings = ac.booking_settings
    if request.method == "POST":
        return _save_reservation(ac, r, settings)
    effective_rate, rate_source = _effective_rate(ac, settings)
    return render_template(
        "reservations/form.html",
        aircraft=ac,
        reservation=r,
        settings=settings,
        prefill_start="",
        effective_rate=effective_rate,
        rate_source=rate_source,
        rate_terms_label=_rate_terms_label(settings),
        renter_auth_blocked=False,
        aircraft_grounded=_has_open_grounding_snag(ac),
        grounded_blocked=False,
    )


# ── Cancel reservation ────────────────────────────────────────────────────────


@reservations_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/reservations/<int:res_id>/cancel",
    methods=["POST"],
)
@login_required
def cancel_reservation(aircraft_id: int, res_id: int):
    ac = _get_aircraft_or_404(aircraft_id, for_update=request.method == "POST")
    r = _get_reservation_or_404(ac, res_id)

    role = current_membership()
    user_role = role.role if role else None
    is_owner_role = user_role in _OWNER_ROLES
    if not is_owner_role and r.pilot_user_id != session["user_id"]:
        abort(403)

    if r.status == ReservationStatus.CANCELLED:
        flash(_("Reservation is already cancelled."), "warning")
        return redirect(url_for("reservations.calendar_view", aircraft_id=ac.id))

    if r.dispatch is not None and r.dispatch.is_checked_out:
        flash(
            _("Cannot cancel: this reservation has already been checked out."),
            "danger",
        )
        return redirect(url_for("reservations.calendar_view", aircraft_id=ac.id))

    r.status = ReservationStatus.CANCELLED
    db.session.commit()
    if r.pilot_user_id:
        try:
            from flask_babel import (
                lazy_gettext as _l,  # pyright: ignore[reportMissingImports]
            )
            from models import NotificationType  # pyright: ignore[reportMissingImports]
            from services.notification_service import (
                dispatch,  # pyright: ignore[reportMissingImports]
            )

            tu = current_membership()
            if tu:
                dispatch(
                    NotificationType.RESERVATION_CANCELLED,
                    tu.tenant_id,
                    {
                        "subject_key": _l("Reservation cancelled — %(reg)s"),
                        "subject_args": {"reg": ac.registration},
                        "notification_title_key": _l("Reservation cancelled: %(reg)s"),
                        "notification_title_args": {"reg": ac.registration},
                        "notification_message_key": _l(
                            "Your reservation for %(reg)s from %(start)s to "
                            "%(end)s UTC has been cancelled."
                        ),
                        "notification_message_args": {
                            "reg": ac.registration,
                            "start": r.start_dt.strftime("%Y-%m-%d %H:%M"),
                            "end": r.end_dt.strftime("%Y-%m-%d %H:%M"),
                        },
                        "details": [
                            (_l("Aircraft"), ac.registration),
                            (_l("Start"), r.start_dt.strftime("%Y-%m-%d %H:%M UTC")),
                            (_l("End"), r.end_dt.strftime("%Y-%m-%d %H:%M UTC")),
                        ],
                    },
                    target_user_ids=[r.pilot_user_id],
                )
        except Exception:
            import logging as _log

            _log.getLogger(__name__).exception(
                "Failed to dispatch reservation cancelled notification"
            )
    flash(_("Reservation cancelled."), "success")
    return redirect(url_for("reservations.calendar_view", aircraft_id=ac.id))


# ── Confirm / decline (owner only) ───────────────────────────────────────────


@reservations_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/reservations/<int:res_id>/confirm",
    methods=["POST"],
)
@login_required
@require_role(*_OWNER_ROLES)
def confirm_reservation(aircraft_id: int, res_id: int):
    ac = _get_aircraft_or_404(aircraft_id, for_update=request.method == "POST")
    r = _get_reservation_or_404(ac, res_id)
    _next = request.form.get("next", "")
    _fallback = url_for("reservations.calendar_view", aircraft_id=ac.id)
    _dest = _safe_next(_next, _fallback)

    if r.status != ReservationStatus.PENDING:
        flash(_("Only pending reservations can be confirmed."), "warning")
        return redirect(_dest)

    if _has_conflict(ac.id, r.start_dt, r.end_dt, exclude_id=r.id):
        flash(
            _(
                "Cannot confirm: overlaps an existing confirmed reservation "
                "or maintenance downtime."
            ),
            "danger",
        )
        return redirect(_dest)

    if (
        r.pilot_user_id
        and not _is_owner_role(r.pilot_user_id, r.aircraft.tenant_id)
        and _rental_authorization_policy(ac.tenant_id) == "block"
        and not _renter_authorization_ok(ac.id, r.pilot_user_id)
    ):
        flash(
            _(
                "Cannot confirm: this renter does not have a valid rental "
                "authorization for this aircraft."
            ),
            "danger",
        )
        return redirect(_dest)

    if (
        r.pilot_user_id
        and not _is_owner_role(r.pilot_user_id, r.aircraft.tenant_id)
        and _grounded_reservation_policy(ac.tenant_id) == "block"
        and _has_open_grounding_snag(ac)
    ):
        flash(
            _("Cannot confirm: this aircraft is currently grounded."),
            "danger",
        )
        return redirect(_dest)

    r.status = ReservationStatus.CONFIRMED
    db.session.commit()
    if _has_open_grounding_snag(ac):
        flash(
            _(
                "Aircraft is currently grounded — reservation confirmed, but "
                "verify airworthiness status before dispatch."
            ),
            "warning",
        )
    if r.pilot_user_id:
        try:
            from flask_babel import (
                lazy_gettext as _l,  # pyright: ignore[reportMissingImports]
            )
            from models import NotificationType  # pyright: ignore[reportMissingImports]
            from services.notification_service import (
                dispatch,  # pyright: ignore[reportMissingImports]
            )

            tu = current_membership()
            if tu:
                dispatch(
                    NotificationType.RESERVATION_CONFIRMED,
                    tu.tenant_id,
                    {
                        "subject_key": _l("Reservation confirmed — %(reg)s"),
                        "subject_args": {"reg": ac.registration},
                        "notification_title_key": _l("Reservation confirmed: %(reg)s"),
                        "notification_title_args": {"reg": ac.registration},
                        "notification_message_key": _l(
                            "Your reservation for %(reg)s from %(start)s to "
                            "%(end)s UTC has been confirmed."
                        ),
                        "notification_message_args": {
                            "reg": ac.registration,
                            "start": r.start_dt.strftime("%Y-%m-%d %H:%M"),
                            "end": r.end_dt.strftime("%Y-%m-%d %H:%M"),
                        },
                        "details": [
                            (_l("Aircraft"), ac.registration),
                            (_l("Start"), r.start_dt.strftime("%Y-%m-%d %H:%M UTC")),
                            (_l("End"), r.end_dt.strftime("%Y-%m-%d %H:%M UTC")),
                        ],
                    },
                    target_user_ids=[r.pilot_user_id],
                )
        except Exception:
            import logging as _log

            _log.getLogger(__name__).exception(
                "Failed to dispatch reservation confirmed notification"
            )
    flash(_("Reservation confirmed."), "success")
    return redirect(_dest)


@reservations_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/reservations/<int:res_id>/decline",
    methods=["POST"],
)
@login_required
@require_role(*_OWNER_ROLES)
def decline_reservation(aircraft_id: int, res_id: int):
    ac = _get_aircraft_or_404(aircraft_id, for_update=request.method == "POST")
    r = _get_reservation_or_404(ac, res_id)
    _next = request.form.get("next", "")
    _fallback = url_for("reservations.calendar_view", aircraft_id=ac.id)
    _dest = _safe_next(_next, _fallback)

    if r.status != ReservationStatus.PENDING:
        flash(_("Only pending reservations can be declined."), "warning")
        return redirect(_dest)

    r.status = ReservationStatus.CANCELLED
    db.session.commit()
    flash(_("Reservation declined."), "success")
    return redirect(_dest)


# ── Booking settings (owner only) ─────────────────────────────────────────────


@reservations_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/reservations/settings",
    methods=["GET", "POST"],
)
@login_required
@require_role(*_OWNER_ROLES)
def booking_settings(aircraft_id: int):
    ac = _get_aircraft_or_404(aircraft_id, for_update=request.method == "POST")
    settings = ac.booking_settings

    if request.method == "POST":
        return _save_booking_settings(ac, settings)

    return render_template(
        "reservations/settings.html",
        aircraft=ac,
        settings=settings,
        computed_rate=_computed_rate(ac),
        rate_warning=_rate_divergence_warning(ac, settings),
    )


def _save_booking_settings(ac: Aircraft, settings: AircraftBookingSettings | None):
    errors = []

    def _number_or_none(
        key: str, precision: int, scale: int, message: str
    ) -> Decimal | None:
        val = request.form.get(key, "").strip()
        if not val:
            return None
        try:
            return _booking_number(val, precision, scale)
        except ValueError:
            errors.append(message)
            return None

    min_h = _number_or_none(
        "min_booking_hours", 4, 1, _("Minimum booking duration must be positive.")
    )
    max_h = _number_or_none(
        "max_booking_hours", 4, 1, _("Maximum booking duration must be positive.")
    )
    rate = _number_or_none("hourly_rate", 8, 2, _("Invalid hourly rate."))
    min_per_day = _number_or_none(
        "min_hours_per_day", 4, 1, _("Minimum billed hours per day must be positive.")
    )
    # A real <select>/<radio> form always submits one of the valid values;
    # a blank submission (e.g. an old cached form, or a direct API call that
    # omits the field) falls back to the model's own default rather than
    # being rejected — only a genuinely tampered, non-empty value is invalid.
    rate_basis = request.form.get("rate_basis", "").strip() or RateBasis.ENGINE_TIME
    rate_type = request.form.get("rate_type", "").strip() or RateType.WET

    if min_h is not None and min_h <= 0:
        errors.append(_("Minimum booking duration must be positive."))
    if max_h is not None and max_h <= 0:
        errors.append(_("Maximum booking duration must be positive."))
    if min_h is not None and max_h is not None and min_h > max_h:
        errors.append(_("Minimum duration cannot exceed maximum duration."))
    if min_per_day is not None and min_per_day <= 0:
        errors.append(_("Minimum billed hours per day must be positive."))
    if rate_basis not in RateBasis.ALL:
        errors.append(_("Invalid rate basis selected."))
    if rate_type not in RateType.ALL:
        errors.append(_("Invalid rate type selected."))

    if errors:
        for msg in errors:
            flash(msg, "danger")
        return render_template(
            "reservations/settings.html",
            aircraft=ac,
            settings=settings,
            computed_rate=_computed_rate(ac),
            rate_warning=_rate_divergence_warning(ac, settings),
        )

    if settings is None:
        settings = AircraftBookingSettings(aircraft_id=ac.id)
        db.session.add(settings)

    settings.min_booking_hours = min_h
    settings.max_booking_hours = max_h
    settings.hourly_rate = rate
    settings.min_hours_per_day = min_per_day
    settings.rate_basis = rate_basis
    settings.rate_type = rate_type
    db.session.commit()
    flash(_("Booking settings saved."), "success")
    return redirect(url_for("reservations.calendar_view", aircraft_id=ac.id))


# ── Shared save logic ─────────────────────────────────────────────────────────


def _save_reservation(
    ac: Aircraft, r: Reservation | None, settings: AircraftBookingSettings | None
):
    start_raw = request.form.get("start_dt", "").strip()
    end_raw = request.form.get("end_dt", "").strip()
    notes = request.form.get("notes", "").strip() or None

    start_dt = booking_time(start_raw, r.start_dt if r else None)
    end_dt = booking_time(end_raw, r.end_dt if r else None)

    # Renter authorization guard — only for a brand-new booking made by a
    # non-owner renter (an owner/admin booking on someone's behalf, or
    # editing an existing pending reservation, is out of scope here).
    uid = int(session["user_id"])
    renter_auth_warning: str | None = None
    if r is None and not _is_owner_role(uid, _tenant_id()):
        policy = _rental_authorization_policy(ac.tenant_id)
        if policy != "off" and not _renter_authorization_ok(ac.id, uid):
            if policy == "block":
                flash(
                    _(
                        "You do not have a valid rental authorization for this "
                        "aircraft. Contact the owner to be authorized before booking."
                    ),
                    "danger",
                )
                effective_rate, rate_source = _effective_rate(ac, settings)
                return render_template(
                    "reservations/form.html",
                    aircraft=ac,
                    reservation=None,
                    settings=settings,
                    prefill_start="",
                    effective_rate=effective_rate,
                    rate_source=rate_source,
                    rate_terms_label=_rate_terms_label(settings),
                    renter_auth_blocked=True,
                    aircraft_grounded=_has_open_grounding_snag(ac),
                    grounded_blocked=False,
                )
            renter_auth_warning = str(
                _(
                    "You do not have a valid rental authorization for this "
                    "aircraft yet — your booking request was submitted, but "
                    "check with the owner before flying."
                )
            )

    # Grounded-aircraft guard — same brand-new-booking scope as the renter
    # authorization guard above. Owners always get warn-level at most.
    grounded_warning: str | None = None
    if r is None and _has_open_grounding_snag(ac):
        if (
            not _is_owner_role(uid, _tenant_id())
            and _grounded_reservation_policy(ac.tenant_id) == "block"
        ):
            flash(
                _(
                    "This aircraft is currently grounded and this hangar "
                    "requires bookings to be blocked while grounded. Contact "
                    "the owner."
                ),
                "danger",
            )
            effective_rate, rate_source = _effective_rate(ac, settings)
            return render_template(
                "reservations/form.html",
                aircraft=ac,
                reservation=None,
                settings=settings,
                prefill_start="",
                effective_rate=effective_rate,
                rate_source=rate_source,
                rate_terms_label=_rate_terms_label(settings),
                renter_auth_blocked=False,
                aircraft_grounded=True,
                grounded_blocked=True,
            )
        grounded_warning = str(
            _(
                "This aircraft currently has an open grounding snag — your "
                "booking was submitted, but check its status before flying."
            )
        )

    errors = []
    if not start_dt:
        errors.append(
            _("Start date/time is required.")
            if not start_raw
            else _("Enter a valid local date and time outside the clock-change period.")
        )
    if not end_dt:
        errors.append(
            _("End date/time is required.")
            if not end_raw
            else _("Enter a valid local date and time outside the clock-change period.")
        )
    if _out_of_reach(start_dt, end_dt):
        errors.append(_date_reach_error())
    if start_dt and end_dt:
        if end_dt <= start_dt:
            errors.append(_("End must be after start."))
        else:
            duration = (end_dt - start_dt).total_seconds() / 3600
            if settings:
                if settings.min_booking_hours and duration < float(
                    settings.min_booking_hours
                ):
                    errors.append(
                        _(
                            "Minimum booking duration is %(h)s h.",
                            h=settings.min_booking_hours,
                        )
                    )
                if settings.max_booking_hours and duration > float(
                    settings.max_booking_hours
                ):
                    errors.append(
                        _(
                            "Maximum booking duration is %(h)s h.",
                            h=settings.max_booking_hours,
                        )
                    )
    if (
        r is not None
        and r.status == ReservationStatus.CONFIRMED
        and start_dt
        and end_dt
        and end_dt > start_dt
        and _has_conflict(ac.id, start_dt, end_dt, exclude_id=r.id)
    ):
        # A confirmed booking keeps its confirmation when edited: it must
        # stay clear of the others, as confirming it had to.
        errors.append(
            _(
                "These times overlap an existing confirmed reservation or "
                "maintenance downtime."
            )
        )

    if errors:
        for msg in errors:
            flash(msg, "danger")
        effective_rate, rate_source = _effective_rate(ac, settings)
        return render_template(
            "reservations/form.html",
            aircraft=ac,
            reservation=r,
            settings=settings,
            prefill_start="",
            effective_rate=effective_rate,
            rate_source=rate_source,
            rate_terms_label=_rate_terms_label(settings),
            renter_auth_blocked=False,
            aircraft_grounded=_has_open_grounding_snag(ac),
            grounded_blocked=False,
        )

    hourly_rate, estimated_cost = _compute_cost(start_dt, end_dt, settings, ac)

    _is_new_reservation = r is None
    if r is None:
        r = Reservation(
            aircraft_id=ac.id,
            pilot_user_id=session["user_id"],
            status=ReservationStatus.PENDING,
        )
        db.session.add(r)

    r.start_dt = start_dt
    r.end_dt = end_dt
    r.notes = notes
    r.hourly_rate = hourly_rate
    r.estimated_cost = estimated_cost
    db.session.commit()

    if _is_new_reservation:
        try:
            from flask_babel import (
                lazy_gettext as _l,  # pyright: ignore[reportMissingImports]
            )
            from models import NotificationType  # pyright: ignore[reportMissingImports]
            from services.notification_service import (
                dispatch,  # pyright: ignore[reportMissingImports]
            )

            tu = current_membership()
            if tu:
                details = [
                    (_l("Aircraft"), ac.registration),
                    (_l("Start"), r.start_dt.strftime("%Y-%m-%d %H:%M UTC")),
                    (_l("End"), r.end_dt.strftime("%Y-%m-%d %H:%M UTC")),
                ]
                if renter_auth_warning:
                    details.append(
                        (_l("Note"), _l("No valid rental authorization on file"))
                    )
                dispatch(
                    NotificationType.RESERVATION_REQUEST,
                    tu.tenant_id,
                    {
                        "subject_key": _l("New booking request — %(reg)s"),
                        "subject_args": {"reg": ac.registration},
                        "notification_title_key": _l("New booking request: %(reg)s"),
                        "notification_title_args": {"reg": ac.registration},
                        "notification_message_key": _l(
                            "A new booking request was submitted for %(reg)s "
                            "from %(start)s to %(end)s UTC."
                        ),
                        "notification_message_args": {
                            "reg": ac.registration,
                            "start": r.start_dt.strftime("%Y-%m-%d %H:%M"),
                            "end": r.end_dt.strftime("%Y-%m-%d %H:%M"),
                        },
                        "details": details,
                    },
                )
        except Exception:
            import logging as _log

            _log.getLogger(__name__).exception(
                "Failed to dispatch reservation request notification"
            )

    if renter_auth_warning:
        flash(renter_auth_warning, "warning")
    if grounded_warning:
        flash(grounded_warning, "warning")
    flash(_("Reservation saved."), "success")
    return redirect(url_for("reservations.calendar_view", aircraft_id=ac.id))


# ── Reservation detail + dispatch (Phase 37d) ─────────────────────────────────


def _can_dispatch(r: Reservation, user_id: int) -> bool:
    return _is_owner_role(user_id, r.aircraft.tenant_id) or r.pilot_user_id == user_id


def _discrepancy_warning(ac: Aircraft, r: Reservation) -> str | None:
    """Compare the dispatch counter delta against the sum of linked
    flight-entry counter deltas; return a warning naming both figures when
    they differ, or None when they match (or there isn't enough data)."""
    d = r.dispatch
    if d is None or not d.is_checked_in:
        return None

    parts = []
    if d.out_flight_counter is not None and d.in_flight_counter is not None:
        dispatch_delta = float(d.in_flight_counter) - float(d.out_flight_counter)
        flights_sum = sum(
            float(fe.flight_time_counter_end) - float(fe.flight_time_counter_start)
            for fe in r.flights
            if fe.flight_time_counter_end is not None
            and fe.flight_time_counter_start is not None
        )
        if round(dispatch_delta, 1) != round(flights_sum, 1):
            parts.append(
                str(
                    _(
                        "flight time: dispatch shows %(d)s h, logged flights show %(f)s h",
                        d=f"{dispatch_delta:.1f}",
                        f=f"{flights_sum:.1f}",
                    )
                )
            )
    if d.out_engine_counter is not None and d.in_engine_counter is not None:
        dispatch_delta = float(d.in_engine_counter) - float(d.out_engine_counter)
        flights_sum = sum(
            float(fe.engine_time_counter_end) - float(fe.engine_time_counter_start)
            for fe in r.flights
            if fe.engine_time_counter_end is not None
            and fe.engine_time_counter_start is not None
        )
        if round(dispatch_delta, 1) != round(flights_sum, 1):
            parts.append(
                str(
                    _(
                        "engine time: dispatch shows %(d)s h, logged flights show %(f)s h",
                        d=f"{dispatch_delta:.1f}",
                        f=f"{flights_sum:.1f}",
                    )
                )
            )
    if not parts:
        return None
    return str(
        _(
            "Dispatch/logbook discrepancy — %(details)s.",
            details="; ".join(parts),
        )
    )


@reservations_bp.route("/aircraft/<aircraft_ref:aircraft_id>/reservations/<int:res_id>")
@login_required
def reservation_detail(aircraft_id: int, res_id: int):
    ac = _get_aircraft_or_404(aircraft_id)
    r = _get_reservation_or_404(ac, res_id)
    uid = int(session["user_id"])
    is_owner = _is_owner_role(uid, _tenant_id())
    if not is_owner and r.pilot_user_id != uid:
        abort(403)

    today_start = datetime.combine(
        hangar_local(r.start_dt).date(), time.min, tzinfo=hangar_zone()
    ).astimezone(UTC)
    can_checkout = (
        _can_dispatch(r, uid)
        and r.status == ReservationStatus.CONFIRMED
        and (r.dispatch is None or not r.dispatch.is_checked_out)
        and datetime.now(UTC) >= today_start
    )
    can_checkin = (
        _can_dispatch(r, uid)
        and r.dispatch is not None
        and r.dispatch.is_checked_out
        and not r.dispatch.is_checked_in
    )

    return render_template(
        "reservations/detail.html",
        aircraft=ac,
        reservation=r,
        dispatch=r.dispatch,
        is_owner=is_owner,
        can_checkout=can_checkout,
        can_checkin=can_checkin,
        discrepancy_warning=_discrepancy_warning(ac, r),
    )


@reservations_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/reservations/<int:res_id>/checkout",
    methods=["GET", "POST"],
)
@login_required
def checkout(aircraft_id: int, res_id: int):
    from models import Snag  # pyright: ignore[reportMissingImports]

    ac = _get_aircraft_or_404(aircraft_id, for_update=request.method == "POST")
    r = _get_reservation_or_404(ac, res_id)
    uid = int(session["user_id"])
    if not _can_dispatch(r, uid):
        abort(403)
    if r.status != ReservationStatus.CONFIRMED:
        flash(_("Only confirmed reservations can be checked out."), "danger")
        return redirect(
            url_for("reservations.reservation_detail", aircraft_id=ac.id, res_id=r.id)
        )
    reservation_day = datetime.combine(
        hangar_local(r.start_dt).date(), time.min, tzinfo=hangar_zone()
    ).astimezone(UTC)
    if datetime.now(UTC) < reservation_day:
        # The detail page offers check-out from the booking's day only.
        flash(_("A reservation can be checked out from its day on."), "warning")
        return redirect(
            url_for("reservations.reservation_detail", aircraft_id=ac.id, res_id=r.id)
        )

    dispatch_record = (
        DispatchRecord.query.filter_by(reservation_id=r.id).populate_existing().first()
    )
    if dispatch_record is not None and dispatch_record.is_checked_out:
        flash(_("This reservation has already been checked out."), "warning")
        return redirect(
            url_for("reservations.reservation_detail", aircraft_id=ac.id, res_id=r.id)
        )

    open_snags = (
        Snag.query.filter_by(aircraft_id=ac.id).filter(Snag.resolved_at.is_(None)).all()
    )

    if request.method == "POST":
        walkaround_ok = bool(request.form.get("walkaround_ok"))
        snags_acknowledged = bool(request.form.get("snags_acknowledged"))
        grounded_override = bool(request.form.get("grounded_override"))
        engine_counter = request.form.get("out_engine_counter", "").strip() or None
        flight_counter = request.form.get("out_flight_counter", "").strip() or None
        fuel_state = request.form.get("out_fuel_state", "").strip() or None

        errors = []
        if not walkaround_ok:
            errors.append(_("Walk-around confirmation is required."))
        if not snags_acknowledged:
            errors.append(_("You must acknowledge the open snag list."))
        if ac.is_grounded and not (
            _is_owner_role(uid, _tenant_id()) and grounded_override
        ):
            errors.append(
                _(
                    "This aircraft is grounded — dispatch is blocked. An owner "
                    "may override with an explicit confirmation."
                )
            )

        try:
            engine_val = (
                _booking_number(engine_counter, 8, 1) if engine_counter else None
            )
        except ValueError:
            engine_val = None
            errors.append(_("Invalid engine counter value."))
        try:
            flight_val = (
                _booking_number(flight_counter, 8, 1) if flight_counter else None
            )
        except ValueError:
            flight_val = None
            errors.append(_("Invalid flight counter value."))

        if errors:
            for msg in errors:
                flash(msg, "danger")
            return render_template(
                "reservations/checkout.html",
                aircraft=ac,
                reservation=r,
                open_snags=open_snags,
                counter_hint=_checkout_counter_hint(ac.id),
            )

        if dispatch_record is None:
            dispatch_record = DispatchRecord(reservation_id=r.id)
            db.session.add(dispatch_record)

        dispatch_record.out_at = datetime.now(UTC)
        dispatch_record.out_by_id = uid
        dispatch_record.out_engine_counter = engine_val
        dispatch_record.out_flight_counter = flight_val
        dispatch_record.out_fuel_state = fuel_state
        dispatch_record.out_walkaround_ok = walkaround_ok
        dispatch_record.out_snags_acknowledged = snags_acknowledged
        dispatch_record.out_grounded_override = ac.is_grounded and grounded_override
        db.session.commit()
        flash(_("Checked out."), "success")
        return redirect(
            url_for("reservations.reservation_detail", aircraft_id=ac.id, res_id=r.id)
        )

    return render_template(
        "reservations/checkout.html",
        aircraft=ac,
        reservation=r,
        open_snags=open_snags,
        counter_hint=_checkout_counter_hint(ac.id),
    )


def _checkout_counter_hint(aircraft_id: int) -> dict[str, float | None]:
    from flights.routes import (
        _get_counter_hint,  # pyright: ignore[reportMissingImports]
    )

    return _get_counter_hint(aircraft_id)


def _draft_rental_charge(ac: Aircraft, r: Reservation, dispatch_record: Any) -> Any:
    """Build (but do not commit) the automatic RentalCharge draft for a
    reservation that has just been checked in."""
    from models import (  # pyright: ignore[reportMissingImports]
        Expense,
        ExpenseType,
        RentalCharge,
    )

    settings = ac.booking_settings
    rate_basis = settings.rate_basis if settings else RateBasis.ENGINE_TIME
    rate_type = settings.rate_type if settings else RateType.WET

    def _delta(out_val: Any, in_val: Any) -> Decimal | None:
        if out_val is None or in_val is None:
            return None
        return Decimal(str(in_val)) - Decimal(str(out_val))

    engine_delta = _delta(
        dispatch_record.out_engine_counter, dispatch_record.in_engine_counter
    )
    flight_delta = _delta(
        dispatch_record.out_flight_counter, dispatch_record.in_flight_counter
    )
    primary, fallback = (
        (engine_delta, flight_delta)
        if rate_basis == RateBasis.ENGINE_TIME
        else (flight_delta, engine_delta)
    )
    # Fall back to the other counter when the selected one was left blank at
    # dispatch — noted via fallback_counter_used for the draft view.
    fallback_counter_used = primary is None and fallback is not None
    counter_delta = primary if primary is not None else (fallback or Decimal(0))

    chargeable_days = 1
    if dispatch_record.out_at is not None and dispatch_record.in_at is not None:
        chargeable_days = _chargeable_days(
            dispatch_record.out_at, dispatch_record.in_at
        )
    min_per_day = (
        settings.min_hours_per_day if settings and settings.min_hours_per_day else None
    )
    billable_hours = counter_delta
    if min_per_day:
        billable_hours = max(counter_delta, chargeable_days * min_per_day)

    hourly_rate, _source = _effective_rate(ac, settings)
    hourly_rate = hourly_rate or 0.0

    fuel_credit_decimal = Decimal(0)
    if rate_type == RateType.WET and r.pilot_user_id is not None:
        flight_ids = [fe.id for fe in r.flights]
        if flight_ids:
            fuel_rows = Expense.query.filter(
                Expense.flight_entry_id.in_(flight_ids),
                Expense.expense_type == ExpenseType.FUEL,
                Expense.currency == RATE_CURRENCY,
                Expense.created_by_id == r.pilot_user_id,
            ).all()
            fuel_credit_decimal = sum((e.amount for e in fuel_rows), Decimal(0))

    billable_hours_decimal = Decimal(str(billable_hours)).quantize(Decimal("0.1"))
    hourly_rate_decimal = Decimal(str(hourly_rate)).quantize(Decimal("0.01"))
    total = (
        billable_hours_decimal * hourly_rate_decimal - fuel_credit_decimal
    ).quantize(Decimal("0.01"))

    return RentalCharge(
        reservation_id=r.id,
        renter_user_id=r.pilot_user_id,
        billable_hours=_booking_number(str(billable_hours_decimal), 6, 1),
        hourly_rate=_booking_number(str(hourly_rate_decimal), 8, 2),
        rate_type=rate_type,
        fuel_credit=_booking_number(str(fuel_credit_decimal), 10, 2),
        adjustment=0,
        fallback_counter_used=fallback_counter_used,
        total=_booking_number(str(total), 10, 2, signed=True),
    )


@reservations_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/reservations/<int:res_id>/checkin",
    methods=["GET", "POST"],
)
@login_required
def checkin(aircraft_id: int, res_id: int):
    ac = _get_aircraft_or_404(aircraft_id, for_update=request.method == "POST")
    r = _get_reservation_or_404(ac, res_id)
    uid = int(session["user_id"])
    if not _can_dispatch(r, uid):
        abort(403)

    dispatch_record = (
        DispatchRecord.query.filter_by(reservation_id=r.id).populate_existing().first()
    )
    if dispatch_record is None or not dispatch_record.is_checked_out:
        flash(_("Check out before checking in."), "danger")
        return redirect(
            url_for("reservations.reservation_detail", aircraft_id=ac.id, res_id=r.id)
        )
    if dispatch_record.is_checked_in:
        flash(_("This reservation has already been checked in."), "warning")
        return redirect(
            url_for("reservations.reservation_detail", aircraft_id=ac.id, res_id=r.id)
        )

    if request.method == "POST":
        engine_counter = request.form.get("in_engine_counter", "").strip() or None
        flight_counter = request.form.get("in_flight_counter", "").strip() or None
        fuel_state = request.form.get("in_fuel_state", "").strip() or None
        notes = request.form.get("in_notes", "").strip() or None

        errors = []
        engine_val: Decimal | None = None
        flight_val: Decimal | None = None
        try:
            engine_val = (
                _booking_number(engine_counter, 8, 1) if engine_counter else None
            )
        except ValueError:
            errors.append(_("Invalid engine counter value."))
        try:
            flight_val = (
                _booking_number(flight_counter, 8, 1) if flight_counter else None
            )
        except ValueError:
            errors.append(_("Invalid flight counter value."))

        if (
            not errors
            and engine_val is not None
            and dispatch_record.out_engine_counter is not None
            and engine_val < dispatch_record.out_engine_counter
        ):
            errors.append(
                _("Engine counter on return cannot be less than the check-out value.")
            )
        if (
            not errors
            and flight_val is not None
            and dispatch_record.out_flight_counter is not None
            and flight_val < dispatch_record.out_flight_counter
        ):
            errors.append(
                _("Flight counter on return cannot be less than the check-out value.")
            )

        if errors:
            for msg in errors:
                flash(msg, "danger")
            return render_template(
                "reservations/checkin.html",
                aircraft=ac,
                reservation=r,
                dispatch=dispatch_record,
            )

        dispatch_record.in_at = datetime.now(UTC)
        dispatch_record.in_by_id = uid
        dispatch_record.in_engine_counter = engine_val
        dispatch_record.in_flight_counter = flight_val
        dispatch_record.in_fuel_state = fuel_state
        dispatch_record.in_notes = notes
        if r.pilot_user_id is not None:
            try:
                draft = _draft_rental_charge(ac, r, dispatch_record)
            except ValueError:
                db.session.rollback()
                flash(
                    _("The rental charge is out of range. Check the values entered."),
                    "danger",
                )
                return render_template(
                    "reservations/checkin.html",
                    aircraft=ac,
                    reservation=r,
                    dispatch=dispatch_record,
                )
            db.session.add(draft)
        db.session.commit()
        flash(_("Checked in."), "success")
        return redirect(
            url_for("reservations.reservation_detail", aircraft_id=ac.id, res_id=r.id)
        )

    return render_template(
        "reservations/checkin.html",
        aircraft=ac,
        reservation=r,
        dispatch=dispatch_record,
    )


# ── Rental charge review / finalization (Phase 37e) ───────────────────────────


@reservations_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/reservations/<int:res_id>/charge",
    methods=["GET", "POST"],
)
@login_required
@require_role(*_OWNER_ROLES)
def rental_charge(aircraft_id: int, res_id: int):
    ac = _get_aircraft_or_404(aircraft_id)
    r = _get_reservation_or_404(ac, res_id)
    charge = r.rental_charge
    if charge is None:
        abort(404)
    uid = int(session["user_id"])

    if request.method == "POST":
        # Lock the charge until this request commits: a finalization racing
        # an edit (or another finalization) then sees the other's outcome,
        # instead of both acting on the draft it loaded.
        charge = (
            RentalCharge.query.filter_by(id=charge.id)
            .populate_existing()
            .with_for_update()
            .one()
        )
        if charge.is_final:
            flash(_("This charge has already been finalized."), "warning")
            return redirect(
                url_for(
                    "reservations.reservation_detail", aircraft_id=ac.id, res_id=r.id
                )
            )

        action = request.form.get("action", "save")

        def _number_field(
            key: str, current: Any, precision: int, scale: int, *, signed: bool = False
        ) -> tuple[Decimal, bool]:
            raw = request.form.get(key, "").strip()
            if key in {"fuel_credit", "adjustment"} and not raw:
                raw = "0"
            try:
                return _booking_number(raw, precision, scale, signed=signed), True
            except ValueError:
                return Decimal(str(current)), False

        billable_hours, hours_ok = _number_field(
            "billable_hours", charge.billable_hours, 6, 1
        )
        hourly_rate, rate_ok = _number_field("hourly_rate", charge.hourly_rate, 8, 2)
        fuel_credit, credit_ok = _number_field("fuel_credit", charge.fuel_credit, 10, 2)
        adjustment, adj_ok = _number_field(
            "adjustment", charge.adjustment, 10, 2, signed=True
        )
        adjustment_note = request.form.get("adjustment_note", "").strip() or None

        errors = []
        if not hours_ok:
            errors.append(_("Invalid billable hours."))
        if not rate_ok:
            errors.append(_("Invalid hourly rate."))
        if not credit_ok:
            errors.append(_("Invalid fuel credit."))
        if not adj_ok:
            errors.append(_("Invalid adjustment."))
        if adjustment != 0 and not adjustment_note:
            errors.append(_("An adjustment requires a note explaining it."))

        total = billable_hours * hourly_rate - fuel_credit + adjustment
        if abs(total) > Decimal("99999999.99"):
            errors.append(
                _("The rental charge is out of range. Check the values entered.")
            )

        if errors:
            for msg in errors:
                flash(msg, "danger")
            return render_template(
                "reservations/charge.html", aircraft=ac, reservation=r, charge=charge
            )

        charge.billable_hours = round(billable_hours, 1)
        charge.hourly_rate = round(hourly_rate, 2)
        charge.fuel_credit = round(fuel_credit, 2)
        charge.adjustment = round(adjustment, 2)
        charge.adjustment_note = adjustment_note
        charge.total = total.quantize(Decimal("0.01"))

        if action == "finalize":
            from models import (
                BillingAccountKind,
                LedgerEntryType,
                User,
            )  # pyright: ignore[reportMissingImports]
            from services.billing import (
                BillingService,  # pyright: ignore[reportMissingImports]
            )

            # Claim DRAFT -> FINAL in one conditional UPDATE: only one request
            # can make the transition, so only one ledger CHARGE is posted.
            claimed = db.session.execute(
                update(RentalCharge)
                .where(
                    RentalCharge.id == charge.id,
                    RentalCharge.status == RentalChargeStatus.DRAFT,
                )
                .values(
                    status=RentalChargeStatus.FINAL,
                    finalized_at=datetime.now(UTC),
                    finalized_by_id=uid,
                )
                .execution_options(synchronize_session="fetch")
            )
            if not cast(CursorResult, claimed).rowcount:
                db.session.rollback()
                flash(_("This charge has already been finalized."), "warning")
                return redirect(
                    url_for(
                        "reservations.reservation_detail",
                        aircraft_id=ac.id,
                        res_id=r.id,
                    )
                )
            account = BillingService.get_or_create_account(
                ac.tenant_id, charge.renter_user_id, BillingAccountKind.RENTER
            )
            finalizer = db.session.get(User, uid)
            BillingService.post(
                account,
                LedgerEntryType.CHARGE,
                charge.total,
                str(_("Rental charge — reservation #%(id)s", id=r.id)),
                _date.today(),
                source_type="rental_charge",
                source_id=charge.id,
                created_by=finalizer,
            )
            db.session.commit()
            flash(_("Rental charge finalized."), "success")
        else:
            db.session.commit()
            flash(_("Draft saved."), "success")
        return redirect(
            url_for("reservations.reservation_detail", aircraft_id=ac.id, res_id=r.id)
        )

    return render_template(
        "reservations/charge.html", aircraft=ac, reservation=r, charge=charge
    )


# ── Renter self-service account (Phase 37e) ───────────────────────────────────


def _my_account_period(period_months_raw: str | None) -> tuple[_date, _date]:
    try:
        period_months = months_back(period_months_raw or "12") or 12  # 0: default
    except ValueError:
        period_months = 12
    end = _date.today()
    start = add_months(end, -period_months)
    return start, end


@reservations_bp.route("/my/account")
@login_required
def my_account():
    from models import BillingAccountKind  # pyright: ignore[reportMissingImports]
    from services.billing import BillingService  # pyright: ignore[reportMissingImports]

    uid = int(session["user_id"])
    tu = current_membership()
    if not tu:
        abort(403)

    account = BillingService.get_or_create_account(
        tu.tenant_id, uid, BillingAccountKind.RENTER
    )
    db.session.commit()
    start, end = _my_account_period(request.args.get("period"))
    statement = BillingService.statement(account, start, end)

    return render_template(
        "config/renter_account.html",
        renter=tu.user,
        account=account,
        statement=statement,
        balance=BillingService.balance(account),
        is_owner_view=False,
        csv_url=url_for("reservations.my_account_statement_csv"),
    )


@reservations_bp.route("/my/account/statement.csv")
@login_required
def my_account_statement_csv():
    from flask import Response  # pyright: ignore[reportMissingImports]
    from models import BillingAccountKind, User  # pyright: ignore[reportMissingImports]
    from services.billing import BillingService  # pyright: ignore[reportMissingImports]

    uid = int(session["user_id"])
    tu = current_membership()
    if not tu:
        abort(403)

    account = BillingService.get_or_create_account(
        tu.tenant_id, uid, BillingAccountKind.RENTER
    )
    db.session.commit()
    start, end = _my_account_period(request.args.get("period"))
    statement = BillingService.statement(account, start, end)
    exporter = db.session.get(User, uid)
    csv_text = BillingService.statement_csv(statement, exported_by=exporter)
    return Response(
        csv_text,
        mimetype="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename=my_statement_{start.isoformat()}_{end.isoformat()}.csv"
        },
    )
