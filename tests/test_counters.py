"""
Tests for counter properties and aircraft logbook settings.

Verifies that:
- total_engine_hours uses engine time counter
- total_flight_hours uses flight time counter
- MaintenanceTrigger.status() uses engine hours correctly
- Aircraft settings (has_flight_counter, flight_counter_offset) persist
"""

from datetime import date, time

import pw_hash as _pw_hash  # pyright: ignore[reportMissingImports]
from models import (
    Aircraft,
    Flight,
    MaintenanceTrigger,
    Role,
    Tenant,
    TenantUser,
    TriggerType,
    User,
    db,
)  # pyright: ignore[reportMissingImports]


def _create_user_and_tenant(app, email="test@example.com"):
    with app.app_context():
        tenant = Tenant(name="Test Hangar")
        db.session.add(tenant)
        db.session.flush()
        user = User(
            email=email,
            password_hash=_pw_hash.hash("pw"),
            is_active=True,
        )
        db.session.add(user)
        db.session.flush()
        db.session.add(
            TenantUser(user_id=user.id, tenant_id=tenant.id, role=Role.ADMIN)
        )
        db.session.commit()
        return user.id, tenant.id


def _login(app, client, email="test@example.com"):
    with app.app_context():
        uid = User.query.filter_by(email=email).first().id
    with client.session_transaction() as sess:
        sess["user_id"] = uid
    return uid


class TestCounterProperties:
    def test_total_engine_hours_uses_engine_counter(self, app):
        with app.app_context():
            tenant = Tenant(name="T1")
            db.session.add(tenant)
            db.session.flush()
            ac = Aircraft(
                tenant_id=tenant.id, registration="OO-T1", make="X", model="X"
            )
            db.session.add(ac)
            db.session.flush()
            db.session.add(
                Flight(
                    aircraft_id=ac.id,
                    date=date(2024, 1, 1),
                    departure_icao="EBOS",
                    arrival_icao="EBBR",
                    flight_time_counter_start=100.0,
                    flight_time_counter_end=101.5,
                    engine_time_counter_start=500.0,
                    engine_time_counter_end=501.3,
                )
            )
            db.session.commit()
            ac = db.session.get(Aircraft, ac.id)
            assert ac.total_engine_hours == 501.3
            assert ac.total_flight_hours == 101.5

    def test_total_engine_hours_none_when_no_engine_counter(self, app):
        with app.app_context():
            tenant = Tenant(name="T2")
            db.session.add(tenant)
            db.session.flush()
            ac = Aircraft(
                tenant_id=tenant.id, registration="OO-T2", make="X", model="X"
            )
            db.session.add(ac)
            db.session.flush()
            db.session.add(
                Flight(
                    aircraft_id=ac.id,
                    date=date(2024, 1, 1),
                    departure_icao="EBOS",
                    arrival_icao="EBBR",
                    flight_time_counter_start=100.0,
                    flight_time_counter_end=101.5,
                )
            )
            db.session.commit()
            ac = db.session.get(Aircraft, ac.id)
            assert ac.total_engine_hours is None
            assert ac.total_flight_hours == 101.5

    def test_total_flight_hours_none_when_no_flights(self, app):
        with app.app_context():
            tenant = Tenant(name="T3")
            db.session.add(tenant)
            db.session.flush()
            ac = Aircraft(
                tenant_id=tenant.id, registration="OO-T3", make="X", model="X"
            )
            db.session.add(ac)
            db.session.commit()
            ac = db.session.get(Aircraft, ac.id)
            assert ac.total_engine_hours is None
            assert ac.total_flight_hours is None


