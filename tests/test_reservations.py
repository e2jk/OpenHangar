"""
Tests for Phase 22: Reservations & Rentals.

Covers: calendar view, create/edit/cancel reservations, conflict detection,
owner confirm/decline workflow, booking settings, and access control.
"""

from datetime import UTC, datetime, timedelta
from datetime import date as _date

import pw_hash as _pw_hash  # pyright: ignore[reportMissingImports]
import pytest
from models import (  # pyright: ignore[reportMissingImports]
    Aircraft,
    AircraftBookingSettings,
    Expense,
    ExpenseCategory,
    Flight,
    RateBasis,
    RateType,
    Reservation,
    ReservationStatus,
    Role,
    Tenant,
    TenantUser,
    User,
    UserAircraftAccess,
    UserAllAircraftAccess,
    db,
)

# ── Helpers ───────────────────────────────────────────────────────────────────


def _make_user(app, email, role=Role.ADMIN):
    with app.app_context():
        tenant = Tenant(name="Test Hangar")
        db.session.add(tenant)
        db.session.flush()
        user = User(
            email=email,
            password_hash=_pw_hash.hash("testpassword123"),
            is_active=True,
        )
        db.session.add(user)
        db.session.flush()
        db.session.add(TenantUser(user_id=user.id, tenant_id=tenant.id, role=role))
        db.session.commit()
        return user.id, tenant.id


def _make_aircraft(app, tenant_id, reg="OO-TST"):
    with app.app_context():
        ac = Aircraft(
            tenant_id=tenant_id, registration=reg, make="Cessna", model="172S"
        )
        db.session.add(ac)
        db.session.commit()
        return ac.id


def _grant_access(app, user_id, aircraft_id):
    """Grant a non-admin user explicit access to one aircraft."""
    with app.app_context():
        db.session.add(UserAircraftAccess(user_id=user_id, aircraft_id=aircraft_id))
        db.session.commit()


def _login(app, client, uid):
    with client.session_transaction() as sess:
        sess["user_id"] = uid


def _add_expense(
    app, aircraft_id, amount, category=ExpenseCategory.OPERATING, currency="EUR"
):
    with app.app_context():
        exp = Expense(
            aircraft_id=aircraft_id,
            date=_date.today(),
            expense_type="fuel",
            expense_category=category,
            amount=amount,
            currency=currency,
        )
        db.session.add(exp)
        db.session.commit()


def _add_flight(app, aircraft_id, hobbs_start, hobbs_end):
    with app.app_context():
        fe = Flight(
            aircraft_id=aircraft_id,
            date=_date.today(),
            departure_icao="EBOS",
            arrival_icao="EBBR",
            flight_time_counter_start=hobbs_start,
            flight_time_counter_end=hobbs_end,
        )
        db.session.add(fe)
        db.session.commit()


def _make_reservation(
    app,
    aircraft_id,
    pilot_user_id,
    start="2026-06-01T09:00",
    end="2026-06-01T11:00",
    status=ReservationStatus.PENDING,
    notes=None,
):
    with app.app_context():
        r = Reservation(
            aircraft_id=aircraft_id,
            pilot_user_id=pilot_user_id,
            start_dt=datetime.fromisoformat(start).replace(tzinfo=UTC),
            end_dt=datetime.fromisoformat(end).replace(tzinfo=UTC),
            status=status,
            notes=notes,
        )
        db.session.add(r)
        db.session.commit()
        return r.id


# ── Calendar view ─────────────────────────────────────────────────────────────


class TestFarOffDates:
    """Bookings and downtimes are kept within ten years of today, and a long
    one already stored costs the calendars one step per shown day."""

    @pytest.mark.parametrize(
        ("start", "end"),
        [
            ("2026-06-20T09:00", "9999-12-31T23:59"),
            ("0001-01-01T00:00", "2026-06-20T11:00"),
        ],
    )
    def test_booking_beyond_reach_is_refused(self, app, client, start, end):
        uid, tid = _make_user(app, "pilot@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/new",
            data={"start_dt": start, "end_dt": end},
        )
        assert r.status_code == 200
        assert b"Dates must be within 10 years of today." in r.data
        with app.app_context():
            assert Reservation.query.filter_by(aircraft_id=ac_id).count() == 0

    def test_downtime_beyond_reach_is_refused(self, app, client):
        from models import MaintenanceDowntime  # pyright: ignore[reportMissingImports]

        uid, tid = _make_user(app, "owner@ex.com")
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        client.post(
            f"/aircraft/{ac_id}/downtimes/new",
            data={"start_dt": "2026-06-20T09:00", "end_dt": "9999-12-31T23:59"},
        )
        with app.app_context():
            assert MaintenanceDowntime.query.filter_by(aircraft_id=ac_id).count() == 0

    def test_stored_endless_booking_and_downtime_still_render(self, app, client):
        """Rows saved before the limit existed: the aircraft calendar and the
        dashboard widget show the month, without walking to year 9999."""
        from models import MaintenanceDowntime  # pyright: ignore[reportMissingImports]

        uid, tid = _make_user(app, "owner@ex.com")
        ac_id = _make_aircraft(app, tid)
        _make_reservation(
            app, ac_id, uid, start="2026-06-20T09:00", end="9999-12-31T23:59"
        )
        with app.app_context():
            db.session.add(
                MaintenanceDowntime(
                    aircraft_id=ac_id,
                    start_dt=datetime(2026, 6, 25, tzinfo=UTC),
                    end_dt=datetime(9999, 12, 31, 23, 59, tzinfo=UTC),
                )
            )
            db.session.commit()
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/?year=2026&month=7")
        assert r.status_code == 200
        r = client.get("/?cal_year=2026&cal_month=7")
        assert r.status_code == 200


class TestEditConfirmedConflict:
    def test_owner_cannot_move_a_confirmed_booking_onto_another(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com")
        ac_id = _make_aircraft(app, tid)
        a = _make_reservation(
            app,
            ac_id,
            uid,
            start="2026-06-01T10:00",
            end="2026-06-01T12:00",
            status=ReservationStatus.CONFIRMED,
        )
        _make_reservation(
            app,
            ac_id,
            uid,
            start="2026-06-01T13:00",
            end="2026-06-01T15:00",
            status=ReservationStatus.CONFIRMED,
        )
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/{a}/edit",
            data={"start_dt": "2026-06-01T11:00", "end_dt": "2026-06-01T14:00"},
        )
        assert r.status_code == 200
        assert b"overlap an existing confirmed reservation" in r.data
        r = client.post(
            f"/aircraft/{ac_id}/reservations/{a}/edit",
            data={"start_dt": "2026-06-01T09:00", "end_dt": "2026-06-01T12:30"},
        )
        assert r.status_code == 302


