"""
Tests for Phase 3 + Phase 7: Flight logging routes (CRUD + auth guard + validation
+ pilot/notes/tach/photos + component logbooks).
"""

import os
import sys
from datetime import UTC, date, time
from decimal import Decimal
from io import BytesIO
from textwrap import dedent
from unittest.mock import patch

import pw_hash as _pw_hash  # pyright: ignore[reportMissingImports]
from models import (
    Aircraft,
    Component,
    ComponentType,
    CrewRole,
    Document,
    Flight,
    Role,
    Tenant,
    TenantUser,
    User,
    db,
)  # pyright: ignore[reportMissingImports]

from tests.test_passport_stamps import image_bytes


def _login_orphan_user(app, client):
    """Create a User with no TenantUser and inject into session."""
    with app.app_context():
        user = User(
            email="orphan@example.com",
            password_hash=_pw_hash.hash("x"),
            is_active=True,
        )
        db.session.add(user)
        db.session.commit()
        uid = user.id
    with client.session_transaction() as sess:
        sess["user_id"] = uid


# ── Helpers ───────────────────────────────────────────────────────────────────


def _create_user_and_tenant(app, email="pilot@example.com", password="testpassword123"):
    with app.app_context():
        tenant = Tenant(name="Test Hangar")
        db.session.add(tenant)
        db.session.flush()

        user = User(
            email=email,
            password_hash=_pw_hash.hash(password),
            is_active=True,
        )
        db.session.add(user)
        db.session.flush()

        db.session.add(
            TenantUser(user_id=user.id, tenant_id=tenant.id, role=Role.ADMIN)
        )
        db.session.commit()
        return user.id, tenant.id


def _login(app, client, email="pilot@example.com"):
    with app.app_context():
        uid = User.query.filter_by(email=email).first().id
    with client.session_transaction() as sess:
        sess["user_id"] = uid
    return uid


def _add_aircraft(app, tenant_id, registration="OO-PNH"):
    with app.app_context():
        ac = Aircraft(
            tenant_id=tenant_id, registration=registration, make="Cessna", model="172S"
        )
        db.session.add(ac)
        db.session.commit()
        return ac.id


def _add_component(
    app,
    aircraft_id,
    comp_type=None,
    installed_at=None,
    removed_at=None,
    time_at_install=0.0,
    extras=None,
):
    with app.app_context():
        comp = Component(
            aircraft_id=aircraft_id,
            type=comp_type or ComponentType.ENGINE,
            make="Lycoming",
            model="IO-360",
            time_at_install=time_at_install,
            installed_at=installed_at,
            removed_at=removed_at,
            extras=extras,
        )
        db.session.add(comp)
        db.session.commit()
        return comp.id


def _add_flight(
    app,
    aircraft_id,
    dep="EBOS",
    arr="EBBR",
    flight_time_counter_start=100.0,
    flight_time_counter_end=101.5,
    hobbs_start=None,
    hobbs_end=None,
    flight_date=None,
    pilot=None,
    notes=None,
    engine_time_counter_start=None,
    engine_time_counter_end=None,
    tach_start=None,
    tach_end=None,
    departure_time=None,
):
    # Support legacy kwarg names for backward compatibility
    if hobbs_start is not None:
        flight_time_counter_start = hobbs_start
    if hobbs_end is not None:
        flight_time_counter_end = hobbs_end
    if tach_start is not None:
        engine_time_counter_start = tach_start
    if tach_end is not None:
        engine_time_counter_end = tach_end
    with app.app_context():
        fe = Flight(
            aircraft_id=aircraft_id,
            date=flight_date or date(2024, 1, 15),
            departure_icao=dep,
            arrival_icao=arr,
            departure_time=departure_time,
            flight_time_counter_start=flight_time_counter_start,
            flight_time_counter_end=flight_time_counter_end,
            notes=notes,
            engine_time_counter_start=engine_time_counter_start,
            engine_time_counter_end=engine_time_counter_end,
            pic_name=pilot,
        )
        db.session.add(fe)
        db.session.commit()
        return fe.id


def _gpx_bytes(speeds_ms=None) -> bytes:
    """Minimal valid GPX with per-point speeds (m/s). Default produces a flight segment."""
    if speeds_ms is None:
        speeds_ms = [0.0, 20.0, 20.0, 0.0]
    trkpts = ""
    for i, spd in enumerate(speeds_ms):
        trkpts += (
            f'\n      <trkpt lat="51.{i}" lon="4.{i}">'
            f"\n        <ele>100</ele><speed>{spd}</speed>"
            f"\n        <time>2024-06-01T10:0{i}:00Z</time>"
            f"\n      </trkpt>"
        )
    return dedent(f"""<?xml version="1.0"?>
    <gpx xmlns="http://www.topografix.com/GPX/1/1">
      <trk><name>test</name><trkseg>{trkpts}
      </trkseg></trk>
    </gpx>
    """).encode()


# ── Auth guard ────────────────────────────────────────────────────────────────


class TestAuthGuard:
    def test_flight_list_redirects_when_not_logged_in(self, client):
        response = client.get("/aircraft/1/flights")
        assert response.status_code == 302
        assert "/login" in response.headers["Location"]

    def test_new_flight_redirects_when_not_logged_in(self, client):
        response = client.get("/flights/new")
        assert response.status_code == 302
        assert "/login" in response.headers["Location"]

    def test_edit_flight_redirects_when_not_logged_in(self, client):
        response = client.get("/flights/1/edit")
        assert response.status_code == 302
        assert "/login" in response.headers["Location"]

    def test_delete_flight_redirects_when_not_logged_in(self, client):
        response = client.post("/aircraft/1/flights/1/delete")
        assert response.status_code == 302
        assert "/login" in response.headers["Location"]

    def test_component_logbook_redirects_when_not_logged_in(self, client):
        response = client.get("/aircraft/1/components/1/logbook")
        assert response.status_code == 302
        assert "/login" in response.headers["Location"]

    def test_serve_upload_redirects_when_not_logged_in(self, client):
        response = client.get("/uploads/somefile.jpg")
        assert response.status_code == 302
        assert "/login" in response.headers["Location"]


# ── Flight list / airframe logbook ────────────────────────────────────────────


class TestFlightList:
    def test_list_shows_flights(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _add_flight(app, acid, dep="EBOS", arr="EBBR")
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}/flights")
        assert resp.status_code == 200
        assert b"EBOS" in resp.data
        assert b"EBBR" in resp.data

    def test_list_empty_state(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}/flights")
        assert resp.status_code == 200
        assert b"No flights logged" in resp.data

    def test_list_shows_duration(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _add_flight(app, acid, hobbs_start=100.0, hobbs_end=101.5)
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}/flights")
        assert b"1.5" in resp.data

    def test_list_shows_pilot(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _add_flight(app, acid, pilot="J. Smith")
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}/flights")
        assert b"J. Smith" in resp.data

    def test_list_shows_notes_sub_row(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _add_flight(app, acid, notes="Smooth VFR flight")
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}/flights")
        assert b"Smooth VFR flight" in resp.data

    def test_list_shows_engine_counter_when_no_flight_counter(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _add_flight(
            app,
            acid,
            flight_time_counter_start=None,
            flight_time_counter_end=None,
            tach_start=500.0,
            tach_end=501.3,
        )
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}/flights")
        assert b"501.3" in resp.data

    def test_list_same_day_orders_by_departure_time_not_insertion(self, app, client):
        """Backfilling an earlier same-day flight after a later one must not
        make the earlier flight sort above the later one."""
        from datetime import time

        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        # Insert the LATER flight first...
        _add_flight(
            app,
            acid,
            dep="LATERDEP",
            flight_date=date(2024, 3, 1),
            departure_time=time(14, 0),
        )
        # ...then backfill an EARLIER same-day flight, inserted (higher id) after.
        _add_flight(
            app,
            acid,
            dep="EARLYDEP",
            flight_date=date(2024, 3, 1),
            departure_time=time(8, 0),
        )
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}/flights")
        pos_later = resp.data.find(b"LATERDEP")
        pos_earlier = resp.data.find(b"EARLYDEP")
        assert 0 <= pos_later < pos_earlier

    def test_list_404_for_other_tenant_aircraft(self, app, client):
        _create_user_and_tenant(app)
        _, other_tid = _create_user_and_tenant(app, email="other@example.com")
        other_acid = _add_aircraft(app, other_tid, registration="OO-OTH")
        _login(app, client)
        resp = client.get(f"/aircraft/{other_acid}/flights")
        assert resp.status_code == 404

    def test_fleet_flights_page_renders(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _add_flight(app, acid, dep="EBOS", arr="EBBR")
        _login(app, client)
        resp = client.get("/flights")
        assert resp.status_code == 200
        assert b"EBOS" in resp.data

    def test_list_per_page_all_returns_all_entries(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        for i in range(5):
            _add_flight(app, acid, dep="EBOS", arr="EBBR")
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}/flights?per_page=all")
        assert resp.status_code == 200
        assert b"5 entries (all)" in resp.data


class TestFleetFlightsPages:
    """The fleet flight log is paged: a long history used to render in full."""

    def _fleet(self, app, client, n=25):
        _uid, tid = _create_user_and_tenant(app)
        first = _add_aircraft(app, tid, registration="OO-AAA")
        second = _add_aircraft(app, tid, registration="OO-BBB")
        with app.app_context():
            for i in range(n):
                db.session.add(
                    Flight(
                        aircraft_id=first if i % 2 else second,
                        date=date(2024, 1, 1 + i % 28),
                        departure_icao=f"E{i:03d}",
                        arrival_icao="EBBR",
                        flight_time=Decimal("1.0"),
                    )
                )
            db.session.commit()
        _login(app, client)

    def test_first_page_shows_the_default_page_size(self, app, client):
        self._fleet(app, client)
        page = client.get("/flights").data.decode()
        assert page.count("clickable-row") == 20
        assert "25 entries" in page
        # The footer total covers every page, not just this one.
        assert "25.0 h" in page
        assert "page=2" in page

    def test_second_page_shows_the_rest(self, app, client):
        self._fleet(app, client)
        page = client.get("/flights?page=2").data.decode()
        assert page.count("clickable-row") == 5

    def test_all_shows_every_flight(self, app, client):
        self._fleet(app, client)
        page = client.get("/flights?per_page=all").data.decode()
        assert page.count("clickable-row") == 25
        assert "data-oh-logbook-toggle" not in page

    def test_all_is_capped(self, app, client, monkeypatch):
        monkeypatch.setattr("utils.SHOW_ALL_LIMIT", 3)
        self._fleet(app, client, n=5)
        page = client.get("/flights?per_page=all").data.decode()
        assert page.count("clickable-row") == 3
        assert "data-oh-show-all-capped" in page
        assert "5 entries" in page

    def test_query_count_does_not_grow_with_the_fleet_log(self, app, client):
        """A query-count ceiling: no per-flight or per-link lookups."""
        from sqlalchemy import event

        self._fleet(app, client, n=40)
        statements: list[str] = []

        def count(*_args: object) -> None:
            statements.append("q")

        with app.app_context():
            engine = db.engine
        event.listen(engine, "before_cursor_execute", count)
        try:
            resp = client.get("/flights?per_page=all")
        finally:
            event.remove(engine, "before_cursor_execute", count)
        assert resp.status_code == 200
        assert len(statements) <= 25, len(statements)


# ── Log flight ─────────────────────────────────────────────────────────────────


class TestLogFlight:
    def test_get_shows_form(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.get(f"/flights/new?aircraft_id={acid}")
        assert resp.status_code == 200
        assert b"Log a flight" in resp.data

    def test_get_prefills_hobbs_from_existing_flights(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _add_flight(app, acid, hobbs_start=100.0, hobbs_end=102.0)
        _login(app, client)
        resp = client.get(f"/flights/new?aircraft_id={acid}")
        assert b"102.0" in resp.data

    def test_get_does_not_leak_other_tenant_counter_hint(self, app, client):
        """A tenant-A user requesting /flights/new?aircraft_id=<tenant-B aircraft>
        must not see tenant B's hour-meter counter values prefilled."""
        _create_user_and_tenant(app)
        _uid_b, tid_b = _create_user_and_tenant(app, "victim2@example.com")
        other_ac_id = _add_aircraft(app, tid_b, "OO-VC2")
        _add_flight(app, other_ac_id, hobbs_start=900.0, hobbs_end=987.6)
        _login(app, client, email="pilot@example.com")
        resp = client.get(f"/flights/new?aircraft_id={other_ac_id}")
        assert resp.status_code == 200
        assert b"987.6" not in resp.data

    def test_get_defaults_date_to_today(self, app, client):
        _create_user_and_tenant(app)
        _login(app, client)
        resp = client.get("/flights/new")
        assert resp.status_code == 200
        today = date.today().isoformat().encode()
        assert today in resp.data

    def test_post_creates_flight(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 302
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe is not None
            assert fe.departure_icao == "EBOS"
            assert float(fe.flight_time_counter_end) == 101.5

    def test_post_saves_pilot_and_notes(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
                "crew_name_0": "J. Smith",
                "crew_role_0": "PIC",
                "notes": "Test flight",
            },
        )
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe.pic_name == "J. Smith"
            assert fe.notes == "Test flight"

    def test_post_saves_tach(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
                "engine_time_counter_start": "500.0",
                "engine_time_counter_end": "501.3",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
            },
        )
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert float(fe.engine_time_counter_start) == 500.0
            assert float(fe.engine_time_counter_end) == 501.3

    def test_post_rejects_tach_end_not_greater(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
                "engine_time_counter_start": "502.0",
                "engine_time_counter_end": "501.0",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
            },
        )
        assert resp.status_code == 200
        assert b"Engine counter end" in resp.data

    def test_post_accepts_equal_flight_counter_start_and_end(self, app, client):
        """Ground-only entry (engine run-up / taxi, no airborne time): the
        flight counter does not move even though the engine counter does."""
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBOS",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "100.0",
                "engine_time_counter_start": "500.0",
                "engine_time_counter_end": "500.6",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
            },
        )
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe is not None
            assert float(fe.flight_time_counter_start) == 100.0
            assert float(fe.flight_time_counter_end) == 100.0

    def test_post_accepts_equal_engine_counter_start_and_end(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
                "engine_time_counter_start": "500.0",
                "engine_time_counter_end": "500.0",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
            },
        )
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe is not None
            assert float(fe.engine_time_counter_start) == 500.0
            assert float(fe.engine_time_counter_end) == 500.0

    def test_post_rejects_negative_tach(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
                "engine_time_counter_start": "-1.0",
                "engine_time_counter_end": "1.0",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
            },
        )
        assert resp.status_code == 200
        assert b"positive" in resp.data

    def test_post_rejects_negative_tach_end(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
                "engine_time_counter_start": "500.0",
                "engine_time_counter_end": "-1.0",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
            },
        )
        assert resp.status_code == 200
        assert b"positive" in resp.data

    def test_post_rejects_invalid_tach_end(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
                "engine_time_counter_end": "notanumber",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
            },
        )
        assert resp.status_code == 200
        assert b"positive" in resp.data

    def test_post_uppercases_icao(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "ebos",
                "arrival_icao": "ebbr",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
            },
        )
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe.departure_icao == "EBOS"
            assert fe.arrival_icao == "EBBR"

    def test_post_rejects_hobbs_end_not_greater(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "102.0",
                "flight_time_counter_end": "101.5",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
            },
        )
        assert resp.status_code == 200
        assert b"must not be less than" in resp.data
        with app.app_context():
            assert Flight.query.count() == 0

    def test_post_rejects_missing_date(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
            },
        )
        assert resp.status_code == 200
        assert b"Date is required" in resp.data

    def test_post_rejects_negative_hobbs(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "-1.0",
                "flight_time_counter_end": "1.0",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
            },
        )
        assert resp.status_code == 200
        assert b"positive" in resp.data


# ── Reservation pre-link (Phase 37d) ────────────────────────────────────────────