class TestEngineHoursByIdBulkQuery:
    """Aircraft.engine_hours_by_id computes fleet totals in one aggregate query."""

    def test_bulk_totals_match_per_aircraft_properties(self, app):
        with app.app_context():
            tenant = Tenant(name="TB1")
            db.session.add(tenant)
            db.session.flush()
            flown = Aircraft(
                tenant_id=tenant.id, registration="OO-B1", make="X", model="X"
            )
            no_counter = Aircraft(
                tenant_id=tenant.id, registration="OO-B2", make="X", model="X"
            )
            no_flights = Aircraft(
                tenant_id=tenant.id, registration="OO-B3", make="X", model="X"
            )
            db.session.add_all([flown, no_counter, no_flights])
            db.session.flush()
            db.session.add_all(
                [
                    Flight(
                        aircraft_id=flown.id,
                        date=date(2024, 1, 1),
                        departure_icao="EBOS",
                        arrival_icao="EBBR",
                        engine_time_counter_start=500.0,
                        engine_time_counter_end=501.3,
                    ),
                    Flight(
                        aircraft_id=flown.id,
                        date=date(2024, 1, 2),
                        departure_icao="EBBR",
                        arrival_icao="EBOS",
                        engine_time_counter_start=501.3,
                        engine_time_counter_end=503.8,
                    ),
                    # Flight without engine counter values → None for this aircraft
                    Flight(
                        aircraft_id=no_counter.id,
                        date=date(2024, 1, 1),
                        departure_icao="EBOS",
                        arrival_icao="EBBR",
                    ),
                ]
            )
            db.session.commit()

            totals = Aircraft.engine_hours_by_id(
                [flown.id, no_counter.id, no_flights.id]
            )
            assert totals == {
                flown.id: 503.8,
                no_counter.id: None,
                no_flights.id: None,
            }

    def test_latest_readings_and_counterless_durations_by_meter(self, app):
        with app.app_context():
            tenant = Tenant(name="Meter test")
            db.session.add(tenant)
            db.session.flush()
            ac = Aircraft(
                tenant_id=tenant.id,
                registration="OO-MTR",
                make="Cessna",
                model="172",
                engine_meter_offset=499.0,
                flight_meter_offset=100.0,
            )
            db.session.add(ac)
            db.session.flush()
            day = date(2026, 6, 2)
            # Import a morning flight after the afternoon flight. Its clock
            # time wins over entry ID, and the old high readings stay historical.
            db.session.add_all(
                [
                    Flight(
                        aircraft_id=ac.id,
                        date=date(2026, 6, 1),
                        engine_time_counter_end=9999,
                        flight_time_counter_end=9999,
                    ),
                    Flight(
                        aircraft_id=ac.id,
                        date=day,
                        departure_time=time(14),
                        flight_time_counter_end=3.0,
                        engine_time=0.9,
                    ),
                    Flight(
                        aircraft_id=ac.id,
                        date=day,
                        departure_time=time(9),
                        engine_time_counter_end=4.0,
                        engine_time=1.1,
                        flight_time=0.6,
                    ),
                    Flight(
                        aircraft_id=ac.id,
                        date=date(2026, 6, 3),
                        engine_time=1.2,
                        flight_time=0.8,
                    ),
                ]
            )
            db.session.commit()

            assert Aircraft.engine_hours_by_id([ac.id]) == {ac.id: 505.1}
            assert Aircraft.flight_hours_by_id([ac.id]) == {ac.id: 103.8}
            assert ac.total_engine_hours == 505.1
            assert ac.total_flight_hours == 103.8

    def test_bulk_totals_empty_fleet(self, app):
        with app.app_context():
            assert Aircraft.engine_hours_by_id([]) == {}


def test_edit_aircraft_meter_offsets(app, client) -> None:
    from decimal import Decimal

    _, tenant_id = _create_user_and_tenant(app)
    _login(app, client)
    with app.app_context():
        ac = Aircraft(tenant_id=tenant_id, registration="OO-MTR", make="X", model="X")
        db.session.add(ac)
        db.session.commit()
        aircraft_id = ac.id

    url = f"/aircraft/{aircraft_id}/edit"
    fields = {"registration": "OO-MTR", "make": "X", "model": "X"}
    assert (
        client.post(
            url,
            data={
                **fields,
                "engine_meter_offset": "500.5",
                "flight_meter_offset": "-3",
            },
        ).status_code
        == 302
    )
    assert b'value="500.5"' in client.get(url).data

    response = client.post(
        url,
        data={
            **fields,
            "engine_meter_offset": "99999999",
            "flight_meter_offset": "bad",
        },
    )
    assert b"Meter offsets must be numbers within the supported range." in response.data
    with app.app_context():
        ac = db.session.get(Aircraft, aircraft_id)
        assert ac.engine_meter_offset == Decimal("500.5")
        assert ac.flight_meter_offset == Decimal("-3.0")

    assert (
        client.post(url, data={**fields, "flight_meter_offset": ""}).status_code == 302
    )
    with app.app_context():
        ac = db.session.get(Aircraft, aircraft_id)
        assert ac.engine_meter_offset == Decimal("500.5")
        assert ac.flight_meter_offset is None