class TestCalendarView:
    def test_calendar_renders(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com")
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/")
        assert r.status_code == 200
        assert b"calendar" in r.data.lower() or b"reservations" in r.data.lower()

    def test_calendar_with_year_month_params(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com")
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/?year=2026&month=3")
        assert r.status_code == 200

    def test_calendar_invalid_params_falls_back_to_today(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com")
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/?year=bad&month=bad")
        assert r.status_code == 200

    def test_calendar_month_boundary_clamp_month0(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com")
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/?year=2026&month=0")
        assert r.status_code == 200

    def test_calendar_month_boundary_clamp_month13(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com")
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/?year=2026&month=13")
        assert r.status_code == 200

    def test_calendar_shows_reservation_chip(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com")
        ac_id = _make_aircraft(app, tid)
        _make_reservation(
            app,
            ac_id,
            uid,
            start="2026-06-10T09:00",
            end="2026-06-10T11:00",
            status=ReservationStatus.CONFIRMED,
        )
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/?year=2026&month=6")
        assert r.status_code == 200
        assert b"09:00" in r.data

    def test_calendar_pending_approvals_visible_to_owner(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com")
        ac_id = _make_aircraft(app, tid)
        _make_reservation(
            app,
            ac_id,
            uid,
            start="2026-06-15T10:00",
            end="2026-06-15T12:00",
            status=ReservationStatus.PENDING,
        )
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/?year=2026&month=6")
        assert r.status_code == 200
        assert b"Pending Approvals" in r.data

    def test_calendar_404_for_wrong_tenant(self, app, client):
        uid, _tid = _make_user(app, "owner@ex.com")
        with app.app_context():
            other_tenant = Tenant(name="Other")
            db.session.add(other_tenant)
            db.session.flush()
            other_ac = Aircraft(
                tenant_id=other_tenant.id,
                registration="OO-OTH",
                make="Piper",
                model="PA-28",
            )
            db.session.add(other_ac)
            db.session.commit()
            other_ac_id = other_ac.id
        _login(app, client, uid)
        r = client.get(f"/aircraft/{other_ac_id}/reservations/")
        assert r.status_code == 404

    def test_calendar_requires_login(self, app, client):
        _uid, tid = _make_user(app, "owner@ex.com")
        ac_id = _make_aircraft(app, tid)
        r = client.get(f"/aircraft/{ac_id}/reservations/")
        assert r.status_code == 302


# ── Create reservation ────────────────────────────────────────────────────────


class TestNewReservation:
    def test_get_form(self, app, client):
        uid, tid = _make_user(app, "pilot@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/new")
        assert r.status_code == 200

    def test_get_form_prefills_date(self, app, client):
        uid, tid = _make_user(app, "pilot@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/new?date=2026-06-10T09:00")
        assert r.status_code == 200
        assert b"2026-06-10T09:00" in r.data

    def test_post_creates_reservation(self, app, client):
        uid, tid = _make_user(app, "pilot@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/new",
            data={
                "start_dt": "2026-06-20T09:00",
                "end_dt": "2026-06-20T11:00",
                "notes": "Test flight",
            },
        )
        assert r.status_code == 302
        with app.app_context():
            res = Reservation.query.filter_by(aircraft_id=ac_id).first()
            assert res is not None
            assert res.status == ReservationStatus.PENDING
            assert res.notes == "Test flight"

    def test_post_requires_start(self, app, client):
        uid, tid = _make_user(app, "pilot@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/new",
            data={
                "start_dt": "",
                "end_dt": "2026-06-20T11:00",
            },
        )
        assert r.status_code == 200  # re-renders form with error

    def test_post_requires_end(self, app, client):
        uid, tid = _make_user(app, "pilot@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/new",
            data={
                "start_dt": "2026-06-20T09:00",
                "end_dt": "",
            },
        )
        assert r.status_code == 200

    def test_end_before_start_rejected(self, app, client):
        uid, tid = _make_user(app, "pilot@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/new",
            data={
                "start_dt": "2026-06-20T11:00",
                "end_dt": "2026-06-20T09:00",
            },
        )
        assert r.status_code == 200

    def test_viewer_cannot_create(self, app, client):
        uid, tid = _make_user(app, "viewer@ex.com", role=Role.VIEWER)
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/new")
        assert r.status_code == 403

    def test_booking_settings_min_duration_enforced(self, app, client):
        uid, tid = _make_user(app, "pilot@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        with app.app_context():
            db.session.add(
                AircraftBookingSettings(aircraft_id=ac_id, min_booking_hours=2.0)
            )
            db.session.commit()
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/new",
            data={
                "start_dt": "2026-06-20T09:00",
                "end_dt": "2026-06-20T09:30",  # 0.5 h — below min
            },
        )
        assert r.status_code == 200  # form with error

    def test_booking_settings_max_duration_enforced(self, app, client):
        uid, tid = _make_user(app, "pilot@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        with app.app_context():
            db.session.add(
                AircraftBookingSettings(aircraft_id=ac_id, max_booking_hours=4.0)
            )
            db.session.commit()
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/new",
            data={
                "start_dt": "2026-06-20T08:00",
                "end_dt": "2026-06-20T16:00",  # 8 h — above max
            },
        )
        assert r.status_code == 200

    def test_hourly_rate_sets_estimated_cost(self, app, client):
        uid, tid = _make_user(app, "pilot@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        with app.app_context():
            db.session.add(
                AircraftBookingSettings(aircraft_id=ac_id, hourly_rate=100.0)
            )
            db.session.commit()
        _login(app, client, uid)
        client.post(
            f"/aircraft/{ac_id}/reservations/new",
            data={
                "start_dt": "2026-06-20T09:00",
                "end_dt": "2026-06-20T11:00",  # 2 h → 200 EUR
            },
        )
        with app.app_context():
            res = Reservation.query.filter_by(aircraft_id=ac_id).first()
            assert res is not None
            assert float(res.estimated_cost) == 200.0
            assert float(res.hourly_rate) == 100.0

    def test_hourly_rate_with_fractional_duration_rounds_correctly(self, app, client):
        """Every other cost test uses a rate/duration combo that lands on an
        exact integer (100 * 2 = 200) — a rounding-precision regression
        (e.g. round(x, 1) or round(x, 0) instead of round(x, 2)) would slip
        through undetected. Use a rate/duration combo with a genuine
        fractional cent result."""
        uid, tid = _make_user(app, "pilot1b@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        with app.app_context():
            db.session.add(AircraftBookingSettings(aircraft_id=ac_id, hourly_rate=87.5))
            db.session.commit()
        _login(app, client, uid)
        client.post(
            f"/aircraft/{ac_id}/reservations/new",
            data={
                "start_dt": "2026-06-20T09:00",
                "end_dt": "2026-06-20T10:30",  # 1.5 h → 131.25 EUR
            },
        )
        with app.app_context():
            res = Reservation.query.filter_by(aircraft_id=ac_id).first()
            assert res is not None
            assert float(res.hourly_rate) == 87.5
            assert float(res.estimated_cost) == 131.25

    def test_min_hours_per_day_floors_single_day_estimate(self, app, client):
        """A booking shorter than the per-day minimum bills the minimum."""
        uid, tid = _make_user(app, "pilot1c@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        with app.app_context():
            db.session.add(
                AircraftBookingSettings(
                    aircraft_id=ac_id, hourly_rate=100.0, min_hours_per_day=4.0
                )
            )
            db.session.commit()
        _login(app, client, uid)
        client.post(
            f"/aircraft/{ac_id}/reservations/new",
            data={
                "start_dt": "2026-06-20T09:00",
                "end_dt": "2026-06-20T11:00",  # 2 h wall-clock, 1 day touched
            },
        )
        with app.app_context():
            res = Reservation.query.filter_by(aircraft_id=ac_id).first()
            assert res is not None
            # floor: 1 day x 4 h/day = 4 h > 2 h wall-clock
            assert float(res.estimated_cost) == 400.0

    def test_min_hours_per_day_ignored_when_wall_clock_exceeds_floor(self, app, client):
        uid, tid = _make_user(app, "pilot1d@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        with app.app_context():
            db.session.add(
                AircraftBookingSettings(
                    aircraft_id=ac_id, hourly_rate=100.0, min_hours_per_day=2.0
                )
            )
            db.session.commit()
        _login(app, client, uid)
        client.post(
            f"/aircraft/{ac_id}/reservations/new",
            data={
                "start_dt": "2026-06-20T09:00",
                "end_dt": "2026-06-20T14:00",  # 5 h wall-clock > 1 day x 2 h floor
            },
        )
        with app.app_context():
            res = Reservation.query.filter_by(aircraft_id=ac_id).first()
            assert res is not None
            assert float(res.estimated_cost) == 500.0

    def test_min_hours_per_day_floors_overnight_two_day_booking(self, app, client):
        """The spec's own example: 14:00 → 11:00 next day touches 2 calendar
        days (21 h wall-clock), so the floor uses chargeable_days=2."""
        uid, tid = _make_user(app, "pilot1e@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        with app.app_context():
            db.session.add(
                AircraftBookingSettings(
                    aircraft_id=ac_id, hourly_rate=10.0, min_hours_per_day=25.0
                )
            )
            db.session.commit()
        _login(app, client, uid)
        client.post(
            f"/aircraft/{ac_id}/reservations/new",
            data={
                "start_dt": "2026-06-20T14:00",
                "end_dt": "2026-06-21T11:00",  # 21 h wall-clock, touches 2 days
            },
        )
        with app.app_context():
            res = Reservation.query.filter_by(aircraft_id=ac_id).first()
            assert res is not None
            # floor: 2 days x 25 h/day = 50 h > 21 h wall-clock
            assert float(res.estimated_cost) == 500.0

    def test_min_hours_per_day_unset_leaves_wall_clock_behaviour_unchanged(
        self, app, client
    ):
        uid, tid = _make_user(app, "pilot1f@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        with app.app_context():
            db.session.add(
                AircraftBookingSettings(aircraft_id=ac_id, hourly_rate=100.0)
            )
            db.session.commit()
        _login(app, client, uid)
        client.post(
            f"/aircraft/{ac_id}/reservations/new",
            data={
                "start_dt": "2026-06-20T09:00",
                "end_dt": "2026-06-20T11:00",  # 2 h, no per-day minimum configured
            },
        )
        with app.app_context():
            res = Reservation.query.filter_by(aircraft_id=ac_id).first()
            assert res is not None
            assert float(res.estimated_cost) == 200.0

    def test_no_manual_rate_falls_back_to_computed_rate(self, app, client):
        """With no manual booking rate configured, the estimate should be
        derived from the cost dashboard's wet rate (Phase 36)."""
        uid, tid = _make_user(app, "pilot2@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        _add_expense(app, ac_id, amount=400.0)
        _add_flight(app, ac_id, hobbs_start=0.0, hobbs_end=4.0)  # 400 / 4h = 100/h
        _login(app, client, uid)
        client.post(
            f"/aircraft/{ac_id}/reservations/new",
            data={
                "start_dt": "2026-06-20T09:00",
                "end_dt": "2026-06-20T11:00",  # 2 h
            },
        )
        with app.app_context():
            res = Reservation.query.filter_by(aircraft_id=ac_id).first()
            assert res is not None
            assert float(res.hourly_rate) == 100.0
            assert float(res.estimated_cost) == 200.0

    def test_mixed_cost_currencies_do_not_set_an_automatic_euro_rate(self, app, client):
        uid, tid = _make_user(app, "pilot3@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        _add_expense(app, ac_id, amount=120)
        _add_expense(app, ac_id, amount=60, currency="GBP")
        _add_flight(app, ac_id, hobbs_start=0, hobbs_end=4)
        _login(app, client, uid)
        page = client.get(f"/aircraft/{ac_id}/reservations/new").text
        assert "computed from the cost dashboard" not in page

    def test_manual_rate_takes_precedence_over_computed_rate(self, app, client):
        uid, tid = _make_user(app, "pilot3@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        with app.app_context():
            db.session.add(
                AircraftBookingSettings(aircraft_id=ac_id, hourly_rate=100.0)
            )
            db.session.commit()
        # Cost dashboard would compute a very different rate (300/h) — the
        # manually-set rate must still win.
        _add_expense(app, ac_id, amount=1200.0)
        _add_flight(app, ac_id, hobbs_start=0.0, hobbs_end=4.0)
        _login(app, client, uid)
        client.post(
            f"/aircraft/{ac_id}/reservations/new",
            data={
                "start_dt": "2026-06-20T09:00",
                "end_dt": "2026-06-20T11:00",
            },
        )
        with app.app_context():
            res = Reservation.query.filter_by(aircraft_id=ac_id).first()
            assert float(res.hourly_rate) == 100.0
            assert float(res.estimated_cost) == 200.0

    def test_no_manual_rate_and_no_history_leaves_cost_unset(self, app, client):
        uid, tid = _make_user(app, "pilot4@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        _login(app, client, uid)
        client.post(
            f"/aircraft/{ac_id}/reservations/new",
            data={
                "start_dt": "2026-06-20T09:00",
                "end_dt": "2026-06-20T11:00",
            },
        )
        with app.app_context():
            res = Reservation.query.filter_by(aircraft_id=ac_id).first()
            assert res is not None
            assert res.hourly_rate is None
            assert res.estimated_cost is None

    def test_new_reservation_form_shows_computed_rate_hint(self, app, client):
        uid, tid = _make_user(app, "pilot5@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        _add_expense(app, ac_id, amount=400.0)
        _add_flight(app, ac_id, hobbs_start=0.0, hobbs_end=4.0)
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/new")
        assert b"100.00" in r.data
        assert b"computed from the cost dashboard" in r.data


# ── Edit reservation ──────────────────────────────────────────────────────────


class TestEditReservation:
    def test_owner_can_edit_any_reservation(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        res_id = _make_reservation(app, ac_id, uid, status=ReservationStatus.PENDING)
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/{res_id}/edit")
        assert r.status_code == 200

    def test_pilot_can_edit_own_pending(self, app, client):
        uid, tid = _make_user(app, "pilot@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        res_id = _make_reservation(app, ac_id, uid, status=ReservationStatus.PENDING)
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/{res_id}/edit")
        assert r.status_code == 200

    def test_pilot_cannot_edit_confirmed_reservation(self, app, client):
        uid, tid = _make_user(app, "pilot@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        res_id = _make_reservation(app, ac_id, uid, status=ReservationStatus.CONFIRMED)
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/{res_id}/edit")
        assert r.status_code == 403

    def test_pilot_cannot_edit_other_pilots_reservation(self, app, client):
        uid, tid = _make_user(app, "pilot@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        with app.app_context():
            other = User(
                email="other@ex.com",
                password_hash=_pw_hash.hash("x"),
                is_active=True,
            )
            db.session.add(other)
            db.session.flush()
            db.session.add(TenantUser(user_id=other.id, tenant_id=tid, role=Role.PILOT))
            db.session.commit()
            other_id = other.id
        res_id = _make_reservation(
            app, ac_id, other_id, status=ReservationStatus.PENDING
        )
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/{res_id}/edit")
        assert r.status_code == 403

    def test_edit_nonexistent_reservation_returns_404(self, app, client):
        # Covers _get_reservation_or_404 abort(404) branch (line 51)
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/99999/edit")
        assert r.status_code == 404

    def test_post_updates_reservation(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        res_id = _make_reservation(app, ac_id, uid, status=ReservationStatus.PENDING)
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/{res_id}/edit",
            data={
                "start_dt": "2026-06-01T10:00",
                "end_dt": "2026-06-01T12:00",
                "notes": "Updated notes",
            },
        )
        assert r.status_code == 302
        with app.app_context():
            res = db.session.get(Reservation, res_id)
            assert res.notes == "Updated notes"


# ── Cancel reservation ────────────────────────────────────────────────────────


class TestCancelReservation:
    def test_pilot_can_cancel_own_reservation(self, app, client):
        uid, tid = _make_user(app, "pilot@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        res_id = _make_reservation(app, ac_id, uid, status=ReservationStatus.PENDING)
        _login(app, client, uid)
        r = client.post(f"/aircraft/{ac_id}/reservations/{res_id}/cancel")
        assert r.status_code == 302
        with app.app_context():
            res = db.session.get(Reservation, res_id)
            assert res.status == ReservationStatus.CANCELLED

    def test_cancel_already_cancelled_shows_warning(self, app, client):
        uid, tid = _make_user(app, "pilot@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        res_id = _make_reservation(app, ac_id, uid, status=ReservationStatus.CANCELLED)
        _login(app, client, uid)
        r = client.post(f"/aircraft/{ac_id}/reservations/{res_id}/cancel")
        assert r.status_code == 302

    def test_other_pilot_cannot_cancel(self, app, client):
        uid, tid = _make_user(app, "pilot@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _grant_access(app, uid, ac_id)
        with app.app_context():
            other = User(
                email="other@ex.com",
                password_hash=_pw_hash.hash("x"),
                is_active=True,
            )
            db.session.add(other)
            db.session.flush()
            db.session.add(TenantUser(user_id=other.id, tenant_id=tid, role=Role.PILOT))
            db.session.commit()
            other_id = other.id
        res_id = _make_reservation(
            app, ac_id, other_id, status=ReservationStatus.PENDING
        )
        _login(app, client, uid)
        r = client.post(f"/aircraft/{ac_id}/reservations/{res_id}/cancel")
        assert r.status_code == 403


# ── Confirm / decline (owner) ─────────────────────────────────────────────────


class TestConfirmDeclineReservation:
    def test_owner_can_confirm_pending(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        res_id = _make_reservation(app, ac_id, uid, status=ReservationStatus.PENDING)
        _login(app, client, uid)
        r = client.post(f"/aircraft/{ac_id}/reservations/{res_id}/confirm")
        assert r.status_code == 302
        with app.app_context():
            res = db.session.get(Reservation, res_id)
            assert res.status == ReservationStatus.CONFIRMED

    def test_confirm_non_pending_shows_warning(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        res_id = _make_reservation(app, ac_id, uid, status=ReservationStatus.CONFIRMED)
        _login(app, client, uid)
        r = client.post(f"/aircraft/{ac_id}/reservations/{res_id}/confirm")
        assert r.status_code == 302

    def test_owner_can_decline_pending(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        res_id = _make_reservation(app, ac_id, uid, status=ReservationStatus.PENDING)
        _login(app, client, uid)
        r = client.post(f"/aircraft/{ac_id}/reservations/{res_id}/decline")
        assert r.status_code == 302
        with app.app_context():
            res = db.session.get(Reservation, res_id)
            assert res.status == ReservationStatus.CANCELLED

    def test_decline_non_pending_shows_warning(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        res_id = _make_reservation(app, ac_id, uid, status=ReservationStatus.CONFIRMED)
        _login(app, client, uid)
        r = client.post(f"/aircraft/{ac_id}/reservations/{res_id}/decline")
        assert r.status_code == 302

    def test_pilot_cannot_confirm(self, app, client):
        uid, tid = _make_user(app, "pilot@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        res_id = _make_reservation(app, ac_id, uid, status=ReservationStatus.PENDING)
        _login(app, client, uid)
        r = client.post(f"/aircraft/{ac_id}/reservations/{res_id}/confirm")
        assert r.status_code == 403

    def test_pilot_cannot_decline(self, app, client):
        uid, tid = _make_user(app, "pilot@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        res_id = _make_reservation(app, ac_id, uid, status=ReservationStatus.PENDING)
        _login(app, client, uid)
        r = client.post(f"/aircraft/{ac_id}/reservations/{res_id}/decline")
        assert r.status_code == 403

    def test_safe_next_url_is_used(self, app, client):
        """routes.py:38 — a relative next URL is honoured."""
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        res_id = _make_reservation(app, ac_id, uid, status=ReservationStatus.PENDING)
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/{res_id}/confirm",
            data={"next": "/dashboard"},
        )
        assert r.status_code == 302
        assert r.headers["Location"].endswith("/dashboard")

    def test_unsafe_next_url_falls_back_to_calendar(self, app, client):
        """routes.py:39 — absolute/protocol-relative next URLs are rejected."""
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        res_id = _make_reservation(app, ac_id, uid, status=ReservationStatus.PENDING)
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/{res_id}/confirm",
            data={"next": "//evil.com/phish"},
        )
        assert r.status_code == 302
        assert "evil.com" not in r.headers["Location"]

    def test_scheme_relative_next_url_falls_back(self, app, client):
        """ "///evil.com" (and "//evil.com") parse with no host but browsers
        go to that site: never used as a redirect target."""
        from reservations.routes import _safe_next  # pyright: ignore[reportMissingImports]

        assert _safe_next("///evil.com", "/home") == "/home"
        assert _safe_next("/calendar?x=1", "/home") == "/calendar?x=1"

    def test_next_url_with_malformed_ipv6_bracket_falls_back(self, app, client):
        """routes.py:56 — urlparse() raises ValueError on "//[" (invalid IPv6-bracket
        syntax); this must fall back to the calendar instead of 500ing. Found by the
        fuzz/fuzz_safe_next.py Atheris harness."""
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        res_id = _make_reservation(app, ac_id, uid, status=ReservationStatus.PENDING)
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/{res_id}/confirm",
            data={"next": "//["},
        )
        assert r.status_code == 302
        assert "[" not in r.headers["Location"]

    def test_next_without_leading_slash_falls_back(self, app, client):
        """routes.py:39 — a next URL without a leading slash is rejected (no open redirect via bare hostname)."""
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        res_id = _make_reservation(app, ac_id, uid, status=ReservationStatus.PENDING)
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/{res_id}/confirm",
            data={"next": "evil.com/path"},
        )
        assert r.status_code == 302
        assert "evil.com" not in r.headers["Location"]


# ── Conflict detection ────────────────────────────────────────────────────────


class TestConflictDetection:
    def _make_confirmed(self, app, ac_id, uid, start, end):
        return _make_reservation(
            app, ac_id, uid, start=start, end=end, status=ReservationStatus.CONFIRMED
        )

    def test_confirm_with_overlap_rejected(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        # Existing confirmed reservation 09:00–11:00
        self._make_confirmed(app, ac_id, uid, "2026-06-10T09:00", "2026-06-10T11:00")
        # New pending that overlaps (10:00–12:00)
        pending_id = _make_reservation(
            app,
            ac_id,
            uid,
            start="2026-06-10T10:00",
            end="2026-06-10T12:00",
            status=ReservationStatus.PENDING,
        )
        _login(app, client, uid)
        r = client.post(f"/aircraft/{ac_id}/reservations/{pending_id}/confirm")
        assert r.status_code == 302
        with app.app_context():
            res = db.session.get(Reservation, pending_id)
            assert res.status == ReservationStatus.PENDING  # not confirmed

    def test_confirm_adjacent_reservation_ok(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        # Existing confirmed 09:00–11:00
        self._make_confirmed(app, ac_id, uid, "2026-06-10T09:00", "2026-06-10T11:00")
        # Adjacent (starts exactly when first ends — no overlap)
        pending_id = _make_reservation(
            app,
            ac_id,
            uid,
            start="2026-06-10T11:00",
            end="2026-06-10T13:00",
            status=ReservationStatus.PENDING,
        )
        _login(app, client, uid)
        r = client.post(f"/aircraft/{ac_id}/reservations/{pending_id}/confirm")
        assert r.status_code == 302
        with app.app_context():
            res = db.session.get(Reservation, pending_id)
            assert res.status == ReservationStatus.CONFIRMED

    def test_editing_existing_does_not_conflict_with_itself(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        res_id = _make_reservation(
            app,
            ac_id,
            uid,
            start="2026-06-10T09:00",
            end="2026-06-10T11:00",
            status=ReservationStatus.CONFIRMED,
        )
        # Confirm the one that's already confirmed with itself — should pass via exclude_id
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/{res_id}/edit",
            data={
                "start_dt": "2026-06-10T09:00",
                "end_dt": "2026-06-10T12:00",
                "notes": "",
            },
        )
        assert r.status_code == 302


# ── Booking settings ──────────────────────────────────────────────────────────


class TestBookingSettings:
    def test_owner_can_view_settings(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/settings")
        assert r.status_code == 200

    def test_pilot_cannot_view_settings(self, app, client):
        uid, tid = _make_user(app, "pilot@ex.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/settings")
        assert r.status_code == 403

    def test_save_settings_creates_record(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/settings",
            data={
                "min_booking_hours": "1.5",
                "max_booking_hours": "8.0",
                "hourly_rate": "145.00",
            },
        )
        assert r.status_code == 302
        with app.app_context():
            s = AircraftBookingSettings.query.filter_by(aircraft_id=ac_id).first()
            assert s is not None
            assert float(s.min_booking_hours) == 1.5
            assert float(s.max_booking_hours) == 8.0
            assert float(s.hourly_rate) == 145.0

    def test_save_settings_updates_existing(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        with app.app_context():
            db.session.add(
                AircraftBookingSettings(aircraft_id=ac_id, hourly_rate=100.0)
            )
            db.session.commit()
        _login(app, client, uid)
        client.post(
            f"/aircraft/{ac_id}/reservations/settings",
            data={
                "hourly_rate": "200.00",
            },
        )
        with app.app_context():
            s = AircraftBookingSettings.query.filter_by(aircraft_id=ac_id).first()
            assert float(s.hourly_rate) == 200.0

    def test_invalid_min_rejected(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/settings",
            data={
                "min_booking_hours": "-1",
            },
        )
        assert r.status_code == 200  # re-renders form with error

    def test_invalid_max_rejected(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/settings",
            data={
                "max_booking_hours": "-2",
            },
        )
        assert r.status_code == 200

    def test_min_exceeds_max_rejected(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/settings",
            data={
                "min_booking_hours": "8",
                "max_booking_hours": "4",
            },
        )
        assert r.status_code == 200

    def test_negative_rate_rejected(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/settings",
            data={
                "hourly_rate": "-10",
            },
        )
        assert r.status_code == 200

    def test_blank_fields_saves_none(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/settings",
            data={
                "min_booking_hours": "",
                "max_booking_hours": "",
                "hourly_rate": "",
            },
        )
        assert r.status_code == 302
        with app.app_context():
            s = AircraftBookingSettings.query.filter_by(aircraft_id=ac_id).first()
            assert s is not None
            assert s.min_booking_hours is None
            assert s.max_booking_hours is None
            assert s.hourly_rate is None

    def test_new_settings_row_defaults_to_engine_time_and_wet(self, app):
        """A freshly-created AircraftBookingSettings row (as after the 37b
        migration backfill) defaults to engine_time/wet."""
        _uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        with app.app_context():
            s = AircraftBookingSettings(aircraft_id=ac_id)
            db.session.add(s)
            db.session.commit()
            assert s.rate_basis == RateBasis.ENGINE_TIME
            assert s.rate_type == RateType.WET

    def test_save_settings_round_trips_rate_terms(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/settings",
            data={
                "rate_basis": RateBasis.FLIGHT_TIME,
                "rate_type": RateType.DRY,
                "min_hours_per_day": "2.5",
            },
        )
        assert r.status_code == 302
        with app.app_context():
            s = AircraftBookingSettings.query.filter_by(aircraft_id=ac_id).first()
            assert s.rate_basis == RateBasis.FLIGHT_TIME
            assert s.rate_type == RateType.DRY
            assert float(s.min_hours_per_day) == 2.5

    def test_invalid_rate_basis_rejected(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/settings",
            data={"rate_basis": "not-a-basis"},
        )
        assert r.status_code == 200
        with app.app_context():
            assert (
                AircraftBookingSettings.query.filter_by(aircraft_id=ac_id).first()
                is None
            )

    def test_invalid_rate_type_rejected(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/settings",
            data={"rate_type": "not-a-type"},
        )
        assert r.status_code == 200
        with app.app_context():
            assert (
                AircraftBookingSettings.query.filter_by(aircraft_id=ac_id).first()
                is None
            )

    def test_negative_min_hours_per_day_rejected(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/settings",
            data={"min_hours_per_day": "-1"},
        )
        assert r.status_code == 200
        with app.app_context():
            assert (
                AircraftBookingSettings.query.filter_by(aircraft_id=ac_id).first()
                is None
            )

    def test_non_numeric_field_rejected_without_creating_settings(self, app, client):
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.post(
            f"/aircraft/{ac_id}/reservations/settings",
            data={
                "min_booking_hours": "abc",
                "max_booking_hours": "xyz",
                "hourly_rate": "!!!",
            },
        )
        assert r.status_code == 200
        with app.app_context():
            s = AircraftBookingSettings.query.filter_by(aircraft_id=ac_id).first()
            assert s is None

    def test_missing_rate_fields_default_to_engine_time_wet(self, app, client):
        """A raw POST omitting rate_basis/rate_type (e.g. an old cached form)
        falls back to the model defaults rather than being rejected — a real
        <select>/<radio> always submits a value, so only a genuinely
        malformed non-empty value should be treated as invalid."""
        uid, tid = _make_user(app, "owner1h@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.post(f"/aircraft/{ac_id}/reservations/settings", data={})
        assert r.status_code == 302
        with app.app_context():
            s = AircraftBookingSettings.query.filter_by(aircraft_id=ac_id).first()
            assert s is not None
            assert s.rate_basis == "engine_time"
            assert s.rate_type == "wet"

    def test_settings_shows_computed_rate_hint_when_no_manual_rate(self, app, client):
        uid, tid = _make_user(app, "owner2@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        _add_expense(app, ac_id, amount=400.0)
        _add_flight(app, ac_id, hobbs_start=0.0, hobbs_end=4.0)  # 100/h
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/settings")
        assert b"100.00" in r.data
        assert b"computed cost-dashboard rate" in r.data

    def test_settings_no_computed_rate_hint_without_history(self, app, client):
        uid, tid = _make_user(app, "owner3@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/settings")
        assert b"Leave blank to disable cost estimation" in r.data

    def test_settings_shows_divergence_warning_beyond_threshold(self, app, client):
        uid, tid = _make_user(app, "owner4@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        with app.app_context():
            db.session.add(
                AircraftBookingSettings(aircraft_id=ac_id, hourly_rate=200.0)
            )
            db.session.commit()
        # Computed rate is 100/h — manual (200) is 100% higher, well past 10%.
        _add_expense(app, ac_id, amount=400.0)
        _add_flight(app, ac_id, hobbs_start=0.0, hobbs_end=4.0)
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/settings")
        assert b"differs from the computed" in r.data

    def test_settings_no_divergence_warning_within_threshold(self, app, client):
        uid, tid = _make_user(app, "owner5@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        with app.app_context():
            db.session.add(
                AircraftBookingSettings(aircraft_id=ac_id, hourly_rate=105.0)
            )
            db.session.commit()
        # Computed rate is 100/h — manual (105) is only 5% higher, within 10%.
        _add_expense(app, ac_id, amount=400.0)
        _add_flight(app, ac_id, hobbs_start=0.0, hobbs_end=4.0)
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/settings")
        assert b"differs from the computed" not in r.data

    def test_settings_no_divergence_warning_at_exact_10_percent(self, app, client):
        """Pin the <= boundary: a manual rate exactly RATE_DIVERGENCE_WARN_PCT
        (10%) above the computed rate must NOT warn (only strictly beyond
        10% should)."""
        uid, tid = _make_user(app, "owner5b@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        with app.app_context():
            db.session.add(
                AircraftBookingSettings(aircraft_id=ac_id, hourly_rate=110.0)
            )
            db.session.commit()
        # Computed rate is 100/h — manual (110) is exactly 10% higher.
        _add_expense(app, ac_id, amount=400.0)
        _add_flight(app, ac_id, hobbs_start=0.0, hobbs_end=4.0)
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/settings")
        assert b"differs from the computed" not in r.data

    def test_settings_no_divergence_warning_without_computed_data(self, app, client):
        uid, tid = _make_user(app, "owner7@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        with app.app_context():
            db.session.add(
                AircraftBookingSettings(aircraft_id=ac_id, hourly_rate=150.0)
            )
            db.session.commit()
        # No expenses/flights at all — no computed rate to compare against.
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/settings")
        assert b"differs from the computed" not in r.data

    def test_settings_no_divergence_warning_without_manual_rate(self, app, client):
        uid, tid = _make_user(app, "owner6@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        _add_expense(app, ac_id, amount=400.0)
        _add_flight(app, ac_id, hobbs_start=0.0, hobbs_end=4.0)
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/settings")
        assert b"differs from the computed" not in r.data


# ── _chargeable_days ──────────────────────────────────────────────────────────


class TestChargeableDays:
    def test_same_day_booking_touches_one_day(self):
        from reservations.routes import (
            _chargeable_days,  # pyright: ignore[reportMissingImports]
        )

        start = datetime(2026, 6, 20, 9, 0, tzinfo=UTC)
        end = datetime(2026, 6, 20, 11, 0, tzinfo=UTC)
        assert _chargeable_days(start, end) == 1

    def test_overnight_booking_touches_two_days(self):
        from reservations.routes import (
            _chargeable_days,  # pyright: ignore[reportMissingImports]
        )

        start = datetime(2026, 6, 20, 14, 0, tzinfo=UTC)
        end = datetime(2026, 6, 21, 11, 0, tzinfo=UTC)
        assert _chargeable_days(start, end) == 2

    def test_ending_exactly_at_midnight_does_not_touch_the_next_day(self):
        """The interval is half-open [start, end) — a booking ending exactly
        at 00:00 the next day never touches any moment of that next day."""
        from reservations.routes import (
            _chargeable_days,  # pyright: ignore[reportMissingImports]
        )

        start = datetime(2026, 6, 20, 23, 0, tzinfo=UTC)
        end = datetime(2026, 6, 21, 0, 0, tzinfo=UTC)
        assert _chargeable_days(start, end) == 1

    def test_ending_one_minute_past_midnight_touches_the_next_day(self):
        from reservations.routes import (
            _chargeable_days,  # pyright: ignore[reportMissingImports]
        )

        start = datetime(2026, 6, 20, 23, 0, tzinfo=UTC)
        end = datetime(2026, 6, 21, 0, 1, tzinfo=UTC)
        assert _chargeable_days(start, end) == 2


# ── Reservation model ─────────────────────────────────────────────────────────


class TestReservationModel:
    def test_duration_hours(self, app):
        with app.app_context():
            r = Reservation(
                aircraft_id=1,
                pilot_user_id=None,
                start_dt=datetime(2026, 6, 1, 9, 0, tzinfo=UTC),
                end_dt=datetime(2026, 6, 1, 11, 30, tzinfo=UTC),
                status=ReservationStatus.PENDING,
            )
            assert r.duration_hours == 2.5

    def test_reservation_status_values(self, app):
        assert ReservationStatus.PENDING.value == "pending"
        assert ReservationStatus.CONFIRMED.value == "confirmed"
        assert ReservationStatus.CANCELLED.value == "cancelled"

    def test_spanning_reservation_appears_on_each_day(self, app, client):
        """A multi-day reservation should show on each calendar day it spans."""
        uid, tid = _make_user(app, "owner@ex.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid)
        _make_reservation(
            app,
            ac_id,
            uid,
            start="2026-06-01T18:00",
            end="2026-06-02T12:00",
            status=ReservationStatus.CONFIRMED,
        )
        _login(app, client, uid)
        r = client.get(f"/aircraft/{ac_id}/reservations/?year=2026&month=6")
        assert r.status_code == 200
        # Both days should contain the chip — just check the page has content
        assert b"18:00" in r.data


# ── Fleet reservations overview ───────────────────────────────────────────────


class TestFleetReservations:
    """Cover reservations/routes.py lines 109-177 (fleet_reservations view)."""

    def test_requires_login(self, app, client):
        r = client.get("/reservations/fleet/")
        assert r.status_code == 302

    def test_pilot_cannot_access_fleet(self, app, client):
        uid, _tid = _make_user(app, "pilot@fleet.test", role=Role.PILOT)
        _login(app, client, uid)
        r = client.get("/reservations/fleet/")
        assert r.status_code == 403

    def test_admin_can_access_fleet(self, app, client):
        uid, tid = _make_user(app, "admin@fleet.test")
        _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.get("/reservations/fleet/")
        assert r.status_code == 200

    def test_fleet_empty_state(self, app, client):
        uid, tid = _make_user(app, "admin@fleet2.test")
        _make_aircraft(app, tid)
        _login(app, client, uid)
        r = client.get("/reservations/fleet/")
        assert r.status_code == 200
        assert b"No reservations yet" in r.data

    def test_owner_with_specific_access_sees_only_granted_aircraft(self, app, client):
        """Lines 116-125 — OWNER without UserAllAircraftAccess is filtered to
        UserAircraftAccess rows."""
        uid, tid = _make_user(app, "owner@fleet.test", role=Role.OWNER)
        ac1_id = _make_aircraft(app, tid, reg="OO-FL1")
        _make_aircraft(app, tid, reg="OO-FL2")
        # Grant owner access only to ac1
        with app.app_context():
            db.session.add(UserAircraftAccess(user_id=uid, aircraft_id=ac1_id))
            db.session.commit()
        # Relative to today: the fleet page only shows reservations around now.
        day = (_date.today() + timedelta(days=1)).isoformat()
        _make_reservation(
            app,
            ac1_id,
            uid,
            start=f"{day}T09:00",
            end=f"{day}T11:00",
            status=ReservationStatus.CONFIRMED,
        )
        _login(app, client, uid)
        r = client.get("/reservations/fleet/")
        assert r.status_code == 200
        assert b"OO-FL1" in r.data
        assert b"OO-FL2" not in r.data

    def test_owner_with_all_planes_access_sees_full_fleet(self, app, client):
        """Owner with UserAllAircraftAccess bypasses the per-aircraft filter."""
        uid, tid = _make_user(app, "owner2@fleet.test", role=Role.OWNER)
        ac1_id = _make_aircraft(app, tid, reg="OO-AP1")
        ac2_id = _make_aircraft(app, tid, reg="OO-AP2")
        with app.app_context():
            db.session.add(UserAllAircraftAccess(user_id=uid, tenant_id=tid))
            db.session.commit()
        first_day = (_date.today() + timedelta(days=1)).isoformat()
        second_day = (_date.today() + timedelta(days=2)).isoformat()
        _make_reservation(
            app,
            ac1_id,
            uid,
            start=f"{first_day}T09:00",
            end=f"{first_day}T11:00",
            status=ReservationStatus.CONFIRMED,
        )
        _make_reservation(
            app,
            ac2_id,
            uid,
            start=f"{second_day}T09:00",
            end=f"{second_day}T11:00",
            status=ReservationStatus.CONFIRMED,
        )
        _login(app, client, uid)
        r = client.get("/reservations/fleet/")
        assert r.status_code == 200
        assert b"OO-AP1" in r.data
        assert b"OO-AP2" in r.data

    def test_overlapping_confirmed_reservations_flagged(self, app, client):
        """Lines 154-158 — two overlapping CONFIRMED reservations get Overlap
        badge. Must use a date in the future relative to whenever the test
        runs: the fleet view's Overlap badge is only rendered in the
        "Upcoming" table section (fleet.html), never in "Past" — a fixed
        past-tense literal date here would silently stop exercising the
        overlap badge at all once the calendar rolled past it (as happened
        with a hardcoded 2026-09-10, caught 2026-09-11)."""
        uid, tid = _make_user(app, "admin@overlap.test")
        ac_id = _make_aircraft(app, tid)
        tomorrow = (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%d")
        _make_reservation(
            app,
            ac_id,
            uid,
            start=f"{tomorrow}T09:00",
            end=f"{tomorrow}T12:00",
            status=ReservationStatus.CONFIRMED,
        )
        _make_reservation(
            app,
            ac_id,
            uid,
            start=f"{tomorrow}T11:00",
            end=f"{tomorrow}T14:00",
            status=ReservationStatus.CONFIRMED,
        )
        _login(app, client, uid)
        r = client.get("/reservations/fleet/")
        assert r.status_code == 200
        assert b"Overlap" in r.data

    def test_past_confirmed_no_flight_shows_badge(self, app, client):
        """Lines 162-173 — past CONFIRMED reservation with no Flight gets badge."""
        uid, tid = _make_user(app, "admin@noflight.test")
        ac_id = _make_aircraft(app, tid)
        five_days_ago = datetime.now(UTC) - timedelta(days=5)
        with app.app_context():
            db.session.add(
                Reservation(
                    aircraft_id=ac_id,
                    pilot_user_id=uid,
                    start_dt=five_days_ago,
                    end_dt=five_days_ago + timedelta(hours=2),
                    status=ReservationStatus.CONFIRMED,
                )
            )
            db.session.commit()
        _login(app, client, uid)
        r = client.get("/reservations/fleet/")
        assert r.status_code == 200
        assert b"No flight logged" in r.data

    def test_past_confirmed_with_matching_flight_no_badge(self, app, client):
        """Lines 162-173 — past CONFIRMED reservation WITH a Flight: no badge."""
        uid, tid = _make_user(app, "admin@withflight.test")
        ac_id = _make_aircraft(app, tid)
        five_days_ago = _date.today() - timedelta(days=5)
        five_days_ago_dt = datetime(
            five_days_ago.year,
            five_days_ago.month,
            five_days_ago.day,
            9,
            0,
            tzinfo=UTC,
        )
        with app.app_context():
            db.session.add(
                Reservation(
                    aircraft_id=ac_id,
                    pilot_user_id=uid,
                    start_dt=five_days_ago_dt,
                    end_dt=five_days_ago_dt + timedelta(hours=2),
                    status=ReservationStatus.CONFIRMED,
                )
            )
            db.session.add(
                Flight(
                    aircraft_id=ac_id,
                    date=five_days_ago,
                    departure_icao="EBOS",
                    arrival_icao="EHRD",
                    flight_time=2.0,
                    landing_count=1,
                )
            )
            db.session.commit()
        _login(app, client, uid)
        r = client.get("/reservations/fleet/")
        assert r.status_code == 200
        assert b"No flight logged" not in r.data

    def test_expired_pending_shown_as_expired(self, app, client):
        """Past PENDING reservation (within 60 days) shows 'Expired' pill."""
        uid, tid = _make_user(app, "admin@expired.test")
        ac_id = _make_aircraft(app, tid)
        ten_days_ago = datetime.now(UTC) - timedelta(days=10)
        with app.app_context():
            db.session.add(
                Reservation(
                    aircraft_id=ac_id,
                    pilot_user_id=uid,
                    start_dt=ten_days_ago,
                    end_dt=ten_days_ago + timedelta(hours=2),
                    status=ReservationStatus.PENDING,
                )
            )
            db.session.commit()
        _login(app, client, uid)
        r = client.get("/reservations/fleet/")
        assert r.status_code == 200
        assert b"Expired" in r.data

    def test_very_old_pending_excluded_from_list(self, app, client):
        """PENDING reservations older than 60 days are excluded entirely."""
        uid, tid = _make_user(app, "admin@oldpending.test")
        ac_id = _make_aircraft(app, tid)
        ninety_days_ago = datetime.now(UTC) - timedelta(days=90)
        with app.app_context():
            db.session.add(
                Reservation(
                    aircraft_id=ac_id,
                    pilot_user_id=uid,
                    start_dt=ninety_days_ago,
                    end_dt=ninety_days_ago + timedelta(hours=2),
                    status=ReservationStatus.PENDING,
                )
            )
            db.session.commit()
        _login(app, client, uid)
        r = client.get("/reservations/fleet/")
        assert r.status_code == 200
        assert b"No reservations yet" in r.data


# ── Notification dispatch exception resilience ────────────────────────────────


class TestReservationNotificationExceptions:
    """Verify that a failing dispatch() call is silently caught by all three routes."""

    def test_cancel_dispatch_exception_swallowed(self, app, client):
        from unittest.mock import patch

        uid, tid = _make_user(app, "pilot@notif-cancel.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid, "OO-NOTIF-C")
        _grant_access(app, uid, ac_id)
        res_id = _make_reservation(app, ac_id, uid, status=ReservationStatus.PENDING)
        _login(app, client, uid)
        with patch(
            "services.notification_service.dispatch", side_effect=RuntimeError("fail")
        ):
            r = client.post(f"/aircraft/{ac_id}/reservations/{res_id}/cancel")
        assert r.status_code == 302

    def test_confirm_dispatch_exception_swallowed(self, app, client):
        from unittest.mock import patch

        uid, tid = _make_user(app, "owner@notif-confirm.com", role=Role.OWNER)
        ac_id = _make_aircraft(app, tid, "OO-NOTIF-F")
        res_id = _make_reservation(app, ac_id, uid, status=ReservationStatus.PENDING)
        _login(app, client, uid)
        with patch(
            "services.notification_service.dispatch", side_effect=RuntimeError("fail")
        ):
            r = client.post(f"/aircraft/{ac_id}/reservations/{res_id}/confirm")
        assert r.status_code == 302

    def test_new_reservation_dispatch_exception_swallowed(self, app, client):
        from unittest.mock import patch

        uid, tid = _make_user(app, "pilot@notif-new.com", role=Role.PILOT)
        ac_id = _make_aircraft(app, tid, "OO-NOTIF-N")
        _grant_access(app, uid, ac_id)
        _login(app, client, uid)
        with patch(
            "services.notification_service.dispatch", side_effect=RuntimeError("fail")
        ):
            r = client.post(
                f"/aircraft/{ac_id}/reservations/new",
                data={
                    "start_dt": "2026-09-01T10:00",
                    "end_dt": "2026-09-01T12:00",
                },
            )
        assert r.status_code == 302


def test_a_booking_cannot_be_checked_out_before_its_day(app, client):
    """The detail page offers check-out from the booking's day on; the
    check-out itself now refuses earlier days too."""
    from models import DispatchRecord  # pyright: ignore[reportMissingImports]

    uid, tid = _make_user(app, "owner@ex.com")
    ac_id = _make_aircraft(app, tid)
    res_id = _make_reservation(
        app,
        ac_id,
        uid,
        start="2030-06-01T09:00",
        end="2030-06-01T11:00",
        status=ReservationStatus.CONFIRMED,
    )
    _login(app, client, uid)
    resp = client.post(
        f"/aircraft/{ac_id}/reservations/{res_id}/checkout",
        data={"hobbs_out": "100"},
        follow_redirects=True,
    )
    assert b"checked out from its day on" in resp.data
    with app.app_context():
        assert DispatchRecord.query.filter_by(reservation_id=res_id).count() == 0


def test_hangar_zone_booking_round_trip(app, client) -> None:
    from models import AppSetting

    uid, tid = _make_user(app, "hangar-time@example.com")
    aircraft_id = _make_aircraft(app, tid)
    _login(app, client, uid)
    denied = client.post("/config/time-zone", data={"hangar_time_zone": "UTC"})
    assert denied.status_code == 403
    with app.app_context():
        db.session.get(User, uid).is_instance_admin = True
        db.session.commit()

    invalid = client.post(
        "/config/time-zone", data={"hangar_time_zone": "../bad"}, follow_redirects=True
    )
    assert b"Enter a valid IANA time zone" in invalid.data
    saved = client.post(
        "/config/time-zone",
        data={"hangar_time_zone": "Europe/Brussels"},
        follow_redirects=True,
    )
    assert b"Hangar time zone saved" in saved.data
    url = f"/aircraft/{aircraft_id}/reservations"
    gap = client.post(
        f"{url}/new",
        data={"start_dt": "2027-03-28T02:30", "end_dt": "2027-03-28T04:30"},
    )
    assert b"outside the clock-change period" in gap.data
    assert b"2027-03-28T02:30" in gap.data

    booked = client.post(
        f"{url}/new",
        data={"start_dt": "2027-06-01T00:30", "end_dt": "2027-06-01T01:30"},
    )
    assert booked.status_code == 302
    with app.app_context():
        assert db.session.get(AppSetting, "hangar_time_zone").value == "Europe/Brussels"
        reservation = Reservation.query.filter_by(aircraft_id=aircraft_id).one()
        reservation_id = reservation.id
        assert reservation.start_dt.replace(tzinfo=UTC) == datetime(
            2027, 5, 31, 22, 30, tzinfo=UTC
        )
    edit = client.get(f"{url}/{reservation_id}/edit")
    assert b"2027-06-01T00:30" in edit.data
    may = client.get(f"{url}/?year=2027&month=5")
    june = client.get(f"{url}/?year=2027&month=6")
    assert b"00:30" not in may.data
    assert b"00:30" in june.data


def test_hangar_today_and_dst_edge_cases(app, monkeypatch) -> None:
    from models import AppSetting
    from services import hangar_time

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 31, 23, 30, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(hangar_time, "datetime", FixedClock)
    assert hangar_time.hangar_today().isoformat() == "2026-12-31"
    with app.app_context():
        db.session.add(AppSetting(key="hangar_time_zone", value="Europe/Brussels"))
        db.session.commit()
        assert hangar_time.hangar_today().isoformat() == "2027-01-01"
        assert hangar_time.booking_time("not a time") is None
        assert hangar_time.booking_time("2026-10-25T02:30+02:00") is None
        assert hangar_time.booking_time("2026-10-25T02:30") is None
        recorded = datetime(2026, 10, 25, 1, 30, tzinfo=UTC)
        assert hangar_time.booking_time("2026-10-25T02:30", recorded) == recorded
        assert hangar_time.booking_time("0001-01-01T00:00") is None
        db.session.get(AppSetting, "hangar_time_zone").value = "invalid"
        db.session.commit()
    with app.app_context():
        assert hangar_time.hangar_zone().key == "UTC"