class TestReservationPreLink:
    def _make_reservation(
        self, app, aircraft_id, pilot_user_id, start, end, status="confirmed"
    ):
        from models import (  # pyright: ignore[reportMissingImports]
            Reservation,
            ReservationStatus,
        )

        with app.app_context():
            r = Reservation(
                aircraft_id=aircraft_id,
                pilot_user_id=pilot_user_id,
                start_dt=start,
                end_dt=end,
                status=ReservationStatus(status),
            )
            db.session.add(r)
            db.session.commit()
            return r.id

    def test_flight_inside_window_links(self, app, client):
        from datetime import datetime

        uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        res_id = self._make_reservation(
            app,
            acid,
            uid,
            datetime(2026, 6, 20, 9, 0, tzinfo=UTC),
            datetime(2026, 6, 20, 11, 0, tzinfo=UTC),
        )
        _login(app, client)
        client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2026-06-20",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "departure_time": "09:15",
                "crew_name_0": "Test Pilot",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
            },
        )
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe is not None
            assert fe.reservation_id == res_id

    def test_flight_outside_window_not_linked(self, app, client):
        from datetime import datetime

        uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        self._make_reservation(
            app,
            acid,
            uid,
            datetime(2026, 6, 20, 9, 0, tzinfo=UTC),
            datetime(2026, 6, 20, 11, 0, tzinfo=UTC),
        )
        _login(app, client)
        client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2026-06-25",  # far outside the reservation window
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "departure_time": "09:15",
                "crew_name_0": "Test Pilot",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
            },
        )
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe is not None
            assert fe.reservation_id is None

    def test_flight_other_pilots_reservation_not_linked(self, app, client):
        from datetime import datetime

        _uid, tid = _create_user_and_tenant(app)
        other_uid, _ = _create_user_and_tenant(app, "other_pilot@example.com")
        with app.app_context():
            from models import Role, TenantUser  # pyright: ignore[reportMissingImports]

            db.session.add(
                TenantUser(user_id=other_uid, tenant_id=tid, role=Role.PILOT)
            )
            db.session.commit()
        acid = _add_aircraft(app, tid)
        # Reservation belongs to the OTHER pilot, not the one logging the flight.
        self._make_reservation(
            app,
            acid,
            other_uid,
            datetime(2026, 6, 20, 9, 0, tzinfo=UTC),
            datetime(2026, 6, 20, 11, 0, tzinfo=UTC),
        )
        _login(app, client)
        client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2026-06-20",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "departure_time": "09:15",
                "crew_name_0": "Test Pilot",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
            },
        )
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe is not None
            assert fe.reservation_id is None

    def test_pending_reservation_not_linked(self, app, client):
        """Only CONFIRMED reservations pre-link — a pending one does not."""
        from datetime import datetime

        uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        self._make_reservation(
            app,
            acid,
            uid,
            datetime(2026, 6, 20, 9, 0, tzinfo=UTC),
            datetime(2026, 6, 20, 11, 0, tzinfo=UTC),
            status="pending",
        )
        _login(app, client)
        client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2026-06-20",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "departure_time": "09:15",
                "crew_name_0": "Test Pilot",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
            },
        )
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe is not None
            assert fe.reservation_id is None

    def test_get_form_shows_covering_reservation_notice(self, app, client):
        from datetime import datetime, timedelta

        uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        self._make_reservation(
            app,
            acid,
            uid,
            datetime.now(UTC) - timedelta(minutes=30),
            datetime.now(UTC) + timedelta(minutes=30),
        )
        _login(app, client)
        resp = client.get(f"/flights/new?aircraft_id={acid}")
        assert resp.status_code == 200
        assert b"will be linked to your reservation" in resp.data

    def test_get_form_no_notice_without_reservation(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.get(f"/flights/new?aircraft_id={acid}")
        assert resp.status_code == 200
        assert b"will be linked to your reservation" not in resp.data


# ── Photo uploads ──────────────────────────────────────────────────────────────


class TestPhotoUpload:
    def test_upload_hobbs_photo(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
                "flight_counter_photo": (BytesIO(image_bytes()), "flight.jpg"),
            },
            content_type="multipart/form-data",
            follow_redirects=False,
        )
        assert resp.status_code == 302
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe.flight_counter_photo is not None
            assert fe.flight_counter_photo.endswith(".jpg")
            assert os.path.isfile(
                os.path.join(app.config["UPLOAD_FOLDER"], fe.flight_counter_photo)
            )

    def test_upload_tach_photo(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
                "engine_counter_photo": (BytesIO(image_bytes()), "engine.png"),
            },
            content_type="multipart/form-data",
        )
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe.engine_counter_photo is not None
            assert fe.engine_counter_photo.endswith(".jpg")  # re-encoded as JPEG

    def test_upload_ignores_invalid_extension(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
                "flight_counter_photo": (BytesIO(b"data"), "file.exe"),
            },
            content_type="multipart/form-data",
        )
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe.flight_counter_photo is None

    def test_edit_replaces_existing_photo(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        fid = _add_flight(app, acid)
        with app.app_context():
            fe = db.session.get(Flight, fid)
            old_name = "old_hobbs.jpg"
            fe.flight_counter_photo = old_name
            db.session.commit()
            # Create the old file so deletion can be tested
            old_path = os.path.join(app.config["UPLOAD_FOLDER"], old_name)
            os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
            with open(old_path, "wb") as f:
                f.write(b"old photo")
        _login(app, client)
        client.post(
            f"/flights/{fid}/edit",
            data={
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
                "flight_counter_photo": (BytesIO(image_bytes()), "new_flight.jpg"),
            },
            content_type="multipart/form-data",
        )
        with app.app_context():
            fe = db.session.get(Flight, fid)
            assert fe.flight_counter_photo != old_name
        assert not os.path.isfile(old_path)

    def test_delete_flight_removes_photos(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        fid = _add_flight(app, acid)
        photo_name = "todelete.jpg"
        with app.app_context():
            fe = db.session.get(Flight, fid)
            fe.flight_counter_photo = photo_name
            db.session.commit()
            photo_path = os.path.join(app.config["UPLOAD_FOLDER"], photo_name)
            os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
            with open(photo_path, "wb") as f:
                f.write(b"photo")
        _login(app, client)
        client.post(f"/aircraft/{acid}/flights/{fid}/delete")
        assert not os.path.isfile(photo_path)

    def test_upload_fuel_photo(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
                "fuel_photo": (BytesIO(image_bytes()), "fuel.jpg"),
            },
            content_type="multipart/form-data",
        )
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe.fuel_photo is not None
            assert fe.fuel_photo.endswith(".jpg")
            assert os.path.isfile(
                os.path.join(app.config["UPLOAD_FOLDER"], fe.fuel_photo)
            )

    def test_upload_preflight_flight_counter_photo(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
                "flight_counter_photo_preflight": (
                    BytesIO(image_bytes()),
                    "preflight_flight.jpg",
                ),
            },
            content_type="multipart/form-data",
        )
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe.flight_counter_photo_preflight is not None
            assert fe.flight_counter_photo_preflight.endswith(".jpg")
            assert os.path.isfile(
                os.path.join(
                    app.config["UPLOAD_FOLDER"], fe.flight_counter_photo_preflight
                )
            )
            # Independent of the post-flight field.
            assert fe.flight_counter_photo is None

    def test_upload_preflight_engine_counter_photo(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
                "engine_counter_photo_preflight": (
                    BytesIO(image_bytes()),
                    "preflight_engine.png",
                ),
            },
            content_type="multipart/form-data",
        )
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe.engine_counter_photo_preflight is not None
            assert fe.engine_counter_photo_preflight.endswith(".jpg")

    def test_delete_flight_removes_preflight_photos(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        fid = _add_flight(app, acid)
        photo_name = "preflight_todelete.jpg"
        with app.app_context():
            fe = db.session.get(Flight, fid)
            fe.flight_counter_photo_preflight = photo_name
            db.session.commit()
            photo_path = os.path.join(app.config["UPLOAD_FOLDER"], photo_name)
            os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
            with open(photo_path, "wb") as f:
                f.write(b"photo")
        _login(app, client)
        client.post(f"/aircraft/{acid}/flights/{fid}/delete")
        assert not os.path.isfile(photo_path)

    def test_delete_flight_tolerates_missing_photo_file(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        fid = _add_flight(app, acid)
        with app.app_context():
            fe = db.session.get(Flight, fid)
            fe.flight_counter_photo = "nonexistent.jpg"
            db.session.commit()
        _login(app, client)
        resp = client.post(
            f"/aircraft/{acid}/flights/{fid}/delete", follow_redirects=False
        )
        assert resp.status_code == 302  # OSError swallowed, no crash


# ── _save_upload defensive filename handling ──────────────────────────────────


class TestSaveUploadNoneFilename:
    def test_none_filename_does_not_crash(self, app):
        """secure_filename() raises TypeError on None; file.filename is None
        (not just "") when a multipart part omits filename= entirely. The
        only current caller already guards this, but _save_upload shouldn't
        rely on that — found auditing every secure_filename call site for
        the fuzzing backlog's "extension-allowlist logic" entry."""
        from flights.routes import _save_upload  # pyright: ignore[reportMissingImports]
        from werkzeug.datastructures import FileStorage

        with app.test_request_context():
            file = FileStorage(stream=BytesIO(b"data"), filename=None)
            assert _save_upload(file, flight_id=1, label="flight") is None


# ── Serve upload ──────────────────────────────────────────────────────────────


class TestServeUpload:
    def test_serve_returns_file(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        fname = "test_serve.jpg"
        fpath = os.path.join(app.config["UPLOAD_FOLDER"], fname)
        os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
        with open(fpath, "wb") as f:
            f.write(b"image content")
        with app.app_context():
            doc = Document(
                aircraft_id=acid,
                filename=fname,
                original_filename="test_serve.jpg",
                mime_type="image/jpeg",
            )
            db.session.add(doc)
            db.session.commit()
        with client.get(f"/uploads/{fname}") as resp:
            assert resp.status_code == 200
            assert resp.data == b"image content"

    def test_html_and_svg_uploads_download_instead_of_opening(self, app, client):
        """A synced HTML or SVG file would run script on this site if shown
        inline: it is sent as a download; images and PDFs still open."""
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
        for fname in ("synced.html", "synced.svg", "manual.pdf"):
            with open(os.path.join(app.config["UPLOAD_FOLDER"], fname), "wb") as f:
                f.write(b"<script>alert(1)</script>")
            with app.app_context():
                db.session.add(
                    Document(aircraft_id=acid, filename=fname, original_filename=fname)
                )
                db.session.commit()
        for fname in ("synced.html", "synced.svg"):
            with client.get(f"/uploads/{fname}") as resp:
                assert resp.headers["Content-Disposition"].startswith("attachment")
        with client.get("/uploads/manual.pdf") as resp:
            assert resp.mimetype == "application/pdf"
            assert "attachment" not in resp.headers.get("Content-Disposition", "")


# ── Edit flight ────────────────────────────────────────────────────────────────


class TestEditFlight:
    def test_get_shows_prefilled_form(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        fid = _add_flight(
            app, acid, dep="EBOS", arr="EBBR", hobbs_start=100.0, hobbs_end=101.5
        )
        _login(app, client)
        resp = client.get(f"/flights/{fid}/edit")
        assert resp.status_code == 200
        assert b"EBOS" in resp.data
        assert b"EBBR" in resp.data

    def test_get_shows_track_download_links_when_gps_track_linked(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        fid, _ = _add_flight_with_track(app, acid)
        _login(app, client)
        resp = client.get(f"/flights/{fid}/edit")
        assert resp.status_code == 200
        assert f"/flights/{fid}/track/image.png".encode() in resp.data
        assert f"/flights/{fid}/track/animation.gif".encode() in resp.data
        assert b"Download image" in resp.data
        assert b"Download GIF" in resp.data
        # Inline preview: an <img> pointing at the same PNG render endpoint.
        assert f'<img src="/flights/{fid}/track/image.png"'.encode() in resp.data

    def test_get_hides_preview_image_when_track_has_no_geojson(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        fid, _ = _add_flight_with_track(app, acid, geojson={})
        _login(app, client)
        resp = client.get(f"/flights/{fid}/edit")
        assert resp.status_code == 200
        assert f'<img src="/flights/{fid}/track/image.png"'.encode() not in resp.data
        assert b"Download image" in resp.data

    def test_get_prefills_pilot_and_notes(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        fid = _add_flight(app, acid, pilot="J. Smith", notes="Test notes")
        _login(app, client)
        resp = client.get(f"/flights/{fid}/edit")
        assert b"J. Smith" in resp.data
        assert b"Test notes" in resp.data

    # test_edit_form_pilot_time_blank_when_mirrored and
    # test_edit_form_pilot_time_shows_existing_override removed: they
    # exercised a separate pilot-log departure/arrival time override
    # (distinct PilotLogbookEntry.departure_time vs FlightEntry.departure_time)
    # that the unified Flight model no longer has — there is exactly one
    # departure_time/arrival_time per row now, and flight_form.html no
    # longer renders a "pilot_departure_time" override input at all.

    def test_post_updates_flight(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        fid = _add_flight(
            app, acid, dep="EBOS", arr="EBBR", hobbs_start=100.0, hobbs_end=101.5
        )
        _login(app, client)
        resp = client.post(
            f"/flights/{fid}/edit",
            data={
                "date": "2024-06-02",
                "departure_icao": "ELLX",
                "arrival_icao": "EDDM",
                "flight_time_counter_start": "101.5",
                "flight_time_counter_end": "105.0",
                "crew_name_0": "Updated Pilot",
                "crew_role_0": "PIC",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 302
        with app.app_context():
            fe = db.session.get(Flight, fid)
            assert fe.departure_icao == "ELLX"
            assert float(fe.flight_time_counter_end) == 105.0
            assert fe.pic_name == "Updated Pilot"

    def test_get_shows_aircraft_dropdown_preselected(self, app, client):
        """Editing an existing flight must expose the same aircraft
        selector as creating a new one — it was previously omitted
        entirely from the edit form (`{% if not flight %}`), making a
        mis-registered flight's aircraft unfixable."""
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        fid = _add_flight(app, acid)
        _login(app, client)
        resp = client.get(f"/flights/{fid}/edit")
        html = resp.get_data(as_text=True)
        assert 'id="aircraft_id"' in html
        select_start = html.index('id="aircraft_id"')
        select_end = html.index("</select>", select_start)
        select_html = html[select_start:select_end]
        opt_idx = select_html.index(f'value="{acid}"')
        assert "selected" in select_html[opt_idx : opt_idx + 200]

    def test_get_standalone_flight_preselects_other_aircraft(self, app, client):
        uid, _tid = _create_user_and_tenant(app)
        with app.app_context():
            fe = Flight(
                date=date(2024, 1, 1),
                other_aircraft_type="C172",
                other_aircraft_registration="OO-XYZ",
                departure_icao="EBOS",
                arrival_icao="EBBR",
                pic_user_id=uid,
                pic_name="Pilot",
            )
            db.session.add(fe)
            db.session.commit()
            fid = fe.id
        _login(app, client)
        resp = client.get(f"/flights/{fid}/edit")
        html = resp.get_data(as_text=True)
        select_start = html.index('id="aircraft_id"')
        select_end = html.index("</select>", select_start)
        select_html = html[select_start:select_end]
        opt_idx = select_html.index('value="other"')
        assert "selected" in select_html[opt_idx : opt_idx + 100]
        assert 'value="OO-XYZ"' in html

    def test_post_reassigns_flight_to_different_managed_aircraft(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid1 = _add_aircraft(app, tid, registration="OO-AAA")
        acid2 = _add_aircraft(app, tid, registration="OO-BBB")
        fid = _add_flight(app, acid1)
        _login(app, client)
        resp = client.post(
            f"/flights/{fid}/edit",
            data={
                "aircraft_id": str(acid2),
                "date": "2024-06-02",
                "departure_icao": "ELLX",
                "arrival_icao": "EDDM",
                "flight_time_counter_start": "10.0",
                "flight_time_counter_end": "11.0",
                "crew_name_0": "Updated Pilot",
                "crew_role_0": "PIC",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 302
        with app.app_context():
            fe = db.session.get(Flight, fid)
            assert fe.aircraft_id == acid2

    def test_post_reassigns_managed_flight_to_other_aircraft(self, app, client):
        """Reassigning away from a managed aircraft: the flight becomes
        standalone (aircraft_id NULL) — that aircraft's counters/TBO
        tracking are computed live from Flight rows pointing at it, so it
        automatically drops out, no separate reconciliation needed."""
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        fid = _add_flight(app, acid, pilot="Original Pilot")
        _login(app, client)
        resp = client.post(
            f"/flights/{fid}/edit",
            data={
                "other_aircraft": "1",
                "other_ac_reg": "OO-TEST",
                "other_ac_make_model": "Cessna 172",
                "date": "2024-06-02",
                "departure_icao": "ELLX",
                "arrival_icao": "EDDM",
                "pilot_role": "pic",
                "crew_name_0": "Original Pilot",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 302
        with app.app_context():
            fe = db.session.get(Flight, fid)
            assert fe.aircraft_id is None
            assert fe.other_aircraft_registration == "OO-TEST"
            assert fe.other_aircraft_type == "Cessna 172"

    def test_pilot_time_is_block_time_not_airborne_time(self, app, client):
        """EASA pilot time is block-to-block (departure/arrival = engine
        side), never the shorter airborne flight_time the airframe log
        tracks — filling in the takeoff/landing times must not shrink it."""
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        fid = _add_flight(app, acid, pilot="Original Pilot")
        _login(app, client)
        resp = client.post(
            f"/flights/{fid}/edit",
            data={
                "date": "2024-06-02",
                "departure_icao": "EBAW",
                "arrival_icao": "EBNM",
                "departure_time": "08:48",
                "arrival_time": "09:36",
                "takeoff_time": "08:54",
                "landing_time": "09:30",
                "pilot_role": "pic",
                "crew_name_0": "Original Pilot",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 302
        with app.app_context():
            fe = db.session.get(Flight, fid)
            assert fe.flight_time == Decimal("0.6")
            assert fe.engine_time == Decimal("0.8")
            assert fe.single_pilot_se == Decimal("0.8")
            assert fe.function_pic == Decimal("0.8")

    def test_post_reassigns_standalone_flight_to_managed_aircraft(self, app, client):
        uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        with app.app_context():
            fe = Flight(
                date=date(2024, 1, 1),
                other_aircraft_type="C172",
                other_aircraft_registration="OO-XYZ",
                departure_icao="EBOS",
                arrival_icao="EBBR",
                pic_user_id=uid,
                pic_name="Pilot",
            )
            db.session.add(fe)
            db.session.commit()
            fid = fe.id
        _login(app, client)
        resp = client.post(
            f"/flights/{fid}/edit",
            data={
                "aircraft_id": str(acid),
                "date": "2024-01-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "10.0",
                "flight_time_counter_end": "11.0",
                "crew_name_0": "Pilot",
                "crew_role_0": "PIC",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 302
        with app.app_context():
            fe = db.session.get(Flight, fid)
            assert fe.aircraft_id == acid

    def test_edit_404_for_other_tenant_flight(self, app, client):
        _create_user_and_tenant(app)
        _, other_tid = _create_user_and_tenant(app, email="other@example.com")
        other_acid = _add_aircraft(app, other_tid, registration="OO-OTH")
        other_fid = _add_flight(app, other_acid)
        _login(app, client)
        resp = client.get(f"/flights/{other_fid}/edit")
        assert resp.status_code == 404

    def test_edit_404_for_standalone_flight_owned_by_another_pilot(self, app, client):
        """A standalone (aircraft_id NULL) Flight has no tenant to check —
        _get_flight_or_404 falls back to identity: only the pic/second-crew
        occupant may access it."""
        _create_user_and_tenant(app)
        other_uid, _ = _create_user_and_tenant(app, email="other@example.com")
        with app.app_context():
            fe = Flight(
                date=date(2024, 1, 1),
                other_aircraft_type="PA28",
                other_aircraft_registration="OO-OTH",
                pic_user_id=other_uid,
                pic_name="Other Pilot",
            )
            db.session.add(fe)
            db.session.commit()
            fe_id = fe.id
        _login(app, client)
        resp = client.get(f"/flights/{fe_id}/edit")
        assert resp.status_code == 404

    def _pilot_granted_one_of_two(self, app):
        """A PILOT in the tenant with a grant on OO-AAA only; returns
        (pilot_uid, granted_acid, other_acid)."""
        from models import UserAircraftAccess  # pyright: ignore[reportMissingImports]

        _, tid = _create_user_and_tenant(app)
        granted = _add_aircraft(app, tid, registration="OO-AAA")
        other = _add_aircraft(app, tid, registration="OO-BBB")
        with app.app_context():
            pilot = User(
                email="grant@example.com",
                password_hash=_pw_hash.hash("testpassword123"),
                is_active=True,
            )
            db.session.add(pilot)
            db.session.flush()
            db.session.add(TenantUser(user_id=pilot.id, tenant_id=tid, role=Role.PILOT))
            db.session.add(UserAircraftAccess(user_id=pilot.id, aircraft_id=granted))
            db.session.commit()
            return pilot.id, granted, other

    def test_edit_404_for_flight_on_aircraft_without_a_grant(self, app, client):
        """A pilot granted one aircraft can neither open nor re-save a flight
        of another aircraft of the same tenant (re-saving used to move it
        off that aircraft's log)."""
        _uid, _granted, other = self._pilot_granted_one_of_two(app)
        fid = _add_flight(app, other)
        _login(app, client, "grant@example.com")
        assert client.get(f"/flights/{fid}/edit").status_code == 404
        resp = client.post(
            f"/flights/{fid}/edit",
            data={"date": "2024-01-15", "departure_icao": "EBOS"},
        )
        assert resp.status_code == 404
        with app.app_context():
            assert db.session.get(Flight, fid).aircraft_id == other

    def test_crew_member_without_grant_keeps_the_flight_on_its_aircraft(
        self, app, client
    ):
        """A pilot on board who has lost the aircraft's grant still reaches
        their flight, and re-saving it keeps it on that aircraft."""
        uid, _granted, other = self._pilot_granted_one_of_two(app)
        fid = _add_flight(app, other)
        with app.app_context():
            fe = db.session.get(Flight, fid)
            fe.pic_user_id = uid
            fe.pic_name = "Grant Pilot"
            db.session.commit()
        _login(app, client, "grant@example.com")
        assert client.get(f"/flights/{fid}/edit").status_code == 200
        resp = client.post(
            f"/flights/{fid}/edit",
            data={
                "aircraft_id": str(other),
                "date": "2024-01-15",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
                "crew_name_0": "Grant Pilot",
                "crew_role_0": "PIC",
            },
        )
        assert resp.status_code == 302
        with app.app_context():
            assert db.session.get(Flight, fid).aircraft_id == other

    # test_edit_shows_linked_entry_banner_with_specific_urls removed: it
    # exercised the old two-table "linked pilot logbook entry" banner
    # (FlightEntry + a separately-linked PilotLogbookEntry). In the unified
    # model there's only one Flight row — no separate pilot-log entry to
    # link to or banner announcing the link — so flight_form.html no longer
    # renders anything like it.


# ── Delete flight ──────────────────────────────────────────────────────────────


class TestDeleteFlight:
    def test_delete_removes_entry(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        fid = _add_flight(app, acid)
        _login(app, client)
        resp = client.post(
            f"/aircraft/{acid}/flights/{fid}/delete", follow_redirects=False
        )
        assert resp.status_code == 302
        with app.app_context():
            assert db.session.get(Flight, fid) is None

    def test_delete_404_for_wrong_aircraft(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid1 = _add_aircraft(app, tid, registration="OO-AA1")
        acid2 = _add_aircraft(app, tid, registration="OO-AA2")
        fid = _add_flight(app, acid1)
        _login(app, client)
        resp = client.post(f"/aircraft/{acid2}/flights/{fid}/delete")
        assert resp.status_code == 404


# ── Component logbook ─────────────────────────────────────────────────────────


class TestComponentLogbook:
    def test_engine_logbook_shows_flights(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        cid = _add_component(
            app,
            acid,
            installed_at=date(2020, 1, 1),
            time_at_install=500.0,
            extras={"tbo_hours": 2000},
        )
        _add_flight(
            app,
            acid,
            dep="EBOS",
            arr="EBBR",
            engine_time_counter_start=100.0,
            engine_time_counter_end=101.5,
            flight_date=date(2024, 1, 15),
        )
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}/components/{cid}/logbook")
        assert resp.status_code == 200
        assert b"EBOS" in resp.data
        assert b"501.5" in resp.data  # 500 + 1.5 = 501.5 comp hours

    def test_logbook_prefers_engine_time_over_counters(self, app, client):
        """A flight logged with only engine_time (no engine counters — e.g. a
        GPS/logbook import) must still count towards the component's
        cumulative hours, not be silently skipped."""
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        cid = _add_component(
            app,
            acid,
            installed_at=date(2020, 1, 1),
            time_at_install=500.0,
            extras={"tbo_hours": 2000},
        )
        with app.app_context():
            fe = Flight(
                aircraft_id=acid,
                date=date(2024, 1, 15),
                departure_icao="EBOS",
                arrival_icao="EBBR",
                engine_time=1.5,
            )
            db.session.add(fe)
            db.session.commit()
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}/components/{cid}/logbook")
        assert resp.status_code == 200
        assert b"EBOS" in resp.data
        assert b"501.5" in resp.data  # 500 + 1.5 = 501.5 comp hours

    def test_logbook_shows_tbo_remaining(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        cid = _add_component(
            app,
            acid,
            installed_at=date(2020, 1, 1),
            time_at_install=500.0,
            extras={"tbo_hours": 2000},
        )
        _add_flight(
            app,
            acid,
            engine_time_counter_start=100.0,
            engine_time_counter_end=101.5,
            flight_date=date(2024, 1, 15),
        )
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}/components/{cid}/logbook")
        assert b"2000" in resp.data
        assert b"remaining" in resp.data

    def test_logbook_filters_by_install_date(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        cid = _add_component(app, acid, installed_at=date(2024, 1, 1))
        _add_flight(
            app,
            acid,
            dep="EBOS",
            arr="EBBR",
            engine_time_counter_start=100.0,
            engine_time_counter_end=101.0,
            flight_date=date(2023, 12, 31),
        )  # before install
        _add_flight(
            app,
            acid,
            dep="ELLX",
            arr="EDDM",
            engine_time_counter_start=101.0,
            engine_time_counter_end=102.0,
            flight_date=date(2024, 2, 1),
        )  # after install
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}/components/{cid}/logbook")
        assert b"ELLX" in resp.data
        assert b"EBOS" not in resp.data

    def test_logbook_filters_by_removed_date(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        cid = _add_component(
            app, acid, installed_at=date(2023, 1, 1), removed_at=date(2024, 1, 1)
        )
        _add_flight(
            app,
            acid,
            dep="EBOS",
            arr="EBBR",
            engine_time_counter_start=100.0,
            engine_time_counter_end=101.0,
            flight_date=date(2023, 6, 1),
        )  # during install
        _add_flight(
            app,
            acid,
            dep="ELLX",
            arr="EDDM",
            engine_time_counter_start=101.0,
            engine_time_counter_end=102.0,
            flight_date=date(2024, 3, 1),
        )  # after removal
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}/components/{cid}/logbook")
        assert b"EBOS" in resp.data
        assert b"ELLX" not in resp.data

    def test_logbook_empty_state(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        cid = _add_component(app, acid)
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}/components/{cid}/logbook")
        assert resp.status_code == 200
        assert b"No flights recorded" in resp.data

    def test_logbook_404_for_wrong_aircraft(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid1 = _add_aircraft(app, tid, registration="OO-AA1")
        acid2 = _add_aircraft(app, tid, registration="OO-AA2")
        cid = _add_component(app, acid1)
        _login(app, client)
        resp = client.get(f"/aircraft/{acid2}/components/{cid}/logbook")
        assert resp.status_code == 404

    def test_logbook_404_for_nonexistent_component(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}/components/9999/logbook")
        assert resp.status_code == 404

    def test_propeller_logbook(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        cid = _add_component(
            app, acid, comp_type=ComponentType.PROPELLER, time_at_install=100.0
        )
        _add_flight(
            app,
            acid,
            engine_time_counter_start=200.0,
            engine_time_counter_end=201.0,
            flight_date=date(2024, 1, 15),
        )
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}/components/{cid}/logbook")
        assert resp.status_code == 200
        assert b"101.0" in resp.data  # 100 + 1.0 = 101.0 comp hours

    def test_logbook_tbo_overdue(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        cid = _add_component(
            app,
            acid,
            time_at_install=1999.0,
            installed_at=date(2020, 1, 1),
            extras={"tbo_hours": 2000},
        )
        _add_flight(
            app,
            acid,
            engine_time_counter_start=100.0,
            engine_time_counter_end=102.0,
            flight_date=date(2024, 1, 15),
        )
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}/components/{cid}/logbook")
        assert b"Overdue" in resp.data

    def test_logbook_notes_shown(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        cid = _add_component(app, acid)
        _add_flight(
            app,
            acid,
            notes="Engine ran rough at low RPM",
            flight_date=date(2024, 1, 15),
        )
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}/components/{cid}/logbook")
        assert b"Engine ran rough" in resp.data


# ── Aircraft detail: recent flights ───────────────────────────────────────────


class TestDetailRecentFlights:
    def test_detail_shows_recent_flights(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _add_flight(app, acid, dep="EBOS", arr="EBBR")
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}")
        assert resp.status_code == 200
        assert b"EBOS" in resp.data

    def test_detail_shows_empty_state_when_no_flights(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}")
        assert resp.status_code == 200
        assert b"No flights logged yet" in resp.data

    def test_detail_shows_at_most_3_recent_flights(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        hs = 100.0
        for i in range(5):
            _add_flight(
                app,
                acid,
                hobbs_start=hs,
                hobbs_end=hs + 1.0,
                flight_date=date(2024, 1, i + 1),
            )
            hs += 1.0
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}")
        assert resp.status_code == 200
        assert b"2024-01-05" in resp.data
        assert b"2024-01-04" in resp.data
        assert b"2024-01-03" in resp.data
        assert b"2024-01-01" not in resp.data

    def test_detail_shows_component_logbook_link(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _add_component(app, acid, comp_type=ComponentType.ENGINE)
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}")
        assert b"Logbook" in resp.data

    def test_detail_no_logbook_link_for_avionics(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        with app.app_context():
            comp = Component(
                aircraft_id=acid,
                type=ComponentType.AVIONICS,
                make="Garmin",
                model="GTN 650",
            )
            db.session.add(comp)
            db.session.commit()
            comp_id = comp.id
        _login(app, client)
        resp = client.get(f"/aircraft/{acid}")
        # Component logbook URL must not appear for avionics
        assert f"/components/{comp_id}/logbook" not in resp.data.decode()


# ── Coverage gap: no TenantUser → 403 ────────────────────────────────────────


class TestFlightsNoTenantUser:
    def test_aborts_403_when_no_tenant_user(self, app, client):
        with app.app_context():
            tenant = Tenant(name="Other Hangar")
            db.session.add(tenant)
            db.session.flush()
            ac = Aircraft(
                tenant_id=tenant.id, registration="OO-TST", make="X", model="X"
            )
            db.session.add(ac)
            db.session.commit()
            acid = ac.id
        _login_orphan_user(app, client)
        response = client.get(f"/aircraft/{acid}/flights")
        assert response.status_code == 302


# ── Coverage gap: _save_flight validation ────────────────────────────────────


class TestSaveFlightValidation:
    def test_invalid_date_format_shows_error(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "date": "not-a-date",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
            },
        )
        assert resp.status_code == 200
        assert b"valid date" in resp.data

    def test_missing_departure_icao_shows_error(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "date": "2024-06-01",
                "departure_icao": "",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
            },
        )
        assert resp.status_code == 200
        assert b"Departure" in resp.data

    def test_missing_arrival_icao_shows_error(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
            },
        )
        assert resp.status_code == 200
        assert b"Arrival" in resp.data

    def test_negative_hobbs_end_shows_error(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "-1.0",
            },
        )
        assert resp.status_code == 200
        assert b"positive" in resp.data


# ── Phase 31: Other-aircraft flight logging ───────────────────────────────────


# ── Standalone other-aircraft route (/flights/new) ───────────────────────────


class TestStandaloneOtherAircraftRoute:
    """Tests for GET/POST /flights/new (no aircraft_id required)."""

    def test_get_shows_other_aircraft_form(self, app, client):
        _create_user_and_tenant(app)
        _login(app, client)
        resp = client.get("/flights/new")
        assert resp.status_code == 200
        assert b"other_aircraft" in resp.data

    def test_get_prefills_pilot_name(self, app, client):
        with app.app_context():
            tenant = Tenant(name="T")
            db.session.add(tenant)
            db.session.flush()
            user = User(
                email="named@example.com",
                password_hash=_pw_hash.hash("x"),
                is_active=True,
                name="Alice Pilot",
            )
            db.session.add(user)
            db.session.flush()
            db.session.add(
                TenantUser(user_id=user.id, tenant_id=tenant.id, role=Role.PILOT)
            )
            db.session.commit()
            uid = user.id
        with client.session_transaction() as sess:
            sess["user_id"] = uid
        resp = client.get("/flights/new")
        assert resp.status_code == 200
        assert b"Alice Pilot" in resp.data

    def test_post_creates_logbook_entry(self, app, client):
        _create_user_and_tenant(app)
        uid = _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "other_aircraft": "1",
                "other_ac_make_model": "Cessna C172",
                "other_ac_reg": "OO-TST",
                "date": "2026-05-27",
                "departure_icao": "EBNM",
                "arrival_icao": "EBAW",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
                "flight_time": "1.2",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert "/pilot/logbook" in resp.headers["Location"]
        with app.app_context():
            entry = Flight.query.filter_by(pic_user_id=uid).first()
            assert entry is not None
            assert entry.departure_icao == "EBNM"

    def test_post_dual_saves_both_crew_names_as_free_text(self, app, client):
        """Other-aircraft dual flight: the PIC (instructor) and second-crew
        names are stored as typed; only the logged-in user's own slot is
        linked to an account."""
        _create_user_and_tenant(app)
        uid = _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "other_aircraft": "1",
                "other_ac_make_model": "Cessna C172",
                "other_ac_reg": "OO-TST",
                "date": "2026-05-27",
                "departure_icao": "EBNM",
                "arrival_icao": "EBAW",
                "pilot_role": "dual",
                "crew_name_0": "Jan Instructor",
                "crew_name_1": "Me Student",
                "crew_role_1": CrewRole.STUDENT,
                "flight_time": "1.0",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 302
        with app.app_context():
            entry = Flight.query.filter_by(second_crew_user_id=uid).one()
            assert entry.aircraft_id is None
            assert entry.pic_name == "Jan Instructor"
            assert entry.pic_user_id is None
            assert entry.second_crew_name == "Me Student"
            assert entry.second_crew_role == CrewRole.STUDENT

    def test_post_without_pic_name_is_rejected(self, app, client):
        _create_user_and_tenant(app)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "other_aircraft": "1",
                "other_ac_make_model": "Cessna C172",
                "other_ac_reg": "OO-TST",
                "date": "2026-05-27",
                "departure_icao": "EBNM",
                "arrival_icao": "EBAW",
                "pilot_role": "dual",
                "crew_name_0": "",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 200
        assert b"Pilot name is required." in resp.data
        with app.app_context():
            assert Flight.query.count() == 0

    def test_get_suggests_tenant_pilot_names_only(self, app, client):
        """The crew-name datalist lists active pilot-capable users of the
        current tenant — not maintenance/viewer-only users, inactive users,
        or users of another tenant."""
        _uid, tid = _create_user_and_tenant(app)
        with app.app_context():
            other_tenant = Tenant(name="Other Hangar")
            db.session.add(other_tenant)
            db.session.flush()
            for email, name, tenant_id, role, active, is_pilot in [
                ("p@x.com", "Paula Pilot", tid, Role.PILOT, True, False),
                ("i@x.com", "Ivan Instructor", tid, Role.INSTRUCTOR, True, False),
                ("m@x.com", "Mona Mechanic", tid, Role.MAINTENANCE, True, False),
                ("f@x.com", "Frank Flagged", tid, Role.VIEWER, True, True),
                ("g@x.com", "Gone Pilot", tid, Role.PILOT, False, False),
                ("o@x.com", "Outsider Pilot", other_tenant.id, Role.PILOT, True, False),
            ]:
                u = User(
                    email=email,
                    password_hash=_pw_hash.hash("x"),
                    is_active=active,
                    name=name,
                )
                db.session.add(u)
                db.session.flush()
                db.session.add(
                    TenantUser(
                        user_id=u.id,
                        tenant_id=tenant_id,
                        role=role,
                        is_pilot=is_pilot,
                    )
                )
            db.session.commit()
        _login(app, client)
        resp = client.get("/flights/new")
        assert resp.status_code == 200
        html = resp.data.decode()
        datalist = html.split('<datalist id="crew-name-suggestions">', 1)[1].split(
            "</datalist>", 1
        )[0]
        assert 'value="Paula Pilot"' in datalist
        assert 'value="Ivan Instructor"' in datalist
        assert 'value="Frank Flagged"' in datalist
        # The logged-in admin (no name set) shows by the local part of their email.
        assert 'value="pilot"' in datalist
        assert "Mona Mechanic" not in datalist
        assert "Gone Pilot" not in datalist
        assert "Outsider Pilot" not in datalist
        assert 'data-name-ac="crew-name-suggestions"' in html

    def test_get_redirects_when_not_logged_in(self, client):
        resp = client.get("/flights/new")
        assert resp.status_code == 302
        assert "/login" in resp.headers["Location"]


# ── Phase 31: Other-aircraft flight logging ───────────────────────────────────


class TestOtherAircraftFlight:
    """Tests for the 'other aircraft' path in new_flight / _save_other_aircraft_flight."""

    def _post(self, client, acid, data):
        return client.post(
            "/flights/new",
            data={"other_aircraft": "1", **data},
            follow_redirects=True,
        )

    def test_other_aircraft_creates_logbook_entry_not_flight_entry(self, app, client):
        """Unified model: an 'other aircraft' flight still creates exactly
        one Flight row — aircraft_id NULL, other_aircraft_* fields set —
        never a row on the managed aircraft's own airframe log."""
        uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)

        resp = self._post(
            client,
            acid,
            {
                "date": "2026-05-26",
                "departure_icao": "EBNM",
                "arrival_icao": "EBAW",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
                "other_ac_make_model": "Piper PA-28",
                "other_ac_reg": "OO-TST",
                "takeoff_time": "09:00",
                "landing_time": "10:12",
            },
        )
        assert resp.status_code == 200
        with app.app_context():
            assert Flight.query.filter_by(aircraft_id=acid).count() == 0
            entry = Flight.query.filter_by(pic_user_id=uid).first()
            assert entry is not None
            assert entry.aircraft_id is None
            assert entry.other_aircraft_type == "Piper PA-28"
            assert entry.other_aircraft_registration == "OO-TST"
            assert entry.departure_icao == "EBNM"
            assert entry.arrival_icao == "EBAW"
            assert float(entry.flight_time) == 1.2
            assert entry.function_pic is not None
            assert entry.function_dual is None

    def test_other_aircraft_dual_role_sets_function_dual(self, app, client):
        uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)

        resp = self._post(
            client,
            acid,
            {
                "date": "2026-05-26",
                "departure_icao": "EBNM",
                "arrival_icao": "EBAW",
                "crew_name_0": "Test Pilot",
                "pilot_role": "dual",
                "other_ac_make_model": "Cessna C172",
                "other_ac_reg": "OO-TST",
                "takeoff_time": "09:00",
                "landing_time": "09:48",
            },
        )
        assert resp.status_code == 200
        with app.app_context():
            entry = Flight.query.filter_by(second_crew_user_id=uid).first()
            assert entry is not None
            assert float(entry.flight_time) == 0.8
            assert entry.function_dual is not None
            assert entry.function_pic is None

    def test_other_aircraft_missing_role_rejected(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _add_aircraft(app, tid)
        _login(app, client)

        resp = client.post(
            "/flights/new",
            data={
                "other_aircraft": "1",
                "date": "2026-05-26",
                "departure_icao": "EBNM",
                "arrival_icao": "EBAW",
                "crew_name_0": "Test Pilot",
                "pilot_role": "none",
            },
        )
        assert resp.status_code == 200
        assert b"required" in resp.data.lower()

    def test_other_aircraft_redirects_to_logbook(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _add_aircraft(app, tid)
        _login(app, client)

        resp = client.post(
            "/flights/new",
            data={
                "other_aircraft": "1",
                "other_ac_make_model": "Cessna C172",
                "other_ac_reg": "OO-TST",
                "date": "2026-05-26",
                "departure_icao": "EBNM",
                "arrival_icao": "EBAW",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
            },
        )
        assert resp.status_code == 302
        assert "/pilot/logbook" in resp.headers["Location"]

    def test_other_aircraft_pic_name_set_to_pilot_name(self, app, client):
        uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)

        resp = self._post(
            client,
            acid,
            {
                "date": "2026-05-26",
                "departure_icao": "EBNM",
                "arrival_icao": "EBAW",
                "crew_name_0": "John Doe",
                "pilot_role": "pic",
                "other_ac_make_model": "Cessna C172",
                "other_ac_reg": "OO-TST",
            },
        )
        assert resp.status_code == 200
        with app.app_context():
            entry = Flight.query.filter_by(pic_user_id=uid).first()
            assert entry is not None
            assert entry.pic_name == "John Doe"

    def test_normal_new_flight_unchanged(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)

        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2026-05-26",
                "departure_icao": "EBNM",
                "arrival_icao": "EBAW",
                "crew_name_0": "Test Pilot",
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            assert Flight.query.filter_by(aircraft_id=acid).count() == 1

    def test_other_aircraft_missing_date_shows_error(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "other_aircraft": "1",
                "date": "",
                "departure_icao": "EBNM",
                "arrival_icao": "EBAW",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
            },
        )
        assert resp.status_code == 200
        assert b"Date is required" in resp.data

    def test_other_aircraft_invalid_date_format_shows_error(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "other_aircraft": "1",
                "date": "not-a-date",
                "departure_icao": "EBNM",
                "arrival_icao": "EBAW",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
            },
        )
        assert resp.status_code == 200
        assert b"valid date" in resp.data

    def test_other_aircraft_missing_departure_shows_error(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "other_aircraft": "1",
                "date": "2026-05-26",
                "departure_icao": "",
                "arrival_icao": "EBAW",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
            },
        )
        assert resp.status_code == 200
        assert b"Departure" in resp.data

    def test_other_aircraft_missing_arrival_shows_error(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "other_aircraft": "1",
                "date": "2026-05-26",
                "departure_icao": "EBNM",
                "arrival_icao": "",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
            },
        )
        assert resp.status_code == 200
        assert b"Arrival" in resp.data

    def test_other_aircraft_missing_crew_name_shows_error(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "other_aircraft": "1",
                "date": "2026-05-26",
                "departure_icao": "EBNM",
                "arrival_icao": "EBAW",
                "crew_name_0": "",
                "pilot_role": "pic",
            },
        )
        assert resp.status_code == 200
        assert b"Pilot" in resp.data

    def test_no_aircraft_selected_shows_error(self, app, client):
        _create_user_and_tenant(app)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                # neither aircraft_id nor other_aircraft=1
                "date": "2026-05-26",
                "departure_icao": "EBNM",
                "arrival_icao": "EBAW",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
            },
        )
        assert resp.status_code == 200
        assert b"select an aircraft" in resp.data.lower()

    def test_other_aircraft_missing_make_model_shows_error(self, app, client):
        _create_user_and_tenant(app)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "other_aircraft": "1",
                "other_ac_make_model": "",
                "other_ac_reg": "OO-TST",
                "date": "2026-05-26",
                "departure_icao": "EBNM",
                "arrival_icao": "EBAW",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
            },
        )
        assert resp.status_code == 200
        assert b"Aircraft type" in resp.data

    def test_other_aircraft_missing_registration_shows_error(self, app, client):
        _create_user_and_tenant(app)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "other_aircraft": "1",
                "other_ac_make_model": "Cessna C172",
                "other_ac_reg": "",
                "date": "2026-05-26",
                "departure_icao": "EBNM",
                "arrival_icao": "EBAW",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
            },
        )
        assert resp.status_code == 200
        assert b"registration" in resp.data

    def test_other_aircraft_invalid_departure_time_shows_error(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "other_aircraft": "1",
                "date": "2026-05-26",
                "departure_icao": "EBNM",
                "arrival_icao": "EBAW",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
                "departure_time": "not-a-time",
            },
        )
        assert resp.status_code == 200
        assert b"Departure time" in resp.data

    def test_other_aircraft_invalid_arrival_time_shows_error(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "other_aircraft": "1",
                "date": "2026-05-26",
                "departure_icao": "EBNM",
                "arrival_icao": "EBAW",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
                "arrival_time": "99:99",
            },
        )
        assert resp.status_code == 200
        assert b"Arrival time" in resp.data

    def test_other_aircraft_manual_flight_time_ignored_stays_none(self, app, client):
        """flight_time is never taken as free-text user input on the
        'other aircraft' path either — with no takeoff/landing times given
        (no counters exist for a standalone entry), a posted value is
        simply ignored rather than accepted."""
        uid, tid = _create_user_and_tenant(app)
        _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "other_aircraft": "1",
                "date": "2026-05-26",
                "departure_icao": "EBNM",
                "arrival_icao": "EBAW",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
                "other_ac_make_model": "Piper PA-28",
                "other_ac_reg": "OO-TST",
                "flight_time": "-1.0",
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            entry = Flight.query.filter_by(pic_user_id=uid).first()
            assert entry is not None
            assert entry.flight_time is None


# ── Coverage: _save_flight edge cases ────────────────────────────────────────


class TestSaveFlightEdgeCases:
    """Covers remaining edge-case paths in _save_flight."""

    def _base_data(self, acid, **kwargs):
        data = {
            "aircraft_id": str(acid),
            "date": "2024-06-01",
            "departure_icao": "EBOS",
            "arrival_icao": "EBBR",
            "flight_time_counter_start": "100.0",
            "flight_time_counter_end": "101.5",
            "crew_name_0": "Test Pilot",
            "crew_role_0": "PIC",
        }
        data.update(kwargs)
        return data

    def test_invalid_departure_time_shows_error(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data=self._base_data(acid, departure_time="not-a-time"),
        )
        assert resp.status_code == 200
        assert b"Departure time" in resp.data

    def test_invalid_arrival_time_shows_error(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data=self._base_data(acid, arrival_time="99:99"),
        )
        assert resp.status_code == 200
        assert b"Arrival time" in resp.data

    # test_invalid_pilot_departure_time_shows_error,
    # test_invalid_pilot_arrival_time_shows_error,
    # test_pilot_log_times_default_to_aircraft_log_times, and
    # test_pilot_log_times_can_override_aircraft_log_times removed: they
    # exercised a separate pilot_departure_time/pilot_arrival_time form
    # override (writing a different value onto the old PilotLogbookEntry
    # than the FlightEntry's own departure_time/arrival_time). The unified
    # Flight model has exactly one departure_time/arrival_time column, and
    # neither the form nor form_parsing.py accepts a "pilot_departure_time"/
    # "pilot_arrival_time" field anymore — there is nothing left to override.

    def test_no_aircraft_selected_shows_error(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "crew_name_0": "Test Pilot",
            },
        )
        assert resp.status_code == 200
        assert b"Please select an aircraft" in resp.data

    def test_tach_only_derives_flight_time(self, app, client):
        """Aircraft with has_flight_counter=False uses engine counter diff as flight time."""
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        with app.app_context():
            ac = db.session.get(Aircraft, acid)
            ac.has_flight_counter = False
            ac.flight_counter_offset = 0.0
            db.session.commit()
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "crew_name_0": "Test Pilot",
                "engine_time_counter_start": "500.0",
                "engine_time_counter_end": "501.3",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 302
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe is not None
            assert float(fe.flight_time) == 1.3

    def test_tach_only_subtracts_nonzero_flight_counter_offset(self, app, client):
        """A nonzero flight_counter_offset (e.g. taxi/warm-up time baked into the
        tach reading) must actually be subtracted, not just accepted as 0.0."""
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        with app.app_context():
            ac = db.session.get(Aircraft, acid)
            ac.has_flight_counter = False
            ac.flight_counter_offset = 0.4
            db.session.commit()
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "crew_name_0": "Test Pilot",
                "engine_time_counter_start": "500.0",
                "engine_time_counter_end": "501.3",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 302
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe is not None
            # (501.3 - 500.0) - 0.4 = 0.9, not 1.3
            assert float(fe.flight_time) == 0.9

    def test_tach_only_floors_flight_time_at_zero(self, app, client):
        """When the counter offset exceeds the raw counter diff (e.g. a counter
        entered backwards, or an offset larger than the actual flight), flight
        time must floor at 0.0 rather than go negative."""
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        with app.app_context():
            ac = db.session.get(Aircraft, acid)
            ac.has_flight_counter = False
            ac.flight_counter_offset = 5.0
            db.session.commit()
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "crew_name_0": "Test Pilot",
                "engine_time_counter_start": "500.0",
                "engine_time_counter_end": "501.3",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 302
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe is not None
            assert float(fe.flight_time) == 0.0

    def test_negative_passenger_count_shows_error(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data=self._base_data(acid, passenger_count="-1"),
        )
        assert resp.status_code == 200
        assert b"Passenger" in resp.data

    def test_landing_count_derived_from_day_plus_night(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data=self._base_data(acid, landings_day="3", landings_night="1"),
            follow_redirects=False,
        )
        assert resp.status_code == 302
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe is not None
            assert fe.landing_count == 4

    def test_landing_count_none_when_pilot_fields_absent(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data=self._base_data(acid),
            follow_redirects=False,
        )
        assert resp.status_code == 302
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe is not None
            assert fe.landing_count is None

    def test_negative_fuel_added_before_qty_shows_error(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data=self._base_data(acid, fuel_added_before_qty="-5"),
        )
        assert resp.status_code == 200
        assert b"Fuel" in resp.data

    def test_negative_fuel_added_after_qty_shows_error(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data=self._base_data(acid, fuel_added_after_qty="-5"),
        )
        assert resp.status_code == 200
        assert b"Fuel" in resp.data

    def test_fuel_added_before_and_after_both_save_independently(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data=self._base_data(
                acid,
                fuel_added_before_qty="20",
                fuel_added_before_unit="L",
                fuel_added_after_qty="15",
                fuel_added_after_unit="L",
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 302
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe is not None
            assert float(fe.fuel_added_before_qty) == 20.0
            assert float(fe.fuel_added_after_qty) == 15.0

    def test_negative_fuel_remaining_shows_error(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data=self._base_data(acid, fuel_remaining_qty="-5"),
        )
        assert resp.status_code == 200
        assert b"Fuel" in resp.data

    def test_second_crew_member_saved(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        client.post(
            "/flights/new",
            data=self._base_data(
                acid, crew_name_1="Co-Pilot Jones", crew_role_1="COPILOT"
            ),
        )
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe is not None
            assert fe.pic_name == "Test Pilot"
            assert fe.second_crew_name == "Co-Pilot Jones"
            assert fe.second_crew_role == "COPILOT"


# ── Coverage: flight hour milestone ──────────────────────────────────────────


class TestFlightHourMilestone:
    def test_crossing_100h_milestone_flashes_message(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        with app.app_context():
            fe_seed = Flight(
                aircraft_id=acid,
                date=date(2024, 1, 1),
                departure_icao="EBOS",
                arrival_icao="EBBR",
                flight_time=99.0,
            )
            db.session.add(fe_seed)
            db.session.commit()
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time": "1.5",
                "crew_name_0": "Test Pilot",
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        assert b"100" in resp.data


# ── Phase 31b: coverage for GPS, duplicate detection, detach/delete paths ─────


class TestPhase31bCoverage:
    """Fill gaps in flights/routes.py coverage introduced by Phase 31b."""

    def test_edit_nonexistent_flight_returns_404(self, app, client):
        _create_user_and_tenant(app)
        _login(app, client)
        resp = client.get("/flights/999999/edit")
        assert resp.status_code == 404

    def test_invalid_pilot_role_normalised_to_none(self, app, client):
        uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2026-05-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "crew_name_0": "Test Pilot",
                "pilot_role": "not_a_valid_role",
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            # An invalid pilot_role normalises to "none" — this user isn't
            # claiming an identity slot on the (still-created) Flight row.
            assert (
                Flight.query.filter(
                    db.or_(Flight.pic_user_id == uid, Flight.second_crew_user_id == uid)
                ).count()
                == 0
            )

    def test_optional_pilot_log_fields(self, app, client):
        uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2026-05-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
                "flight_time": "1.5",
                "night_time": "0.5",
                "instrument_time": "abc",  # invalid → _parse_dec exception path
                "multi_pilot": "-0.1",  # negative → _parse_dec returns None
                "landings_day": "1",
                "landings_night": "0",
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            pe = Flight.query.filter_by(pic_user_id=uid).first()
            assert pe is not None
            assert float(pe.night_time) == 0.5
            assert pe.instrument_time is None
            assert pe.multi_pilot is None

    def test_gps_hidden_fields_create_track_and_link(self, app, client):
        import json as _json

        from models import GpsTrack  # pyright: ignore[reportMissingImports]

        uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        geojson = {
            "type": "Feature",
            "geometry": {
                "type": "LineString",
                "coordinates": [[4.0, 51.0], [4.1, 51.1]],
            },
            "properties": {},
        }
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2026-05-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
                "flight_time": "1.5",
                "gps_filename": "track.gpx",
                "gps_block_off_utc": "2026-05-01T10:00:00+00:00",
                "gps_block_on_utc": "2026-05-01T11:30:00+00:00",
                "gps_geojson": _json.dumps(geojson),
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            gt = GpsTrack.query.first()
            assert gt is not None
            assert gt.source_filename == "track.gpx"
            fe = Flight.query.filter_by(aircraft_id=acid).first()
            assert fe is not None
            assert fe.gps_track_id == gt.id
            assert fe.block_off_utc is not None
            assert fe.block_on_utc is not None
            assert fe.pic_user_id == uid

    def test_parse_gps_action_invalid_file_flashes_warning(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "action": "parse_gps",
                "aircraft_id": str(acid),
                "gps_file": (BytesIO(b"not valid gps data"), "track.gpx"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert resp.status_code == 200
        assert b"parse" in resp.data.lower() or b"GPS" in resp.data

    def test_duplicate_detected_with_overlapping_block_times(self, app, client):
        import json as _json
        from datetime import datetime

        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        with app.app_context():
            fe_seed = Flight(
                aircraft_id=acid,
                date=date(2026, 5, 1),
                departure_icao="EBOS",
                arrival_icao="EBBR",
                block_off_utc=datetime(2026, 5, 1, 10, 0, tzinfo=UTC),
                block_on_utc=datetime(2026, 5, 1, 11, 0, tzinfo=UTC),
            )
            db.session.add(fe_seed)
            db.session.commit()
        geojson = {
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": []},
            "properties": {},
        }
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2026-05-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
                "gps_block_off_utc": "2026-05-01T10:30:00+00:00",
                "gps_block_on_utc": "2026-05-01T11:30:00+00:00",
                "gps_geojson": _json.dumps(geojson),
            },
        )
        assert resp.status_code == 200
        assert b"already exists" in resp.data or b"duplicate" in resp.data.lower()

    def test_duplicate_detected_by_date_dep_arr(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        with app.app_context():
            fe_seed = Flight(
                aircraft_id=acid,
                date=date(2026, 5, 2),
                departure_icao="EBOS",
                arrival_icao="EBBR",
            )
            db.session.add(fe_seed)
            db.session.commit()
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2026-05-02",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
            },
        )
        assert resp.status_code == 200
        assert b"already exists" in resp.data or b"duplicate" in resp.data.lower()

    def test_duplicate_pilot_log_shows_duplicate_ui(self, app, client):
        uid, _tid = _create_user_and_tenant(app)
        _login(app, client)
        with app.app_context():
            pe_seed = Flight(
                pic_user_id=uid,
                date=date(2026, 5, 3),
                departure_icao="EBNM",
                arrival_icao="EBAW",
            )
            db.session.add(pe_seed)
            db.session.commit()
        resp = client.post(
            "/flights/new",
            data={
                "other_aircraft": "1",
                "other_ac_make_model": "Cessna C172",
                "other_ac_reg": "OO-TST",
                "date": "2026-05-03",
                "departure_icao": "EBNM",
                "arrival_icao": "EBAW",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
            },
        )
        assert resp.status_code == 200
        assert b"already exists" in resp.data or b"duplicate" in resp.data.lower()

    def test_link_gps_links_track_to_existing_flight(self, app, client):
        import json as _json

        from models import GpsTrack  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        with app.app_context():
            fe_seed = Flight(
                aircraft_id=acid,
                date=date(2026, 5, 4),
                departure_icao="EBOS",
                arrival_icao="EBBR",
            )
            db.session.add(fe_seed)
            db.session.commit()
            feid = fe_seed.id
        geojson = {
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": []},
            "properties": {},
        }
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2026-05-04",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
                "duplicate_action": "link_gps",
                "gps_geojson": _json.dumps(geojson),
                "gps_filename": "track.gpx",
            },
        )
        assert resp.status_code == 302
        with app.app_context():
            gt = GpsTrack.query.first()
            assert gt is not None
            fe2 = db.session.get(Flight, feid)
            assert fe2.gps_track_id == gt.id

    def test_link_gps_no_match_flashes_warning(self, app, client):
        _create_user_and_tenant(app)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "other_aircraft": "1",
                "other_ac_make_model": "Cessna C172",
                "other_ac_reg": "OO-TST",
                "date": "2026-05-05",
                "departure_icao": "EBNM",
                "arrival_icao": "EBAW",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
                "duplicate_action": "link_gps",
                # No gps_geojson or gps_filename → triggers "no match" path
            },
        )
        assert resp.status_code == 302

    def test_edit_with_linked_pilot_log_updates_existing_entry(self, app, client):
        """Unified model: a Flight row that's both this pilot's own entry
        (pic_user_id set) and on the managed aircraft's log (aircraft_id
        set) is one row — editing it updates that same row in place, never
        creates a second one."""
        uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        with app.app_context():
            fe = Flight(
                aircraft_id=acid,
                pic_user_id=uid,
                date=date(2026, 5, 6),
                departure_icao="EBOS",
                arrival_icao="EBBR",
            )
            db.session.add(fe)
            db.session.commit()
            feid = fe.id
        resp = client.post(
            f"/flights/{feid}/edit",
            data={
                "aircraft_id": str(acid),
                "date": "2026-05-06",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            # Same row updated, not a duplicate created
            assert Flight.query.filter_by(pic_user_id=uid).count() == 1
            fe2 = db.session.get(Flight, feid)
            assert fe2 is not None
            assert fe2.pic_user_id == uid
            assert float(fe2.flight_time) == 1.5

    def test_clearing_pilot_role_unclaims_identity_slot(self, app, client):
        """Unified model: the old detach/delete choice for a linked pilot
        log entry is gone — submitting pilot_role="none" on an edit just
        clears the current user's identity (and function_*) from whichever
        slot they occupied, leaving the rest of the row (and the row itself,
        since it's still on the aircraft's airframe log) untouched."""
        uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        with app.app_context():
            fe = Flight(
                aircraft_id=acid,
                pic_user_id=uid,
                function_pic=1.5,
                date=date(2026, 5, 7),
                departure_icao="EBOS",
                arrival_icao="EBBR",
            )
            db.session.add(fe)
            db.session.commit()
            feid = fe.id
        resp = client.post(
            f"/flights/{feid}/edit",
            data={
                "aircraft_id": str(acid),
                "date": "2026-05-07",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "crew_name_0": "Test Pilot",
                "pilot_role": "none",
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            fe2 = db.session.get(Flight, feid)
            assert fe2 is not None
            assert fe2.pic_user_id is None
            assert fe2.function_pic is None

    def test_clearing_pilot_role_unclaims_second_crew_slot(self, app, client):
        """Mirror of the above for the second-crew slot: the logged-in user
        occupies second_crew_user_id (not pic_user_id) on this flight, so
        clearing their role must un-claim that slot specifically."""
        uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        with app.app_context():
            fe = Flight(
                aircraft_id=acid,
                pic_name="Other Pilot",
                second_crew_user_id=uid,
                second_crew_name="Test Pilot",
                second_crew_role=CrewRole.COPILOT,
                function_dual=1.5,
                date=date(2026, 5, 7),
                departure_icao="EBOS",
                arrival_icao="EBBR",
            )
            db.session.add(fe)
            db.session.commit()
            feid = fe.id
        resp = client.post(
            f"/flights/{feid}/edit",
            data={
                "aircraft_id": str(acid),
                "date": "2026-05-07",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "crew_name_0": "Other Pilot",
                "pilot_role": "none",
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            fe2 = db.session.get(Flight, feid)
            assert fe2 is not None
            assert fe2.second_crew_user_id is None
            assert fe2.function_dual is None

    def test_parse_gps_import_error_returns_warning(self, app, client):
        """Lines 166-167: ImportError inside _parse_gps_upload returns None."""
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        with patch.dict(sys.modules, {"aircraft.gps_import": None}):
            resp = client.post(
                "/flights/new",
                data={
                    "action": "parse_gps",
                    "aircraft_id": str(acid),
                    "gps_file": (BytesIO(_gpx_bytes()), "track.gpx"),
                },
                content_type="multipart/form-data",
                follow_redirects=True,
            )
        assert resp.status_code == 200

    def test_parse_gps_disallowed_extension_returns_warning(self, app, client):
        """Line 171: disallowed extension returns None from _parse_gps_upload."""
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "action": "parse_gps",
                "aircraft_id": str(acid),
                "gps_file": (BytesIO(b"some data"), "track.txt"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert resp.status_code == 200

    def test_parse_gps_no_segments_returns_warning(self, app, client):
        """Lines 175-176, 179-180: parse succeeds but detect_segments returns []."""
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "action": "parse_gps",
                "aircraft_id": str(acid),
                "gps_file": (
                    BytesIO(_gpx_bytes(speeds_ms=[0.0, 0.0, 0.0])),
                    "track.gpx",
                ),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert resp.status_code == 200

    def test_parse_gps_success_stores_prefill(self, app, client):
        """Lines 175-176, 181-182, 466-485: valid flight GPX pre-fills the form."""
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "action": "parse_gps",
                "aircraft_id": str(acid),
                "gps_file": (BytesIO(_gpx_bytes()), "flight.gpx"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert resp.status_code == 200
        assert (
            b"GPS" in resp.data
            or b"pre-fill" in resp.data.lower()
            or b"parsed" in resp.data.lower()
        )

    def test_parse_gps_on_edit_redirects_to_edit_flight(self, app, client):
        """Line 491: action=parse_gps on the edit route redirects back to edit."""
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        with app.app_context():
            fe = Flight(
                aircraft_id=acid,
                date=date(2026, 5, 14),
                departure_icao="EBOS",
                arrival_icao="EBBR",
            )
            db.session.add(fe)
            db.session.commit()
            feid = fe.id
        resp = client.post(
            f"/flights/{feid}/edit",
            data={
                "action": "parse_gps",
                "aircraft_id": str(acid),
                "gps_file": (BytesIO(b"not valid gps data"), "track.gpx"),
            },
            content_type="multipart/form-data",
        )
        assert resp.status_code == 302
        assert f"/flights/{feid}/edit" in resp.headers["Location"]

    def test_edit_excludes_self_from_block_time_duplicate_check(self, app, client):
        """Line 218: editing a flight with overlapping block times excludes itself."""
        import json as _json
        from datetime import datetime

        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        with app.app_context():
            fe = Flight(
                aircraft_id=acid,
                date=date(2026, 5, 15),
                departure_icao="EBOS",
                arrival_icao="EBBR",
                block_off_utc=datetime(2026, 5, 15, 10, 0, tzinfo=UTC),
                block_on_utc=datetime(2026, 5, 15, 11, 0, tzinfo=UTC),
            )
            db.session.add(fe)
            db.session.commit()
            feid = fe.id
        geojson = {
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": []},
            "properties": {},
        }
        resp = client.post(
            f"/flights/{feid}/edit",
            data={
                "aircraft_id": str(acid),
                "date": "2026-05-15",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
                "flight_time": "1.0",
                "gps_block_off_utc": "2026-05-15T10:00:00+00:00",
                "gps_block_on_utc": "2026-05-15T11:00:00+00:00",
                "gps_geojson": _json.dumps(geojson),
            },
        )
        # Without exclude_flight_id the flight would match itself; with it, the edit saves.
        assert resp.status_code == 302

    def test_find_duplicate_excludes_own_flight_id(self, app, client):
        """Unified model: `exclude_flight_id` is the only exclusion
        parameter now (the old separate `exclude_pilot_entry_id` is gone —
        a pilot's own standalone entry and this id are the same row)."""
        uid, _tid = _create_user_and_tenant(app)
        _login(app, client)
        with app.app_context():
            pe = Flight(
                pic_user_id=uid,
                date=date(2026, 5, 16),
                departure_icao="EBNM",
                arrival_icao="EBAW",
            )
            db.session.add(pe)
            db.session.commit()
            peid = pe.id

        with app.app_context():
            from flights.routes import (
                _find_duplicate_flight,  # pyright: ignore[reportMissingImports]
            )

            result = _find_duplicate_flight(
                aircraft_id=None,
                pilot_user_id=uid,
                date=date(2026, 5, 16),
                dep_icao="EBNM",
                arr_icao="EBAW",
                block_off=None,
                block_on=None,
            )
            assert result is not None
            assert result["type"] == "pilot"

            excluded = _find_duplicate_flight(
                aircraft_id=None,
                pilot_user_id=uid,
                date=date(2026, 5, 16),
                dep_icao="EBNM",
                arr_icao="EBAW",
                block_off=None,
                block_on=None,
                exclude_flight_id=peid,
            )
            assert excluded is None

    def test_edit_excludes_own_flight_from_duplicate_check(self, app, client):
        """Editing a Flight (aircraft_id + pic_user_id both set — the normal
        case for a flight logged via this form by its own pilot) must not
        flag it as a duplicate of itself."""
        uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        with app.app_context():
            fe = Flight(
                aircraft_id=acid,
                pic_user_id=uid,
                date=date(2026, 5, 20),
                departure_icao="EBOS",
                arrival_icao="EBBR",
                flight_time=1.0,
            )
            db.session.add(fe)
            db.session.commit()
            feid = fe.id
        resp = client.post(
            f"/flights/{feid}/edit",
            data={
                "aircraft_id": str(acid),
                "date": "2026-05-20",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
                "flight_time": "1.0",
            },
        )
        assert resp.status_code == 302

    def _two_local_flights(self, app, uid, acid):
        """Two local flights from one field on one day, with no block times."""
        with app.app_context():
            ids = []
            for takeoff, landing in (
                (time(7, 47), time(8, 11)),
                (time(7, 42), time(8, 7)),
            ):
                flight = Flight(
                    aircraft_id=acid,
                    pic_user_id=uid,
                    date=date(2023, 10, 3),
                    departure_icao="EBOS",
                    arrival_icao="EBOS",
                    takeoff_time=takeoff,
                    landing_time=landing,
                    flight_time=0.4,
                )
                db.session.add(flight)
                db.session.flush()
                ids.append(flight.id)
            db.session.commit()
            return ids

    def _edit_times(self, client, acid, feid, takeoff, landing):
        return client.post(
            f"/flights/{feid}/edit",
            data={
                "aircraft_id": str(acid),
                "date": "2023-10-03",
                "departure_icao": "EBOS",
                "arrival_icao": "EBOS",
                "takeoff_time": takeoff,
                "landing_time": landing,
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
                "flight_time": "0.4",
            },
        )

    def test_a_later_local_flight_the_same_day_is_not_a_duplicate(self, app, client):
        """Correcting a local flight's times to an hour later, clear of the
        day's other local flight, saves it (it was refused as a duplicate)."""
        uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        _first, second = self._two_local_flights(app, uid, acid)
        resp = self._edit_times(client, acid, second, "08:42", "09:07")
        assert resp.status_code == 302
        with app.app_context():
            assert db.session.get(Flight, second).takeoff_time == time(8, 42)

    def test_overlapping_or_unknown_times_still_ask(self, app, client):
        uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        _first, second = self._two_local_flights(app, uid, acid)
        for takeoff, landing in (("08:00", "08:30"), ("", ""), ("23:50", "00:20")):
            resp = self._edit_times(client, acid, second, takeoff, landing)
            assert resp.status_code == 200, (takeoff, landing)
            # Editing: worded as an overlap of this same flight, not a new one.
            page = resp.get_data(as_text=True)
            assert "This flight would overlap another one" in page
            assert "nothing new is created" in page
            assert "Save anyway" in page and "Create anyway" not in page
            assert f"/flights/{_first}" in page  # the other flight's link

    def test_overlap_rules(self):
        from flights.routes import _overlap  # pyright: ignore[reportMissingImports]

        assert _overlap(time(8), time(9), time(8, 30), time(10))
        assert not _overlap(time(8), time(9), time(9), time(10))  # back to back
        assert _overlap(time(8), time(9), None, time(10))
        assert _overlap(time(8), time(9), time(23), time(1))  # across midnight

    def test_a_day_is_sorted_by_the_time_shown_then_by_counter(self, app, client):
        """Takeoff times when there are no block times (an airframe
        logbook), then the flight counter where times are missing, then the
        order of entry."""
        uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        with app.app_context():
            # Entered out of order, as a forgotten flight added later would be.
            for route, takeoff, counter in (
                ("EBOS", time(17, 30), 1045.8),
                ("EBAW", time(8, 0), 1041.0),
                ("EBBR", None, 1047.2),
                ("EBKT", None, 1046.5),
                ("EBCI", time(11, 50), 1044.0),
            ):
                db.session.add(
                    Flight(
                        aircraft_id=acid,
                        pic_user_id=uid,
                        date=date(2023, 2, 6),
                        departure_icao=route,
                        arrival_icao=route,
                        takeoff_time=takeoff,
                        landing_time=None,
                        flight_time_counter_start=counter,
                    )
                )
            db.session.commit()
        page = client.get(f"/aircraft/{acid}/flights?order=asc").text
        rows = page[page.index("<tbody") :]
        order = sorted(
            ("EBAW", "EBCI", "EBOS", "EBKT", "EBBR"), key=lambda icao: rows.index(icao)
        )
        # Times first; the two without a time after them, by counter.
        assert order == ["EBAW", "EBCI", "EBOS", "EBKT", "EBBR"]

    def test_a_flight_row_link_opens_its_page_highlighted(self, app, client):
        """?flight_row=<id> (the data checks' logbook link) opens the page
        holding that flight, with its row highlighted."""
        uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        with app.app_context():
            ids = []
            for day in range(1, 26):
                flight = Flight(
                    aircraft_id=acid,
                    pic_user_id=uid,
                    date=date(2023, 10, day),
                    departure_icao="EBOS",
                    arrival_icao="EBOS",
                    takeoff_time=time(8, 42),
                    landing_time=time(9, 7),
                )
                db.session.add(flight)
                db.session.flush()
                ids.append(flight.id)
            db.session.commit()
        # Newest first, 20 a page: the oldest flight is on page 2.
        page = client.get(f"/aircraft/{acid}/flights?flight_row={ids[0]}").text
        assert "01 Oct 2023" in page and "25 Oct 2023" not in page
        assert page.count(" oh-logbook-focus") == 3  # card, condensed row, full row
        assert "08:42–09:07" in page  # takeoff–landing when no block times
        # An explicit page wins; an unknown flight opens the first page.
        page = client.get(f"/aircraft/{acid}/flights?flight_row={ids[0]}&page=1").text
        assert "25 Oct 2023" in page
        page = client.get(f"/aircraft/{acid}/flights?flight_row=999999").text
        assert "25 Oct 2023" in page and " oh-logbook-focus" not in page

    def test_invalid_gps_hidden_fields_silently_ignored(self, app, client):
        """Lines 720-721, 725-726, 732-733: bad datetime/JSON in GPS hidden fields."""
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2026-05-17",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
                "flight_time": "1.0",
                "gps_block_off_utc": "not-a-datetime",
                "gps_block_on_utc": "also-not-a-datetime",
                "gps_geojson": "not-valid-json{{{",
                "gps_filename": "track.gpx",
            },
        )
        assert resp.status_code == 302

    def test_link_gps_updates_own_pilot_flight(self, app, client):
        """link_gps on a Flight that's both on the aircraft's airframe log
        and this pilot's own entry (aircraft_id + pic_user_id both set) —
        there's only one gps_track_id to set on the unified row."""
        import json as _json

        from models import GpsTrack  # pyright: ignore[reportMissingImports]

        uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        with app.app_context():
            fe = Flight(
                aircraft_id=acid,
                pic_user_id=uid,
                date=date(2026, 5, 18),
                departure_icao="EBOS",
                arrival_icao="EBBR",
            )
            db.session.add(fe)
            db.session.commit()
            feid = fe.id
        geojson = {
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": []},
            "properties": {},
        }
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2026-05-18",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
                "duplicate_action": "link_gps",
                "gps_geojson": _json.dumps(geojson),
                "gps_filename": "track.gpx",
            },
        )
        assert resp.status_code == 302
        with app.app_context():
            gt = GpsTrack.query.first()
            assert gt is not None
            fe2 = db.session.get(Flight, feid)
            assert fe2.gps_track_id == gt.id

    def test_link_gps_attaches_to_standalone_flight(self, app, client):
        """link_gps against a standalone (aircraft_id NULL) pilot-only
        Flight row — the "pilot" match branch of _find_duplicate_flight."""
        import json as _json

        from models import GpsTrack  # pyright: ignore[reportMissingImports]

        uid, _tid = _create_user_and_tenant(app)
        _login(app, client)
        with app.app_context():
            pe = Flight(
                pic_user_id=uid,
                date=date(2026, 5, 19),
                departure_icao="EBNM",
                arrival_icao="EBAW",
            )
            db.session.add(pe)
            db.session.commit()
            peid = pe.id
        geojson = {
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": []},
            "properties": {},
        }
        resp = client.post(
            "/flights/new",
            data={
                "other_aircraft": "1",
                "other_ac_make_model": "Cessna C172",
                "other_ac_reg": "OO-TST",
                "date": "2026-05-19",
                "departure_icao": "EBNM",
                "arrival_icao": "EBAW",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
                "duplicate_action": "link_gps",
                "gps_geojson": _json.dumps(geojson),
                "gps_filename": "track.gpx",
            },
        )
        assert resp.status_code == 302
        with app.app_context():
            gt = GpsTrack.query.first()
            assert gt is not None
            pe2 = db.session.get(Flight, peid)
            assert pe2.gps_track_id == gt.id

    def test_edit_with_existing_gps_track_updates_it(self, app, client):
        """Lines 802-811: editing a flight with an existing GpsTrack updates it in place."""
        import json as _json

        from models import GpsTrack  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        with app.app_context():
            old_track = GpsTrack(
                source_filename="old.gpx",
                departure_icao="EBOS",
                arrival_icao="EBBR",
            )
            db.session.add(old_track)
            db.session.flush()
            fe = Flight(
                aircraft_id=acid,
                date=date(2026, 5, 20),
                departure_icao="EBOS",
                arrival_icao="EBBR",
                gps_track_id=old_track.id,
            )
            db.session.add(fe)
            db.session.commit()
            feid = fe.id
            old_track_id = old_track.id
        new_geojson = {
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": [[4.0, 51.0]]},
            "properties": {},
        }
        resp = client.post(
            f"/flights/{feid}/edit",
            data={
                "aircraft_id": str(acid),
                "date": "2026-05-20",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "crew_name_0": "Test Pilot",
                "pilot_role": "pic",
                "flight_time": "1.0",
                "gps_filename": "new.gpx",
                "gps_block_off_utc": "2026-05-20T09:00:00+00:00",
                "gps_block_on_utc": "2026-05-20T10:00:00+00:00",
                "gps_geojson": _json.dumps(new_geojson),
            },
        )
        assert resp.status_code == 302
        with app.app_context():
            gt = db.session.get(GpsTrack, old_track_id)
            assert gt is not None
            assert gt.source_filename == "new.gpx"
            assert gt.geojson is not None
            assert GpsTrack.query.count() == 1

    def test_parse_gps_api_no_file_returns_error(self, app, client):
        """Lines 460-469: /flights/parse-gps with no file returns JSON error."""
        _create_user_and_tenant(app)
        _login(app, client)
        resp = client.post(
            "/flights/parse-gps", data={}, content_type="multipart/form-data"
        )
        assert resp.status_code == 200
        assert resp.get_json()["success"] is False

    def test_parse_gps_api_invalid_file_returns_error(self, app, client):
        """Lines 470-479: /flights/parse-gps with unparseable file returns JSON error."""
        _create_user_and_tenant(app)
        _login(app, client)
        resp = client.post(
            "/flights/parse-gps",
            data={"gps_file": (BytesIO(b"not gps data"), "track.gpx")},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 200
        assert resp.get_json()["success"] is False

    def test_parse_gps_api_valid_file_returns_prefill(self, app, client):
        """Lines 480+: /flights/parse-gps with a valid flight GPX returns pre-fill JSON."""
        _create_user_and_tenant(app)
        _login(app, client)
        resp = client.post(
            "/flights/parse-gps",
            data={"gps_file": (BytesIO(_gpx_bytes()), "flight.gpx")},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["data"]["filename"] == "flight.gpx"
        assert "date" in data["data"]
        assert data["duplicate"] is None

    def test_parse_gps_api_returns_duplicate_when_pilot_log_matches(self, app, client):
        uid, _tid = _create_user_and_tenant(app)
        _login(app, client)
        gpx = _gpx_bytes()
        # First parse to discover the date/route the GPX produces
        resp1 = client.post(
            "/flights/parse-gps",
            data={"gps_file": (BytesIO(gpx), "flight.gpx")},
            content_type="multipart/form-data",
        )
        d = resp1.get_json()["data"]
        with app.app_context():
            pe = Flight(
                pic_user_id=uid,
                date=date.fromisoformat(d["date"]),
                departure_icao=d["departure_icao"],
                arrival_icao=d["arrival_icao"],
            )
            db.session.add(pe)
            db.session.commit()
        resp2 = client.post(
            "/flights/parse-gps",
            data={"gps_file": (BytesIO(gpx), "flight.gpx")},
            content_type="multipart/form-data",
        )
        result = resp2.get_json()
        assert result["success"] is True
        assert result["duplicate"] is not None
        assert result["duplicate"]["dep"] == d["departure_icao"]
        assert result["duplicate"]["arr"] == d["arrival_icao"]

    def test_parse_gps_api_does_not_leak_other_tenant_duplicate(self, app, client):
        """A user cannot probe another tenant's Flight existence/id by
        submitting that tenant's aircraft_id on the parse-gps AJAX endpoint."""
        from datetime import datetime

        _create_user_and_tenant(app)
        _uid_b, tid_b = _create_user_and_tenant(app, "victim@example.com")
        other_ac_id = _add_aircraft(app, tid_b, "OO-VIC")
        with app.app_context():
            db.session.add(
                Flight(
                    aircraft_id=other_ac_id,
                    date=date(2024, 6, 1),
                    departure_icao="EBOS",
                    arrival_icao="EBBR",
                    block_off_utc=datetime(2024, 6, 1, 10, 0, tzinfo=UTC),
                    block_on_utc=datetime(2024, 6, 1, 10, 3, tzinfo=UTC),
                )
            )
            db.session.commit()

        _login(app, client, email="pilot@example.com")
        resp = client.post(
            "/flights/parse-gps",
            data={
                "gps_file": (BytesIO(_gpx_bytes()), "flight.gpx"),
                "aircraft_id": str(other_ac_id),
            },
            content_type="multipart/form-data",
        )
        assert resp.status_code == 200
        assert resp.get_json()["duplicate"] is None

    def test_parse_gps_api_returns_suggested_aircraft_for_known_device(
        self, app, client
    ):
        """Lines 534-541: _suggested_aircraft_for_device returns aircraft_id."""
        from textwrap import dedent

        from models import GpsTrack  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        garmin_csv = dedent("""\
            #airframe_info,system_id="TESTDEVABC",product=G1000
            units
            Lcl Date,Lcl Time,UTCOfst,Latitude,Longitude,AltMSL,GndSpd,GPSfix
            2024-06-01,10:00:00,+00:00,51.0,4.5,100,0,3D
            2024-06-01,10:15:00,+00:00,51.3,4.5,1000,65,3D
            2024-06-01,10:30:00,+00:00,51.5,4.5,100,0,3D
        """).encode()
        with app.app_context():
            from models import Flight  # pyright: ignore[reportMissingImports]

            gt = GpsTrack(device_id="TESTDEVABC")
            db.session.add(gt)
            db.session.flush()
            fe = Flight(
                aircraft_id=acid,
                date=date(2024, 1, 1),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                gps_track_id=gt.id,
            )
            db.session.add(fe)
            db.session.commit()
        resp = client.post(
            "/flights/parse-gps",
            data={"gps_file": (BytesIO(garmin_csv), "log_240601_100000_EBNM.csv")},
            content_type="multipart/form-data",
        )
        result = resp.get_json()
        assert result["success"] is True
        assert result["suggested_aircraft_id"] == acid

    def test_edit_flight_with_gps_device_id_updates_existing_track(self, app, client):
        """Line 941: updating a flight with gps_device_id sets it on existing GpsTrack."""
        import json

        from models import Flight, GpsTrack  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        with app.app_context():
            gt = GpsTrack(
                source_filename="old.gpx",
                geojson={"type": "FeatureCollection", "features": []},
            )
            db.session.add(gt)
            db.session.flush()
            fe = Flight(
                aircraft_id=acid,
                date=date(2024, 6, 1),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                gps_track_id=gt.id,
            )
            db.session.add(fe)
            db.session.commit()
            fe_id = fe.id
            gt_id = gt.id
        client.post(
            f"/flights/{fe_id}/edit",
            data={
                "date": "2024-06-01",
                "departure_icao": "EBNM",
                "arrival_icao": "EBAW",
                "gps_filename": "old.gpx",
                "gps_device_id": "NEWDEVICE99",
                "gps_geojson": json.dumps(
                    {"type": "FeatureCollection", "features": []}
                ),
                "gps_block_off_utc": "",
                "gps_block_on_utc": "",
                "crew_name_0": "Pilot",
                "pilot_role": "none",
            },
        )
        with app.app_context():
            gt2 = db.session.get(GpsTrack, gt_id)
            assert gt2.device_id == "NEWDEVICE99"


class TestGpsReviewReturnFlow:
    """Cover flights/routes.py lines 1222-1232: gps_review_return hidden fields."""

    def test_redirects_to_review_and_marks_segment_confirmed(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        with client.session_transaction() as sess:
            sess["gps_import"] = {
                "aircraft_id": acid,
                "confirmed_segments": {},
            }
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2026-05-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
                "gps_review_return_aircraft_id": str(acid),
                "gps_review_return_seg_idx": "0",
            },
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        assert "/aircraft/OO-PNH/gps-import/review" in resp.headers["Location"]
        with client.session_transaction() as sess:
            confirmed = sess.get("gps_import", {}).get("confirmed_segments", {})
        assert "0" in confirmed

    def test_redirects_to_review_when_session_aircraft_mismatch(self, app, client):
        """return_ac_id in form but session aircraft_id differs → still redirects."""
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        _login(app, client)
        with client.session_transaction() as sess:
            sess["gps_import"] = {
                "aircraft_id": 99999,  # does not match acid
                "confirmed_segments": {},
            }
        resp = client.post(
            "/flights/new",
            data={
                "aircraft_id": str(acid),
                "date": "2026-05-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
                "gps_review_return_aircraft_id": str(acid),
                "gps_review_return_seg_idx": "0",
            },
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        # Redirect target now uses the registration (AircraftRefConverter)
        # rather than the numeric id.
        assert "/aircraft/OO-PNH/gps-import/review" in resp.headers["Location"]
        with client.session_transaction() as sess:
            confirmed = sess.get("gps_import", {}).get("confirmed_segments", {})
        assert "0" not in confirmed  # session was not updated


# ── Registration lookup endpoint ──────────────────────────────────────────────


class TestRegistrationLookup:
    def test_no_query_returns_null(self, app, client):
        _create_user_and_tenant(app)
        _login(app, client)
        resp = client.get("/flights/registration-lookup")
        assert resp.status_code == 200
        assert resp.get_json()["result"] is None

    def test_unknown_registration_returns_null(self, app, client):
        _create_user_and_tenant(app)
        _login(app, client)
        resp = client.get("/flights/registration-lookup?q=OO-ZZZ")
        assert resp.get_json()["result"] is None

    def test_own_history_returns_type(self, app, client):
        uid, _ = _create_user_and_tenant(app)
        _login(app, client)
        with app.app_context():
            db.session.add(
                Flight(
                    pic_user_id=uid,
                    date=date(2024, 6, 1),
                    other_aircraft_registration="OO-AAA",
                    other_aircraft_type="ROBIN DR-401 155CDI",
                    other_aircraft_type_icao="DR40",
                )
            )
            db.session.commit()
        resp = client.get("/flights/registration-lookup?q=OO-AAA")
        result = resp.get_json()["result"]
        assert result is not None
        assert result["aircraft_type"] == "ROBIN DR-401 155CDI"
        assert result["aircraft_type_icao"] == "DR40"

    def test_normalised_matching(self, app, client):
        uid, _ = _create_user_and_tenant(app)
        _login(app, client)
        with app.app_context():
            db.session.add(
                Flight(
                    pic_user_id=uid,
                    date=date(2024, 6, 1),
                    other_aircraft_registration="OO-AAA",
                    other_aircraft_type="CESSNA C172",
                    other_aircraft_type_icao="C172",
                )
            )
            db.session.commit()
        # lowercase and without dash should still match
        resp = client.get("/flights/registration-lookup?q=ooaaa")
        assert resp.get_json()["result"]["aircraft_type"] == "CESSNA C172"

    def test_tenant_fallback_when_no_own_history(self, app, client):
        from models import Role, TenantUser  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app)
        _login(app, client)
        with app.app_context():
            other = User(
                email="other2@example.com",
                password_hash=_pw_hash.hash("pw"),
                is_active=True,
            )
            db.session.add(other)
            db.session.flush()
            db.session.add(TenantUser(user_id=other.id, tenant_id=tid, role=Role.PILOT))
            db.session.add(
                Flight(
                    pic_user_id=other.id,
                    date=date(2024, 6, 1),
                    other_aircraft_registration="OO-BBB",
                    other_aircraft_type="PIPER PA-28",
                    other_aircraft_type_icao="P28A",
                )
            )
            db.session.commit()
        resp = client.get("/flights/registration-lookup?q=OO-BBB")
        result = resp.get_json()["result"]
        assert result is not None
        assert result["aircraft_type"] == "PIPER PA-28"


# ── Single-flight track image and GIF ─────────────────────────────────────────

_SAMPLE_GEOJSON = {
    "type": "Feature",
    "geometry": {
        "type": "LineString",
        "coordinates": [[4.0 + i * 0.05, 51.0 + i * 0.02] for i in range(40)],
    },
    "properties": {},
}

_SPARSE_GEOJSON = {
    "type": "Feature",
    "geometry": {
        "type": "LineString",
        "coordinates": [[4.0, 51.0], [4.5, 51.3], [5.0, 51.0]],
    },
    "properties": {},
}


def _add_flight_with_track(app, aircraft_id, geojson=None):
    from models import GpsTrack  # pyright: ignore[reportMissingImports]

    with app.app_context():
        track = GpsTrack(
            source_filename="test.gpx",
            geojson=geojson if geojson is not None else _SAMPLE_GEOJSON,
        )
        db.session.add(track)
        db.session.flush()
        fe = Flight(
            aircraft_id=aircraft_id,
            date=date(2024, 6, 1),
            departure_icao="EBBR",
            arrival_icao="EBAW",
            gps_track_id=track.id,
        )
        db.session.add(fe)
        db.session.commit()
        return fe.id, track.id


class TestCoordsFromGeojson:
    """GpsTrack.geojson is a DB-stored JSON field with no enforced schema —
    found by fuzz/fuzz_geojson_coords.py that a malformed coordinate entry
    (wrong shape or non-numeric) raised TypeError/ValueError instead of
    degrading gracefully to "fewer points plotted"."""

    def test_malformed_coordinate_entry_skipped_not_crash(self):
        from utils import _coords_from_geojson  # pyright: ignore[reportMissingImports]

        geojson = {
            "type": "Feature",
            "geometry": {
                "coordinates": [1, [2.0, 3.0], ["a", "b"], [4.0, 5.0, 6.0], [9.9]]
            },
        }
        assert _coords_from_geojson(geojson) == [(2.0, 3.0), (4.0, 5.0)]

    def test_non_finite_coordinate_skipped_not_crash(self):
        """Python's json module accepts the non-standard "Infinity"/"NaN"
        tokens on load — a NaN/inf "coordinate" isn't a valid lon/lat, and
        the downstream Mercator projection (_build_gif_projection) isn't
        finite-safe (int(nan)/int(inf) raise)."""
        from utils import _coords_from_geojson  # pyright: ignore[reportMissingImports]

        geojson = {
            "type": "Feature",
            "geometry": {
                "coordinates": [
                    [1.0, 2.0],
                    [float("inf"), 3.0],
                    [4.0, float("nan")],
                ]
            },
        }
        assert _coords_from_geojson(geojson) == [(1.0, 2.0)]

    def test_non_feature_type_returns_empty(self):
        from utils import _coords_from_geojson  # pyright: ignore[reportMissingImports]

        assert _coords_from_geojson({"type": "bogus"}) == []

    def test_none_returns_empty(self):
        from utils import _coords_from_geojson  # pyright: ignore[reportMissingImports]

        assert _coords_from_geojson(None) == []


class TestGenerateSingleTrackImage:
    def test_returns_png_bytes(self, app):
        from utils import (
            generate_single_track_image,  # pyright: ignore[reportMissingImports]
        )

        with app.app_context():
            result = generate_single_track_image(
                _SAMPLE_GEOJSON, date="2024-06-01", dep="EBBR", arr="EBAW"
            )
        assert result[:4] == b"\x89PNG"

    def test_returns_png_for_sparse_track(self, app):
        from utils import (
            generate_single_track_image,  # pyright: ignore[reportMissingImports]
        )

        with app.app_context():
            result = generate_single_track_image(_SPARSE_GEOJSON)
        assert result[:4] == b"\x89PNG"

    def test_returns_blank_png_for_no_geojson(self, app):
        from utils import (
            generate_single_track_image,  # pyright: ignore[reportMissingImports]
        )

        with app.app_context():
            result = generate_single_track_image(None)
        assert result[:4] == b"\x89PNG"

    def test_returns_blank_png_for_single_point(self, app):
        from utils import (
            generate_single_track_image,  # pyright: ignore[reportMissingImports]
        )

        geojson = {
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": [[4.0, 51.0]]},
            "properties": {},
        }
        with app.app_context():
            result = generate_single_track_image(geojson)
        assert result[:4] == b"\x89PNG"

    def test_plain_bg_when_tiles_unavailable(self, app):
        from unittest.mock import patch

        from utils import (
            generate_single_track_image,  # pyright: ignore[reportMissingImports]
        )

        with patch("utils._make_tile_background", return_value=None), app.app_context():
            result = generate_single_track_image(_SAMPLE_GEOJSON)
        assert result[:4] == b"\x89PNG"

    def test_portrait_orientation(self, app):

        from PIL import Image as _Img  # pyright: ignore[reportMissingImports]
        from utils import (
            generate_single_track_image,  # pyright: ignore[reportMissingImports]
        )

        with app.app_context():
            result = generate_single_track_image(
                _SAMPLE_GEOJSON, canvas_w=480, canvas_h=800
            )
        img = _Img.open(BytesIO(result))
        assert img.size == (480, 800)

    def test_no_label_when_fields_empty(self, app):
        from utils import (
            generate_single_track_image,  # pyright: ignore[reportMissingImports]
        )

        with app.app_context():
            result = generate_single_track_image(_SAMPLE_GEOJSON)
        assert result[:4] == b"\x89PNG"

    def test_returns_blank_png_when_projection_none(self, app):
        from unittest.mock import patch

        from utils import (
            generate_single_track_image,  # pyright: ignore[reportMissingImports]
        )

        with patch("utils._build_gif_projection", return_value=None), app.app_context():
            result = generate_single_track_image(_SAMPLE_GEOJSON)
        assert result[:4] == b"\x89PNG"

    def test_high_res_canvas_bounds_called(self, app):
        from utils import (
            generate_single_track_image,  # pyright: ignore[reportMissingImports]
        )

        with app.app_context():
            result = generate_single_track_image(
                _SAMPLE_GEOJSON, high_res=True, canvas_w=1600, canvas_h=960
            )
        assert result[:4] == b"\x89PNG"

    def test_high_res_fallback_when_canvas_tiles_fail(self, app):
        from unittest.mock import patch

        from utils import (
            generate_single_track_image,  # pyright: ignore[reportMissingImports]
        )

        call_count = [0]

        def _none_tiles(*args: object, **kwargs: object) -> None:
            call_count[0] += 1

        with (
            patch("utils._make_tile_background", side_effect=_none_tiles),
            app.app_context(),
        ):
            result = generate_single_track_image(_SAMPLE_GEOJSON, high_res=True)
        assert result[:4] == b"\x89PNG"
        assert call_count[0] == 2  # canvas-extent call + track-bbox fallback

    def test_font_fallback_on_ioerror(self, app):
        from utils import (
            generate_single_track_image,  # pyright: ignore[reportMissingImports]
        )

        with app.app_context():
            result = generate_single_track_image(
                _SAMPLE_GEOJSON, date="2024-06-01", _font_path="/nonexistent/font.ttf"
            )
        assert result[:4] == b"\x89PNG"


class TestGenerateSingleTrackGif:
    def test_returns_gif_bytes(self, app):
        from utils import (
            generate_single_track_gif,  # pyright: ignore[reportMissingImports]
        )

        with app.app_context():
            result = generate_single_track_gif(
                _SAMPLE_GEOJSON, date="2024-06-01", dep="EBBR", arr="EBAW"
            )
        assert result[:3] == b"GIF"

    def test_sparse_track_falls_back_to_single_frame(self, app):

        from PIL import Image as _Img  # pyright: ignore[reportMissingImports]
        from utils import (
            generate_single_track_gif,  # pyright: ignore[reportMissingImports]
        )

        with app.app_context():
            result = generate_single_track_gif(_SPARSE_GEOJSON)
        assert result[:3] == b"GIF"
        img = _Img.open(BytesIO(result))
        assert not getattr(img, "is_animated", False)

    def test_none_geojson_returns_gif(self, app):
        from utils import (
            generate_single_track_gif,  # pyright: ignore[reportMissingImports]
        )

        with app.app_context():
            result = generate_single_track_gif(None)
        assert result[:3] == b"GIF"

    def test_animated_gif_has_multiple_frames(self, app):

        from PIL import Image as _Img  # pyright: ignore[reportMissingImports]
        from utils import (
            generate_single_track_gif,  # pyright: ignore[reportMissingImports]
        )

        with app.app_context():
            result = generate_single_track_gif(_SAMPLE_GEOJSON)
        img = _Img.open(BytesIO(result))
        assert getattr(img, "n_frames", 1) > 1

    def test_plain_bg_when_tiles_unavailable(self, app):
        from unittest.mock import patch

        from utils import (
            generate_single_track_gif,  # pyright: ignore[reportMissingImports]
        )

        with patch("utils._make_tile_background", return_value=None), app.app_context():
            result = generate_single_track_gif(_SAMPLE_GEOJSON)
        assert result[:3] == b"GIF"

    def test_portrait_canvas(self, app):

        from PIL import Image as _Img  # pyright: ignore[reportMissingImports]
        from utils import (
            generate_single_track_gif,  # pyright: ignore[reportMissingImports]
        )

        with app.app_context():
            result = generate_single_track_gif(
                _SAMPLE_GEOJSON, canvas_w=480, canvas_h=800
            )
        img = _Img.open(BytesIO(result))
        assert img.size == (480, 800)

    def test_font_fallback_on_ioerror(self, app):
        from utils import (
            generate_single_track_gif,  # pyright: ignore[reportMissingImports]
        )

        with app.app_context():
            result = generate_single_track_gif(
                _SAMPLE_GEOJSON, date="2024-06-01", _font_path="/nonexistent/font.ttf"
            )
        assert result[:3] == b"GIF"

    def test_font_loaded_successfully_when_truetype_available(self, app):
        """Both truetype() calls succeed when a real font is available — mocked
        here since the test host may not have the DejaVu font installed."""
        from unittest.mock import patch

        from PIL import ImageFont as _ImageFont  # pyright: ignore[reportMissingImports]
        from utils import (
            generate_single_track_gif,  # pyright: ignore[reportMissingImports]
        )

        with (
            patch("PIL.ImageFont.truetype", return_value=_ImageFont.load_default()),
            app.app_context(),
        ):
            result = generate_single_track_gif(_SAMPLE_GEOJSON, date="2024-06-01")
        assert result[:3] == b"GIF"

    def test_high_res_gif(self, app):
        from utils import (
            generate_single_track_gif,  # pyright: ignore[reportMissingImports]
        )

        with app.app_context():
            result = generate_single_track_gif(
                _SAMPLE_GEOJSON, high_res=True, canvas_w=1600, canvas_h=960
            )
        assert result[:3] == b"GIF"

    def test_high_res_fallback_when_canvas_tiles_fail(self, app):
        from unittest.mock import patch

        from utils import (
            generate_single_track_gif,  # pyright: ignore[reportMissingImports]
        )

        def _none_tiles(*args: object, **kwargs: object) -> None:
            return None

        with (
            patch("utils._make_tile_background", side_effect=_none_tiles),
            app.app_context(),
        ):
            result = generate_single_track_gif(_SAMPLE_GEOJSON, high_res=True)
        assert result[:3] == b"GIF"

    def test_no_frames_returns_blank_gif(self, app):
        from unittest.mock import patch

        from utils import (
            generate_single_track_gif,  # pyright: ignore[reportMissingImports]
        )

        with patch("utils._build_gif_projection", return_value=None), app.app_context():
            result = generate_single_track_gif(_SAMPLE_GEOJSON)
        assert result[:3] == b"GIF"

    def test_chunk_projection_none_is_skipped(self, app):
        from unittest.mock import patch

        from utils import (
            generate_single_track_gif,  # pyright: ignore[reportMissingImports]
        )

        original = __import__("utils")._build_gif_projection
        call_count = [0]

        def _skip_first(*args: object, **kwargs: object) -> object:
            call_count[0] += 1
            if call_count[0] == 1:
                return None  # first chunk projection fails → continue
            return original(*args, **kwargs)

        with (
            patch("utils._build_gif_projection", side_effect=_skip_first),
            app.app_context(),
        ):
            result = generate_single_track_gif(_SAMPLE_GEOJSON)
        assert result[:3] == b"GIF"


class TestFlightTrackImageRoute:
    def test_returns_png_when_track_exists(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _login(app, client)
        ac_id = _add_aircraft(app, tid)
        flight_id, _track_id = _add_flight_with_track(app, ac_id)

        resp = client.get(f"/flights/{flight_id}/track/image.png")
        assert resp.status_code == 200
        assert resp.content_type == "image/png"
        assert resp.data[:4] == b"\x89PNG"

    def test_cache_headers_present(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _login(app, client)
        ac_id = _add_aircraft(app, tid)
        flight_id, _track_id = _add_flight_with_track(app, ac_id)

        resp = client.get(f"/flights/{flight_id}/track/image.png")
        assert resp.status_code == 200
        # Checked on each visit: the track can change under the same URL.
        assert resp.headers.get("Cache-Control") == "private, no-cache"
        etag = resp.headers.get("ETag")
        assert etag is not None
        again = client.get(resp.request.path, headers={"If-None-Match": etag})
        assert again.status_code == 304

    def test_default_variant_is_cached_after_first_render(self, app, client):
        from unittest.mock import patch

        from models import GpsTrack  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app)
        _login(app, client)
        ac_id = _add_aircraft(app, tid)
        flight_id, track_id = _add_flight_with_track(app, ac_id)

        with patch("utils.generate_single_track_image") as mocked:
            mocked.return_value = b"\x89PNGfake"
            resp1 = client.get(f"/flights/{flight_id}/track/image.png")
            resp2 = client.get(f"/flights/{flight_id}/track/image.png")
        assert resp1.status_code == resp2.status_code == 200
        assert resp1.data == resp2.data == b"\x89PNGfake"
        assert mocked.call_count == 1  # second request served from the DB cache

        with app.app_context():
            track = db.session.get(GpsTrack, track_id)
            assert bytes(track.cached_png) == b"\x89PNGfake"

    def test_hires_variant_is_never_cached(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _login(app, client)
        ac_id = _add_aircraft(app, tid)
        flight_id, track_id = _add_flight_with_track(app, ac_id)

        client.get(f"/flights/{flight_id}/track/image.png?quality=hires")
        with app.app_context():
            from models import GpsTrack  # pyright: ignore[reportMissingImports]

            track = db.session.get(GpsTrack, track_id)
            assert track.cached_png is None

    def test_returns_404_when_no_track(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _login(app, client)
        ac_id = _add_aircraft(app, tid)
        with app.app_context():
            fe = Flight(
                aircraft_id=ac_id,
                date=date(2024, 6, 1),
                departure_icao="EBBR",
                arrival_icao="EBAW",
            )
            db.session.add(fe)
            db.session.commit()
            flight_id = fe.id

        resp = client.get(f"/flights/{flight_id}/track/image.png")
        assert resp.status_code == 404

    def test_returns_404_for_unknown_flight(self, app, client):
        _create_user_and_tenant(app)
        _login(app, client)
        resp = client.get("/flights/99999/track/image.png")
        assert resp.status_code == 404

    def test_returns_404_for_other_tenant_flight(self, app, client):
        _, _ = _create_user_and_tenant(app)
        _, tid2 = _create_user_and_tenant(app, email="other@example.com")
        _login(app, client)
        ac_id2 = _add_aircraft(app, tid2, registration="OO-OTH")
        flight_id, _ = _add_flight_with_track(app, ac_id2)

        resp = client.get(f"/flights/{flight_id}/track/image.png")
        assert resp.status_code == 404

    def test_portrait_orientation(self, app, client):

        from PIL import Image as _Img  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app)
        _login(app, client)
        ac_id = _add_aircraft(app, tid)
        flight_id, _ = _add_flight_with_track(app, ac_id)

        resp = client.get(f"/flights/{flight_id}/track/image.png?orientation=portrait")
        assert resp.status_code == 200
        img = _Img.open(BytesIO(resp.data))
        assert img.size == (480, 800)

    def test_requires_login(self, app, client):
        resp = client.get("/flights/1/track/image.png")
        assert resp.status_code in (302, 401)


class TestFlightTrackGifRoute:
    def test_returns_gif_when_track_exists(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _login(app, client)
        ac_id = _add_aircraft(app, tid)
        flight_id, _ = _add_flight_with_track(app, ac_id)

        resp = client.get(f"/flights/{flight_id}/track/animation.gif")
        assert resp.status_code == 200
        assert resp.content_type == "image/gif"
        assert resp.data[:3] == b"GIF"

    def test_cache_headers_present(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _login(app, client)
        ac_id = _add_aircraft(app, tid)
        flight_id, _ = _add_flight_with_track(app, ac_id)

        resp = client.get(f"/flights/{flight_id}/track/animation.gif")
        assert resp.status_code == 200
        # Checked on each visit: the track can change under the same URL.
        assert resp.headers.get("Cache-Control") == "private, no-cache"
        etag = resp.headers.get("ETag")
        assert etag is not None
        again = client.get(resp.request.path, headers={"If-None-Match": etag})
        assert again.status_code == 304

    def test_default_variant_is_cached_after_first_render(self, app, client):
        from unittest.mock import patch

        from models import GpsTrack  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app)
        _login(app, client)
        ac_id = _add_aircraft(app, tid)
        flight_id, track_id = _add_flight_with_track(app, ac_id)

        with patch("utils.generate_single_track_gif") as mocked:
            mocked.return_value = b"GIFfake"
            resp1 = client.get(f"/flights/{flight_id}/track/animation.gif")
            resp2 = client.get(f"/flights/{flight_id}/track/animation.gif")
        assert resp1.status_code == resp2.status_code == 200
        assert resp1.data == resp2.data == b"GIFfake"
        assert mocked.call_count == 1  # second request served from the DB cache

        with app.app_context():
            track = db.session.get(GpsTrack, track_id)
            assert bytes(track.cached_gif) == b"GIFfake"

    def test_hires_variant_is_never_cached(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _login(app, client)
        ac_id = _add_aircraft(app, tid)
        flight_id, track_id = _add_flight_with_track(app, ac_id)

        client.get(f"/flights/{flight_id}/track/animation.gif?quality=hires")
        with app.app_context():
            from models import GpsTrack  # pyright: ignore[reportMissingImports]

            track = db.session.get(GpsTrack, track_id)
            assert track.cached_gif is None

    def test_returns_404_when_no_track(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _login(app, client)
        ac_id = _add_aircraft(app, tid)
        with app.app_context():
            fe = Flight(
                aircraft_id=ac_id,
                date=date(2024, 6, 1),
                departure_icao="EBBR",
                arrival_icao="EBAW",
            )
            db.session.add(fe)
            db.session.commit()
            flight_id = fe.id

        resp = client.get(f"/flights/{flight_id}/track/animation.gif")
        assert resp.status_code == 404

    def test_returns_404_for_unknown_flight(self, app, client):
        _create_user_and_tenant(app)
        _login(app, client)
        resp = client.get("/flights/99999/track/animation.gif")
        assert resp.status_code == 404

    def test_returns_404_for_other_tenant_flight(self, app, client):
        _, _ = _create_user_and_tenant(app)
        _, tid2 = _create_user_and_tenant(app, email="other@example.com")
        _login(app, client)
        ac_id2 = _add_aircraft(app, tid2, registration="OO-OTH")
        flight_id, _ = _add_flight_with_track(app, ac_id2)

        resp = client.get(f"/flights/{flight_id}/track/animation.gif")
        assert resp.status_code == 404

    def test_sparse_track_still_returns_gif(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _login(app, client)
        ac_id = _add_aircraft(app, tid)
        flight_id, _ = _add_flight_with_track(app, ac_id, geojson=_SPARSE_GEOJSON)

        resp = client.get(f"/flights/{flight_id}/track/animation.gif")
        assert resp.status_code == 200
        assert resp.data[:3] == b"GIF"

    def test_portrait_orientation(self, app, client):

        from PIL import Image as _Img  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app)
        _login(app, client)
        ac_id = _add_aircraft(app, tid)
        flight_id, _ = _add_flight_with_track(app, ac_id)

        resp = client.get(
            f"/flights/{flight_id}/track/animation.gif?orientation=portrait"
        )
        assert resp.status_code == 200
        img = _Img.open(BytesIO(resp.data))
        assert img.size == (480, 800)

    def test_requires_login(self, app, client):
        resp = client.get("/flights/1/track/animation.gif")
        assert resp.status_code in (302, 401)


class TestAircraftLogbookViewRemembered:
    """Going from a page of an aircraft's logbook to a flight and back —
    the flight page, the edit form's cancel, saving or deleting — returns to
    that page with its page size, not to the first page."""

    def _setup(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        acid = _add_aircraft(app, tid)
        fid = _add_flight(app, acid)
        _login(app, client)
        return acid, fid

    def test_flight_page_and_edit_form_links(self, app, client):
        acid, fid = self._setup(app, client)
        client.get(f"/aircraft/{acid}/flights?page=2&per_page=50&order=asc")
        want = 'href="/aircraft/OO-PNH/flights?order=asc&amp;page=2&amp;per_page=50"'
        assert want in client.get(f"/aircraft/{acid}/flights/{fid}").data.decode()
        assert client.get(f"/flights/{fid}/edit").data.decode().count(want) == 2

    def test_save_and_delete_return_to_list_view(self, app, client):
        acid, fid = self._setup(app, client)
        client.get(f"/aircraft/{acid}/flights?page=3&per_page=50")
        rv = client.post(
            f"/flights/{fid}/edit",
            data={
                "date": "2024-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "100.0",
                "flight_time_counter_end": "101.5",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
            },
        )
        assert rv.headers["Location"].endswith(
            "/aircraft/OO-PNH/flights?page=3&per_page=50"
        )
        rv = client.post(f"/aircraft/{acid}/flights/{fid}/delete")
        assert rv.headers["Location"].endswith(
            "/aircraft/OO-PNH/flights?page=3&per_page=50"
        )

    def test_defaults_and_other_aircraft_get_the_plain_list(self, app, client):
        acid, fid = self._setup(app, client)
        client.get(f"/aircraft/{acid}/flights?page=2")
        client.get(f"/aircraft/{acid}/flights?page=1&per_page=999")
        page = client.get(f"/aircraft/{acid}/flights/{fid}").data.decode()
        assert 'href="/aircraft/OO-PNH/flights"' in page
        # A view remembered for another aircraft doesn't apply.
        with client.session_transaction() as sess:
            sess["aircraft_flights_view"] = {"aircraft_id": acid + 1, "page": 4}
        page = client.get(f"/aircraft/{acid}/flights/{fid}").data.decode()
        assert 'href="/aircraft/OO-PNH/flights"' in page

    def test_entry_links_keep_the_origin_when_another_list_is_opened(self, app, client):
        acid, fid = self._setup(app, client)
        with app.app_context():
            flight = db.session.get(Flight, fid)
            flight.pic_user_id = User.query.one().id
            db.session.commit()

        cases = (
            (
                f"/aircraft/{acid}/flights?per_page=all&gps=without&order=asc",
                f"/aircraft/OO-PNH/flights/{fid}?logbook=airframe&gps=without&order=asc&per_page=all",
                f"/flights/{fid}/edit?logbook=airframe&gps=without&order=asc&per_page=all",
                f"/aircraft/OO-PNH/flights?flight_row={fid}&gps=without&order=asc&per_page=all",
            ),
            (
                "/pilot/logbook?order=asc&per_page=10",
                f"/pilot/logbook/{fid}/view?logbook=pilot&order=asc&per_page=10",
                f"/flights/{fid}/edit?logbook=pilot&order=asc&per_page=10",
                f"/pilot/logbook?flight_row={fid}&order=asc&per_page=10",
            ),
        )
        for list_url, detail_url, edit_url, return_url in cases:
            page = client.get(list_url).text
            assert detail_url.replace("&", "&amp;") in page
            assert edit_url.replace("&", "&amp;") in page
            assert (
                page.count(f'data-logbook-flight="{fid}"') == 3
            )  # card, condensed, full

            client.get(list_url.split("?")[0])
            assert return_url.replace("&", "&amp;") in client.get(detail_url).text
            assert return_url.replace("&", "&amp;") in client.get(edit_url).text
            response = client.post(
                edit_url,
                data={
                    "date": "2024-06-01",
                    "departure_icao": "EBOS",
                    "arrival_icao": "EBBR",
                    "flight_time_counter_start": "100.0",
                    "flight_time_counter_end": "101.5",
                    "crew_name_0": "Test Pilot",
                    "crew_role_0": "PIC",
                    "pilot_role": "pic",
                },
            )
            assert response.location == return_url