class TestMaintenanceTriggerUsesEngineHours:
    def test_status_uses_engine_hours(self, app):
        with app.app_context():
            tenant = Tenant(name="T4")
            db.session.add(tenant)
            db.session.flush()
            ac = Aircraft(
                tenant_id=tenant.id, registration="OO-T4", make="X", model="X"
            )
            db.session.add(ac)
            db.session.flush()
            t = MaintenanceTrigger(
                aircraft_id=ac.id,
                name="Test trigger",
                trigger_type=TriggerType.HOURS,
                due_engine_hours=510.0,
                interval_hours=50,
            )
            db.session.add(t)
            db.session.commit()
            assert t.status(current_engine_hours=509.0) == "due_soon"
            assert t.status(current_engine_hours=511.0) == "overdue"
            assert t.status(current_engine_hours=450.0) == "ok"


class TestLandingsProperty:
    def test_total_landings_sums_across_flights(self, app):
        with app.app_context():
            tenant = Tenant(name="TL1")
            db.session.add(tenant)
            db.session.flush()
            ac = Aircraft(
                tenant_id=tenant.id, registration="OO-TL1", make="X", model="X"
            )
            db.session.add(ac)
            db.session.flush()
            db.session.add_all(
                [
                    Flight(
                        aircraft_id=ac.id,
                        date=date(2024, 1, 1),
                        departure_icao="EBOS",
                        arrival_icao="EBBR",
                        landing_count=1,
                    ),
                    Flight(
                        aircraft_id=ac.id,
                        date=date(2024, 1, 2),
                        departure_icao="EBBR",
                        arrival_icao="EBOS",
                        landing_count=2,
                    ),
                ]
            )
            db.session.commit()
            ac = db.session.get(Aircraft, ac.id)
            assert ac.total_landings == 3

    def test_total_landings_none_when_no_landing_count_recorded(self, app):
        with app.app_context():
            tenant = Tenant(name="TL2")
            db.session.add(tenant)
            db.session.flush()
            ac = Aircraft(
                tenant_id=tenant.id, registration="OO-TL2", make="X", model="X"
            )
            db.session.add(ac)
            db.session.flush()
            db.session.add(
                Flight(
                    aircraft_id=ac.id,
                    date=date(2024, 1, 1),
                    departure_icao="EBOS",
                    arrival_icao="EBBR",
                )
            )
            db.session.commit()
            ac = db.session.get(Aircraft, ac.id)
            assert ac.total_landings is None

    def test_total_landings_none_when_no_flights(self, app):
        with app.app_context():
            tenant = Tenant(name="TL3")
            db.session.add(tenant)
            db.session.flush()
            ac = Aircraft(
                tenant_id=tenant.id, registration="OO-TL3", make="X", model="X"
            )
            db.session.add(ac)
            db.session.commit()
            ac = db.session.get(Aircraft, ac.id)
            assert ac.total_landings is None


class TestLandingsByIdBulkQuery:
    """Aircraft.landings_by_id computes fleet totals in one aggregate query."""

    def test_bulk_totals_match_per_aircraft_property(self, app):
        with app.app_context():
            tenant = Tenant(name="TLB1")
            db.session.add(tenant)
            db.session.flush()
            flown = Aircraft(
                tenant_id=tenant.id, registration="OO-LB1", make="X", model="X"
            )
            no_count = Aircraft(
                tenant_id=tenant.id, registration="OO-LB2", make="X", model="X"
            )
            no_flights = Aircraft(
                tenant_id=tenant.id, registration="OO-LB3", make="X", model="X"
            )
            db.session.add_all([flown, no_count, no_flights])
            db.session.flush()
            db.session.add_all(
                [
                    Flight(
                        aircraft_id=flown.id,
                        date=date(2024, 1, 1),
                        departure_icao="EBOS",
                        arrival_icao="EBBR",
                        landing_count=1,
                    ),
                    Flight(
                        aircraft_id=flown.id,
                        date=date(2024, 1, 2),
                        departure_icao="EBBR",
                        arrival_icao="EBOS",
                        landing_count=2,
                    ),
                    Flight(
                        aircraft_id=no_count.id,
                        date=date(2024, 1, 1),
                        departure_icao="EBOS",
                        arrival_icao="EBBR",
                    ),
                ]
            )
            db.session.commit()

            totals = Aircraft.landings_by_id([flown.id, no_count.id, no_flights.id])
            assert totals == {
                flown.id: 3,
                no_count.id: None,
                no_flights.id: None,
            }

    def test_bulk_totals_empty_fleet(self, app):
        with app.app_context():
            assert Aircraft.landings_by_id([]) == {}


class TestMaintenanceTriggerUsesLandings:
    def test_status_uses_landings(self, app):
        with app.app_context():
            tenant = Tenant(name="T5")
            db.session.add(tenant)
            db.session.flush()
            ac = Aircraft(
                tenant_id=tenant.id, registration="OO-T5", make="X", model="X"
            )
            db.session.add(ac)
            db.session.flush()
            t = MaintenanceTrigger(
                aircraft_id=ac.id,
                name="Landing gear check",
                trigger_type=TriggerType.LANDINGS,
                due_landings=1000,
                interval_landings=200,
            )
            db.session.add(t)
            db.session.commit()
            assert t.status(current_landings=980) == "due_soon"
            assert t.status(current_landings=1001) == "overdue"
            assert t.status(current_landings=500) == "ok"
            assert t.status(current_landings=None) == "ok"


class TestAircraftSettings:
    def test_defaults(self, app):
        with app.app_context():
            tenant = Tenant(name="T5")
            db.session.add(tenant)
            db.session.flush()
            ac = Aircraft(
                tenant_id=tenant.id, registration="OO-T5", make="X", model="X"
            )
            db.session.add(ac)
            db.session.commit()
            ac = db.session.get(Aircraft, ac.id)
            assert ac.has_flight_counter is True
            assert float(ac.flight_counter_offset) == 0.3

    def test_settings_persist_via_form(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        with app.app_context():
            ac = Aircraft(tenant_id=tid, registration="OO-T6", make="X", model="X")
            db.session.add(ac)
            db.session.commit()
            acid = ac.id
        _login(app, client)
        client.post(
            f"/aircraft/{acid}/edit",
            data={
                "registration": "OO-T6",
                "make": "X",
                "model": "X",
                "flight_counter_offset": "0.5",
            },
        )
        with app.app_context():
            ac = db.session.get(Aircraft, acid)
            assert ac.has_flight_counter is False
            assert float(ac.flight_counter_offset) == 0.5

    def test_negative_flight_counter_offset_shows_error(self, app, client):
        _uid, tid = _create_user_and_tenant(app, email="pilot2@example.com")
        with app.app_context():
            ac = Aircraft(tenant_id=tid, registration="OO-T7", make="X", model="X")
            db.session.add(ac)
            db.session.commit()
            acid = ac.id
        _login(app, client, email="pilot2@example.com")
        resp = client.post(
            f"/aircraft/{acid}/edit",
            data={
                "registration": "OO-T7",
                "make": "X",
                "model": "X",
                "flight_counter_offset": "-1.0",
            },
        )
        assert resp.status_code == 200
        assert b"non-negative" in resp.data
        with app.app_context():
            ac = db.session.get(Aircraft, acid)
            assert float(ac.flight_counter_offset) == 0.3  # unchanged

    def test_invalid_flight_counter_offset_shows_error(self, app, client):
        _uid, tid = _create_user_and_tenant(app, email="pilot3@example.com")
        with app.app_context():
            ac = Aircraft(tenant_id=tid, registration="OO-T8", make="X", model="X")
            db.session.add(ac)
            db.session.commit()
            acid = ac.id
        _login(app, client, email="pilot3@example.com")
        resp = client.post(
            f"/aircraft/{acid}/edit",
            data={
                "registration": "OO-T8",
                "make": "X",
                "model": "X",
                "flight_counter_offset": "notanumber",
            },
        )
        assert resp.status_code == 200
        assert b"non-negative" in resp.data
