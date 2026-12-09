"""Data checks: logged flights crossed with their GPS tracks.

- services.data_checks.check_flight: airfield (by distance, blank in the
  logbook), date, GPS track outside the logged times;
- per-aircraft cache invalidated by a flight change, dismissals, the stored
  open count behind the navbar bell;
- the Data checks page: list, "use the GPS value" (with a note of what
  the paper logbook says), dismiss, tenant isolation;
- the daily checks refresh the count.
"""

import json
from datetime import UTC, date, datetime, time
from types import SimpleNamespace

import pytest
from flask import Flask
from flask.testing import FlaskClient
from models import (  # pyright: ignore[reportMissingImports]
    AppSetting,
    DataCheckDismissal,
    Flight,
    GpsTrack,
    Role,
    TenantUser,
    db,
)
from services import data_check_runner
from services import data_checks as dc  # pyright: ignore[reportMissingImports]

from tests.test_gps_import import (  # pyright: ignore[reportMissingImports]
    _login,
    _make_user_and_aircraft,
)

EBAW = (51.190667, 4.463153)
EDBK = (52.918888, 12.425278)
EDRK = (50.325558, 7.528611)
_AIRPORTS = {"EBAW": EBAW, "EDBK": EDBK, "EDRK": EDRK}


def _line(*latlons):
    return {
        "type": "Feature",
        "geometry": {
            "type": "LineString",
            "coordinates": [[lon, lat, 100.0] for lat, lon in latlons],
        },
    }


def _t(h, m=0, day=18):
    return datetime(2025, 3, day, h, m, tzinfo=UTC)


def _flight(**kw):
    base = {
        "id": 1,
        "aircraft_id": 1,
        "date": date(2025, 3, 18),
        "departure_icao": "EBAW",
        "arrival_icao": "EDBK",
        "departure_time": time(9, 0),
        "arrival_time": time(11, 0),
        "takeoff_time": None,
        "landing_time": None,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def _track(geojson=None, off=None, on=None):
    return SimpleNamespace(
        geojson=_line(EBAW, EDRK) if geojson is None else geojson,
        block_off_utc=_t(9, 5) if off is None else off,
        block_on_utc=_t(10, 50) if on is None else on,
    )


class TestCheckFlight:
    def test_misread_airfield_found_with_suggestion(self):
        (f,) = dc.check_flight(_flight(), _track(), _AIRPORTS)
        assert (f.kind, f.logged, f.gps, f.suggestion) == (
            "arrival",
            "EDBK",
            "EDRK",
            "EDRK",
        )
        assert f.distance_km > 400
        assert f.key == "arrival:EDRK"
        assert f.flight_date == "2025-03-18"

    def test_agreeing_flight_has_no_findings(self):
        assert dc.check_flight(_flight(arrival_icao="EDRK"), _track(), _AIRPORTS) == []

    def test_blank_or_unknown_logged_airfield(self):
        # Blank in the logbook, an airfield where the GPS landed: suggest it.
        (f,) = dc.check_flight(_flight(arrival_icao="????"), _track(), _AIRPORTS)
        assert (f.logged, f.gps, f.distance_km) == ("", "EDRK", None)
        # Blank, and nothing known where the GPS landed: nothing to say.
        far = _track(geojson=_line(EBAW, (0.0, 0.0)))
        assert dc.check_flight(_flight(arrival_icao=None), far, _AIRPORTS) == []
        # A field not in the list (private strip): nothing to measure against.
        assert dc.check_flight(_flight(arrival_icao="XXXX"), far, _AIRPORTS) == []
        # Landed away from the logged field, no airfield there: no suggestion.
        (f,) = dc.check_flight(_flight(arrival_icao="EDRK"), far, _AIRPORTS)
        assert (f.gps, f.suggestion) == ("", "")

    def test_possible_local_time_requires_matching_endpoint_offsets(self):
        flight = _flight(arrival_icao="EDRK")
        (finding,) = dc.check_flight(flight, _track(off=_t(8), on=_t(10)), _AIRPORTS)
        assert finding.kind == dc.POSSIBLE_LOCAL_TIMES
        assert (finding.logged, finding.gps, finding.suggestion) == (
            "2025-03-18 09:00–11:00",
            "2025-03-18 08:00–10:00",
            "",
        )
        # Reversed GPS timestamps cannot establish a consistent offset.
        reversed_track = _track(off=_t(9, 5), on=_t(9))
        assert dc.check_flight(flight, reversed_track, _AIRPORTS) == []

    def test_possible_local_time_across_midnight_supersedes_date_only_suggestion(self):
        flight = _flight(
            arrival_icao="EDRK", departure_time=time(0, 30), arrival_time=time(1, 30)
        )
        track = _track(off=_t(22, 30, day=17), on=_t(23, 30, day=17))
        (finding,) = dc.check_flight(flight, track, _AIRPORTS)
        assert finding.kind == dc.POSSIBLE_LOCAL_TIMES
        assert finding.gps == "2025-03-17 22:30–23:30"
        assert not finding.suggestion

    def test_date_and_times(self):
        # GPS one day later than logged.
        late = _track(off=_t(9, 5, day=19), on=_t(10, 50, day=19))
        (f,) = dc.check_flight(_flight(arrival_icao="EDRK"), late, _AIRPORTS)
        assert (f.kind, f.logged, f.gps, f.suggestion) == (
            "date",
            "2025-03-18",
            "2025-03-19",
            "2025-03-19",
        )
        # The departure and arrival differ by unequal amounts.
        early = _track(off=_t(8, 0), on=_t(9, 45))
        (f,) = dc.check_flight(_flight(arrival_icao="EDRK"), early, _AIRPORTS)
        assert (f.kind, f.logged, f.gps, f.suggestion) == (
            "outside_times",
            "09:00–11:00",
            "08:00–09:45",
            "",
        )
        # Within the 30 min margin, or past midnight: fine.
        ok = _track(off=_t(8, 40), on=_t(11, 25))
        assert dc.check_flight(_flight(arrival_icao="EDRK"), ok, _AIRPORTS) == []
        night = _flight(
            arrival_icao="EDRK",
            departure_time=None,
            arrival_time=None,
            takeoff_time=time(23, 30),
            landing_time=time(0, 30),
        )
        assert (
            dc.check_flight(night, _track(off=_t(23, 20), on=_t(23, 59)), _AIRPORTS)
            == []
        )
        # No logged times, no track times, no date: those checks are skipped.
        no_times = _flight(arrival_icao="EDRK", departure_time=None)
        assert dc.check_flight(no_times, early, _AIRPORTS) == []
        no_track_times = SimpleNamespace(
            geojson=_line(EBAW, EDRK), block_off_utc=None, block_on_utc=None
        )
        assert (
            dc.check_flight(_flight(arrival_icao="EDRK"), no_track_times, _AIRPORTS)
            == []
        )
        naive = _track(
            off=datetime(2025, 3, 18, 9, 5), on=datetime(2025, 3, 18, 10, 50)
        )
        assert (
            dc.check_flight(_flight(arrival_icao="EDRK", date=None), naive, _AIRPORTS)
            == []
        )

    def test_unusable_geojson_skips_the_airfield_check(self):
        for geojson in (
            "nope",
            {"type": "Feature", "geometry": "nope"},
            {"type": "LineString", "coordinates": []},
            {"type": "LineString", "coordinates": [["a", "b"]]},
        ):
            assert dc.check_flight(_flight(), _track(geojson=geojson), _AIRPORTS) == []
        bare = {
            "type": "LineString",
            "coordinates": [[EBAW[1], EBAW[0]], [EDRK[1], EDRK[0]]],
        }
        assert len(dc.check_flight(_flight(), _track(geojson=bare), _AIRPORTS)) == 1


def _tracked_flight(app, ac_id, arr="EDBK", day=18, **kw):
    with app.app_context():
        track = GpsTrack(
            geojson=_line(EBAW, EDRK),
            block_off_utc=_t(9, 5, day=day),
            block_on_utc=_t(10, 50, day=day),
        )
        db.session.add(track)
        db.session.flush()
        f = Flight(
            aircraft_id=ac_id,
            date=date(2025, 3, day),
            departure_icao="EBAW",
            arrival_icao=arr,
            departure_time=time(9, 0),
            arrival_time=time(11, 0),
            gps_track_id=track.id,
            **kw,
        )
        db.session.add(f)
        db.session.commit()
        return f.id


class TestCacheAndCounts:
    def test_cache_dismissals_and_count(self, app):
        _uid, tid, ac_id = _make_user_and_aircraft(app)
        fid = _tracked_flight(app, ac_id)
        with app.app_context():
            assert dc.open_count(tid) == 0  # never refreshed
            assert dc.open_count(None) == 0
            assert dc.refresh_open_count(tid) == 1
            db.session.commit()
            assert dc.open_count(tid) == 1
            cache = db.session.get(AppSetting, f"data_checks:aircraft:{ac_id}")
            assert '"arrival"' in cache.value

            # Unchanged flights: the cached findings are used.
            cache.value = cache.value.replace("EDRK", "EDRX")
            db.session.commit()
            assert [f.gps for f in dc.aircraft_findings(ac_id)] == ["EDRX"]
            # A change to a tracked flight: checked again.
            db.session.get(Flight, fid).notes = "edited"
            db.session.commit()
            assert [f.gps for f in dc.aircraft_findings(ac_id)] == ["EDRK"]
            # An unreadable cache: checked again too.
            cache.value = "{broken"
            assert [f.gps for f in dc.aircraft_findings(ac_id)] == ["EDRK"]

            # An aircraft without tracked flights has nothing to report.
            from models import Aircraft  # pyright: ignore[reportMissingImports]

            db.session.add(
                Aircraft(tenant_id=tid, registration="OO-NOT", make="X", model="Y")
            )
            db.session.add(DataCheckDismissal(flight_id=fid, key="arrival:EDRK"))
            db.session.commit()
            assert dc.open_findings(tid) == []
            dc.refresh_all_open_counts()
            assert dc.open_count(tid) == 0

            db.session.get(AppSetting, f"data_checks:open:{tid}").value = "x"
            assert dc.open_count(tid) == 0

    def test_find_and_apply_suggestion_notes_the_paper_value(self, app):
        _uid, _tid, ac_id = _make_user_and_aircraft(app)
        fid = _tracked_flight(app, ac_id, notes="Nice day")
        with app.test_request_context():
            f = db.session.get(Flight, fid)
            finding = dc.find(f, "arrival:EDRK")
            assert dc.apply_suggestion(f, finding)
            assert f.arrival_icao == "EDRK"
            assert f.notes == (
                "Nice day\nArrival airfield corrected from the GPS track; "
                "the paper logbook says EDBK."
            )
            assert dc.find(f, "arrival:EDRK") is None  # corrected
            dep = dc.Finding(fid, ac_id, "", "departure", "", "EBAW", "EBAW")
            assert dc.apply_suggestion(f, dep) and f.departure_icao == "EBAW"
            assert f.notes.endswith("the paper logbook says —.")
            day = dc.Finding(
                fid, ac_id, "", "date", "2025-03-18", "2025-03-19", "2025-03-19"
            )
            assert dc.apply_suggestion(f, day) and f.date == date(2025, 3, 19)
            assert not dc.apply_suggestion(
                f, dc.Finding(fid, ac_id, "", "outside_times", "a", "b", "")
            )
            assert not dc.apply_suggestion(
                f, dc.Finding(fid, ac_id, "", "other", "a", "b", "c")
            )
            f.gps_track_id = None
            db.session.flush()
            db.session.expire(f, ["gps_track"])
            assert dc.find(f, "arrival:EDRK") is None


@pytest.fixture(autouse=True)
def _finish_jobs(monkeypatch):
    """Let request tests observe completed background work without a racing thread."""

    def run_now(app, tenant_id, *, force=False):
        with app.app_context():
            return data_check_runner.run(tenant_id, force=force)

    monkeypatch.setattr(data_check_runner, "start", run_now)


class TestRunningStatus:
    def test_the_page_can_ask_whether_the_checks_are_done(
        self, app, client, monkeypatch
    ):
        uid, _tid, _ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        monkeypatch.setattr(data_check_runner, "status", lambda _tid: "running")
        page = client.get("/config/data-checks").text
        assert 'id="data-checks-running"' in page
        assert 'data-status-url="/config/data-checks/status"' in page
        assert "Data checks are done." in page
        response = client.get("/config/data-checks/status")
        assert response.json == {"status": "running"}
        assert "no-store" in response.headers["Cache-Control"]
        monkeypatch.setattr(data_check_runner, "status", lambda _tid: None)
        assert client.get("/config/data-checks/status").json == {"status": "none"}

    def test_without_a_hangar_there_is_nothing_to_ask(self, app, client, monkeypatch):
        from config import routes as config_routes

        uid, _tid, _ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        monkeypatch.setattr(config_routes, "_data_checks_tenant_id", lambda: None)
        assert client.get("/config/data-checks/status").status_code == 404


class TestStartedInAdvance:
    """Opening Configuration starts a check when flights changed since the
    last one, so the Data checks page is usually up to date when opened."""

    def _started(self, monkeypatch):
        started = []
        monkeypatch.setattr(
            data_check_runner, "start", lambda _app, tid, **_k: started.append(tid)
        )
        return started

    def _flight(self, app, ac_id):
        with app.app_context():
            db.session.add(
                Flight(
                    aircraft_id=ac_id,
                    date=date(2025, 3, 18),
                    departure_icao="EBAW",
                    arrival_icao="EBAW",
                )
            )
            db.session.commit()

    def test_a_stale_check_starts_when_configuration_opens(
        self, app, client, monkeypatch
    ):
        uid, tid, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        with app.app_context():
            dc.refresh_open_count(tid)
            db.session.commit()
            assert not dc.needs_refresh(tid)
        started = self._started(monkeypatch)
        client.get("/config/")
        assert started == []  # nothing changed since the last check
        self._flight(app, ac_id)
        with app.app_context():
            assert dc.needs_refresh(tid)
        client.get("/config/")
        assert started == [tid]

    def test_not_while_one_runs_nor_for_a_pilot(self, app, client, monkeypatch):
        uid, _tid, ac_id = _make_user_and_aircraft(app)
        self._flight(app, ac_id)
        _login(client, uid)
        started = self._started(monkeypatch)
        monkeypatch.setattr(data_check_runner, "status", lambda _tid: "running")
        client.get("/config/")
        assert started == []
        monkeypatch.setattr(data_check_runner, "status", lambda _tid: None)
        with app.app_context():
            membership = TenantUser.query.filter_by(user_id=uid).one()
            membership.role = Role.PILOT
            db.session.commit()
        client.get("/config/")
        assert started == []


def _results_page(client, url="/config/data-checks"):
    response = client.get(url)
    if b"Data checks are running." in response.data:
        response = client.get(url)
    return response


class TestDataChecksPage:
    def test_run_returns_before_scanning_and_can_reload(self, app, client, monkeypatch):
        uid, tid, aircraft_id = _make_user_and_aircraft(app)
        _tracked_flight(app, aircraft_id)
        _login(client, uid)
        planned = []
        monkeypatch.setattr(
            data_check_runner,
            "start",
            lambda _app, tenant, *, force=False: not planned.append((tenant, force)),
        )
        assert client.post("/config/data-checks/run").status_code == 302
        assert planned == [(tid, True)]
        with app.app_context():
            assert dc.open_count(tid) == 0
            assert data_check_runner.run(tid, force=True)
        assert b"EDRK" in client.get("/config/data-checks").data

    def test_list_fix_dismiss(self, client, app):
        uid, tid, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        fid = _tracked_flight(app, ac_id)
        other = _tracked_flight(app, ac_id, arr="????", day=19)
        page = _results_page(client).data.decode()
        assert "EDBK" in page and "Use the GPS value" in page
        assert "Changes only the arrival airfield." in page
        assert "Change only the arrival airfield from EDBK to EDRK?" in page
        # The page refreshed the count: bell and warning on the config page.
        config = client.get("/config/").data.decode()
        assert "Data checks to review" in config
        assert "2 data checks to review" in config

        rv = client.post(f"/config/data-checks/{fid}/fix", data={"key": "arrival:EDRK"})
        assert rv.headers["Location"].endswith("/config/data-checks")
        with app.app_context():
            f = db.session.get(Flight, fid)
            assert f.arrival_icao == "EDRK" and "paper logbook says EDBK" in f.notes
            # Only the airfield: the logged times and date are untouched.
            assert (f.date, f.departure_time, f.arrival_time) == (
                date(2025, 3, 18),
                time(9, 0),
                time(11, 0),
            )
            assert f.departure_icao == "EBAW"
        # Again: no longer applies.
        client.post(f"/config/data-checks/{fid}/fix", data={"key": "arrival:EDRK"})
        with client.session_transaction() as sess:
            assert "no longer applies" in str(sess.get("_flashes"))

        client.post(
            f"/config/data-checks/{other}/dismiss", data={"key": "arrival:EDRK"}
        )
        client.post(
            f"/config/data-checks/{other}/dismiss", data={"key": "arrival:EDRK"}
        )
        with app.app_context():
            assert DataCheckDismissal.query.filter_by(flight_id=other).count() == 1
            assert dc.open_count(tid) == 0
        page = _results_page(client).data.decode()
        assert "No differences found" in page
        assert "Data checks to review" not in client.get("/config/").data.decode()

    def test_dismiss_all_preserves_flights_and_other_hangars(self, client, app):
        from models import Aircraft, Tenant  # pyright: ignore[reportMissingImports]

        uid, tid, aircraft_id = _make_user_and_aircraft(app)
        first = _tracked_flight(app, aircraft_id)
        second = _tracked_flight(app, aircraft_id, day=19)
        with app.app_context():
            other_tenant = Tenant(name="Other")
            db.session.add(other_tenant)
            db.session.flush()
            other_tid = other_tenant.id
            other_aircraft = Aircraft(
                tenant_id=other_tid, registration="OO-OTH", make="X", model="Y"
            )
            db.session.add(other_aircraft)
            db.session.commit()
            other_aircraft_id = other_aircraft.id
        _tracked_flight(app, other_aircraft_id)
        _login(client, uid)
        url = "/config/data-checks/dismiss-all"
        assert url in _results_page(client).text
        response = client.post(url, follow_redirects=True)
        assert "2 differences dismissed." in response.text
        assert url not in response.text
        with app.app_context():
            assert dc.open_count(tid) == 0
            assert sum(len(group) for _, group in dc.open_findings(other_tid)) == 1
            dismissals = DataCheckDismissal.query.all()
            assert {row.flight_id for row in dismissals} == {first, second}
            assert {row.dismissed_by_user_id for row in dismissals} == {uid}
            for fid in (first, second):
                flight = db.session.get(Flight, fid)
                assert flight.arrival_icao == "EDBK"
                assert flight.gps_track_id is not None
        response = client.post(url, follow_redirects=True)
        assert "There are no open differences to dismiss." in response.text

    def test_a_landing_before_its_takeoff_is_listed_and_dismissed(self, app, client):
        uid, tid, ac_id = _make_user_and_aircraft(app)
        with app.app_context():
            flight = Flight(
                aircraft_id=ac_id,
                date=date(2023, 7, 25),
                departure_icao="EBAW",
                arrival_icao="EBAW",
                takeoff_time=time(10, 57),
                landing_time=time(10, 47),
            )
            db.session.add(flight)
            db.session.commit()
            fid = flight.id
        _login(client, uid)
        page = _results_page(client, "/config/data-checks?kind=times_order").text
        assert "Landing before takeoff (1)" in page
        assert "The landing is logged before the takeoff" in page
        client.post(
            f"/config/data-checks/{fid}/dismiss?kind=times_order",
            data={"key": "times_order:10:57–10:47:"},
        )
        with app.app_context():
            assert dc.open_count(tid) == 0

    def test_pilot_landings_are_checked_without_a_gps_track(self, app, client):
        uid, tid, ac_id = _make_user_and_aircraft(app)
        with app.app_context():
            flight = Flight(
                aircraft_id=ac_id,
                date=date(2025, 3, 18),
                departure_icao="EBAW",
                arrival_icao="EBAW",
                landing_count=2,
                landings_day=2,
                landings_night=1,
            )
            db.session.add(flight)
            db.session.commit()
            fid = flight.id
        _login(client, uid)
        url = f"/config/data-checks/{fid}/dismiss?kind=pilot_landings"
        page = _results_page(client, "/config/data-checks?kind=pilot_landings").text
        assert "Pilot landings differ from airframe log (1)" in page
        assert "Pilot logbook: 3" in page
        assert "Use the GPS value" not in page

        client.post(url, data={"key": "pilot_landings:2:3"})
        with app.app_context():
            assert dc.open_count(tid) == 0
            flight = db.session.get(Flight, fid)
            flight.landing_count = 1
            db.session.commit()
        assert (
            "Pilot logbook: 3"
            in _results_page(client, "/config/data-checks?kind=pilot_landings").text
        )
        client.post(url, data={"key": "pilot_landings:2:3"})
        with app.app_context():
            assert dc.open_count(tid) == 1

    def test_pilot_landing_checks_handle_missing_and_matching_values(self):
        flight = Flight(
            id=1,
            aircraft_id=1,
            date=date(2025, 3, 18),
            landings_day=2,
            landings_night=1,
        )
        assert dc.check_pilot_landings(flight) is None
        flight.landing_count = 3
        assert dc.check_pilot_landings(flight) is None
        flight.landings_day = flight.landings_night = None
        assert dc.check_pilot_landings(flight) is None
        flight.landings_day = 2
        assert dc.check_pilot_landings(flight) is None
        flight.landings_day = 4
        assert dc.check_pilot_landings(flight).gps == "≥4"

    def test_possible_local_times_is_a_filterable_review_only_finding(
        self, app, client
    ):
        uid, _, ac_id = _make_user_and_aircraft(app)
        flight_id = _tracked_flight(app, ac_id, arr="EDRK")
        with app.app_context():
            flight = db.session.get(Flight, flight_id)
            flight.departure_time = time(10, 5)
            flight.arrival_time = time(11, 50)
            db.session.commit()
        _login(client, uid)
        page = _results_page(
            client, "/config/data-checks?kind=possible_local_times"
        ).text
        assert "Possible local times (1)" in page
        assert "Both logged times are ahead of the GPS times" in page
        assert "Use the GPS value" not in page

    def test_filters_hide_empty_types_and_scope_bulk_dismissal(self, client, app):
        uid, tid, aircraft_id = _make_user_and_aircraft(app)
        arrival = _tracked_flight(app, aircraft_id)
        overlap = _tracked_flight(app, aircraft_id, arr="EDRK")
        _login(client, uid)
        url = "/config/data-checks"
        scoped_url = f"{url}?kind=overlap"
        bulk_url = f"{url}/dismiss-all"

        page = _results_page(client, scoped_url).text
        assert "All (2)" in page and "Arrival airfield (1)" in page
        assert 'aria-current="page">Overlapping flight (1)' in page
        assert 'href="/config/data-checks?kind=departure"' not in page
        assert f'action="{url}/{arrival}/fix' not in page
        assert f'action="{url}/{overlap}/dismiss?kind=overlap"' in page
        assert "Dismiss all in “Overlapping flight”" in page
        assert f'action="{bulk_url}?kind=overlap"' in page

        assert "All (2)" in client.get(f"{url}?kind=invalid").text
        assert client.post(f"{bulk_url}?kind=invalid").status_code == 400
        response = client.post(f"{bulk_url}?kind=overlap", follow_redirects=True)
        assert response.request.path == url
        assert response.request.args["kind"] == "overlap"
        assert "No open issues in the “Overlapping flight” category." in response.text
        assert "Overlapping flight (" not in response.text
        assert "Arrival airfield (1)" in response.text and bulk_url not in response.text
        with app.app_context():
            assert dc.open_count(tid) == 1
            assert DataCheckDismissal.query.one().flight_id == overlap

    def test_individual_actions_preserve_the_selected_type(self, client, app):
        uid, tid, aircraft_id = _make_user_and_aircraft(app)
        arrival = _tracked_flight(app, aircraft_id)
        overlap = _tracked_flight(app, aircraft_id, arr="EDRK")
        _login(client, uid)
        url = "/config/data-checks"

        filtered = _results_page(client, f"{url}?kind=arrival").text
        assert f'action="{url}/{arrival}/fix?kind=arrival"' in filtered
        response = client.post(
            f"{url}/{arrival}/fix?kind=arrival", data={"key": "arrival:EDRK"}
        )
        assert response.location == f"{url}?kind=arrival"
        response = client.post(
            f"{url}/{overlap}/dismiss?kind=overlap", data={"key": "overlap:09:00–11:00"}
        )
        assert response.location == f"{url}?kind=overlap"
        with app.app_context():
            assert db.session.get(Flight, arrival).arrival_icao == "EDRK"
            assert dc.open_count(tid) == 0

    def test_dismiss_all_one_difference(self, client, app):
        uid, _, aircraft_id = _make_user_and_aircraft(app)
        _tracked_flight(app, aircraft_id)
        _login(client, uid)
        _results_page(client)
        response = client.post("/config/data-checks/dismiss-all", follow_redirects=True)
        assert "One difference dismissed." in response.text

    def test_run_checks_tool_rechecks_everything(self, client, app):
        """Data tools' "Run data checks": every aircraft checked anew, the
        cached results ignored, then the Data checks page."""
        from models import User  # pyright: ignore[reportMissingImports]

        uid, tid, ac_id = _make_user_and_aircraft(app)
        with app.app_context():
            db.session.get(User, uid).is_instance_admin = True  # Data tools
            db.session.commit()
        _login(client, uid)
        # Listed on the configuration page, even with nothing to review.
        config = client.get("/config/").data.decode()
        assert "Run data checks" in config and "/config/data-checks/run" in config

        rv = client.post("/config/data-checks/run", follow_redirects=True)
        page = rv.data.decode()
        assert "Data checks started in the background." in page
        assert "No differences found" in page

        _tracked_flight(app, ac_id)
        with app.app_context():
            dc.refresh_open_count(tid)
            db.session.commit()
            cache = db.session.get(AppSetting, f"data_checks:aircraft:{ac_id}")
            # A stale cache the flight's fingerprint doesn't see changing.
            cache.value = cache.value.replace("EDRK", "EDRX")
            db.session.commit()
        page = client.post("/config/data-checks/run", follow_redirects=True)
        page = page.data.decode()
        assert "EDRK" in page and "EDRX" not in page
        with app.app_context():
            assert dc.open_count(tid) == 1

    def test_run_checks_reports_an_existing_scan(
        self, client: FlaskClient, app: Flask, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        uid, tid, _ = _make_user_and_aircraft(app)
        _login(client, uid)

        def already_running(application: Flask, tenant_id: int, *, force: bool) -> bool:
            assert application is app
            assert tenant_id == tid
            assert force
            return False

        monkeypatch.setattr("services.data_check_runner.start", already_running)
        monkeypatch.setattr(
            "services.data_check_runner.status", lambda tenant: "running"
        )
        response = client.post("/config/data-checks/run", follow_redirects=True)
        assert response.status_code == 200
        assert "Data checks are already running." in response.text

    def test_other_tenant_and_no_tenant(self, client, app):
        from models import Aircraft, Tenant  # pyright: ignore[reportMissingImports]

        uid, _tid, _ac_id = _make_user_and_aircraft(app)
        with app.app_context():
            t2 = Tenant(name="Other")
            db.session.add(t2)
            db.session.flush()
            ac2 = Aircraft(tenant_id=t2.id, registration="OO-OTH", make="X", model="Y")
            db.session.add(ac2)
            db.session.commit()
            ac2_id = ac2.id
        fid = _tracked_flight(app, ac2_id)
        _login(client, uid)
        assert (
            client.post(f"/config/data-checks/{fid}/fix", data={"key": "x"}).status_code
            == 404
        )
        assert (
            client.post(
                "/config/data-checks/999999/dismiss", data={"key": "x"}
            ).status_code
            == 404
        )

    def test_instance_admin_without_tenant(self, client, app):
        from models import User  # pyright: ignore[reportMissingImports]

        with app.app_context():
            u = User(
                email="ia@example.com",
                password_hash="x",
                is_active=True,
                is_instance_admin=True,
            )
            db.session.add(u)
            db.session.commit()
            uid = u.id
        _login(client, uid)
        assert "No differences found" in _results_page(client).data.decode()
        rv = client.post("/config/data-checks/run", follow_redirects=True)
        assert "No differences found" in rv.data.decode()
        assert client.post("/config/data-checks/dismiss-all").status_code == 404


class TestDailyRefresh:
    def test_daily_checks_refresh_the_count(self, app, monkeypatch):
        from services import notification_service  # pyright: ignore[reportMissingImports]

        calls = []
        monkeypatch.setattr(
            "services.data_checks.refresh_all_open_counts", lambda: calls.append(1)
        )
        notification_service.run_daily_checks(app)
        assert calls == [1]

    def test_a_failure_does_not_stop_the_other_checks(self, app, monkeypatch):
        from services import notification_service  # pyright: ignore[reportMissingImports]

        def boom():
            raise RuntimeError("x")

        monkeypatch.setattr("services.data_checks.refresh_all_open_counts", boom)
        ran = []
        monkeypatch.setattr(
            notification_service, "_check_maintenance", lambda a: ran.append(1)
        )
        notification_service.run_daily_checks(app)
        assert ran == [1]


class TestPageWording:
    def test_each_kind_says_what_changes(self, client, app):
        uid, _tid, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        with app.app_context():
            track = GpsTrack(
                geojson=_line(EDRK, EBAW),  # departure off as well
                block_off_utc=_t(6, 0, day=19),
                block_on_utc=_t(7, 0, day=19),
            )
            early = GpsTrack(
                geojson=_line(EBAW, EBAW), block_off_utc=_t(6, 0), block_on_utc=_t(7, 0)
            )
            db.session.add_all([track, early])
            db.session.flush()
            for t in (track, early):
                db.session.add(
                    Flight(
                        aircraft_id=ac_id,
                        date=date(2025, 3, 18),
                        departure_icao="EBAW",
                        arrival_icao="EBAW",
                        departure_time=time(9, 0),
                        arrival_time=time(11, 0),
                        gps_track_id=t.id,
                    )
                )
            db.session.commit()
        page = _results_page(client).data.decode()
        assert "Changes only the departure airfield." in page
        assert "Changes only the date." in page
        assert "Change only the date from 2025-03-18 to 2025-03-19?" in page
        assert "Nothing to correct automatically" in page


def _countered(fid, day, dep=None, fc=(None, None), ec=(None, None), *, takeoff=None):
    return SimpleNamespace(
        id=fid,
        aircraft_id=1,
        date=date(2025, 3, day),
        departure_time=dep,
        takeoff_time=takeoff,
        flight_time_counter_start=fc[0],
        flight_time_counter_end=fc[1],
        engine_time_counter_start=ec[0],
        engine_time_counter_end=ec[1],
    )


class TestCounterGaps:
    def test_aircraft_query_preserves_ambiguous_same_day_order(self) -> None:
        flights = [
            _countered(1, 18, ec=(2, 3)),
            _countered(2, 18, ec=(0, 1)),
        ]
        assert dc._aircraft_counter_gaps(1, flights) == dc.check_counters(flights)

    def test_a_start_away_from_the_previous_end(self):
        flights = [
            _countered(3, 20, fc=(101.5, 102.5), ec=(201.0, 202.0)),
            _countered(1, 18, time(9, 0), fc=(100.0, 101.0), ec=(200.0, 201.0)),
            _countered(2, 18, None, fc=(101.04, 101.5), ec=(201.0, 201.0)),
        ]
        assert dc.check_counters(flights) == []  # within 0.05 h, in order
        flights.append(_countered(4, 21, fc=(105.0, 106.0), ec=(202.0, 203.0)))
        (gap,) = dc.check_counters(flights)
        assert (gap.flight_id, gap.kind, gap.logged, gap.gps) == (
            4,
            dc.FLIGHT_COUNTER,
            "105.0",
            "102.5",
        )
        assert gap.key == "flight_counter:102.5" and gap.suggestion == ""

    def test_untimed_entry_bridges_timed_flights_and_the_next_day(self):
        flights = [
            _countered(1, 18, time(8), fc=(1541.8, 1542.1), ec=(1954.8, 1955.3)),
            _countered(2, 18, time(16), fc=(1542.3, 1543.0), ec=(1956.0, 1956.9)),
            _countered(3, 18, fc=(1542.1, 1542.3), ec=(1955.3, 1956.0)),
            _countered(4, 26, time(7), fc=(1543.0, 1545.2), ec=(1956.9, 1959.5)),
        ]
        assert dc.check_counters(flights) == []

    def test_takeoff_time_is_used_when_departure_time_is_missing(self):
        flights = [
            _countered(1, 18, time(16), ec=(11, 12)),
            _countered(2, 18, ec=(10, 11), takeoff=time(8)),
        ]
        assert dc.check_counters(flights) == []

    def test_takeoff_times_cannot_break_a_continuous_import_order(self):
        flights = [
            _countered(1, 18, ec=(10, 11), takeoff=time(16)),
            _countered(2, 18, ec=(11, 12), takeoff=time(8)),
        ]
        assert dc.check_counters(flights) == []

    def test_conflicting_counters_preserve_gaps(self):
        flights = [
            _countered(1, 18, time(16), fc=(11, 12), ec=(20, 21)),
            _countered(2, 18, fc=(10, 11), ec=(21, 22)),
        ]
        assert [(gap.flight_id, gap.kind) for gap in dc.check_counters(flights)] == [
            (2, dc.FLIGHT_COUNTER)
        ]

    def test_a_second_counter_can_order_equal_flight_readings(self):
        flights = [
            _countered(1, 18, time(8), fc=(10, 10), ec=(20, 21)),
            _countered(2, 18, fc=(10, 10), ec=(21, 22)),
            _countered(3, 18, time(16), fc=(10, 10), ec=(22, 23)),
        ]
        assert dc.check_counters(flights) == []

    def test_ambiguous_counter_orders_keep_the_existing_order(self):
        flights = [
            _countered(1, 18, time(8), fc=(1, 2), ec=(10, 20)),
            _countered(2, 18, time(16), fc=(2.02, 3), ec=(20.02, 30)),
            _countered(3, 18, fc=(2, 2.01), ec=(20.01, 20.02)),
            _countered(4, 18, fc=(2.01, 2.02), ec=(20, 20.01)),
        ]
        assert {gap.flight_id for gap in dc.check_counters(flights)} == {3}

    def test_counter_order_cannot_reverse_timed_entries(self):
        flights = [
            _countered(1, 18, time(8), ec=(21, 22)),
            _countered(2, 18, time(16), ec=(20, 21)),
            _countered(3, 18, ec=(22, 23)),
        ]
        assert len(dc.check_counters(flights)) == 2

    def test_a_missing_end_breaks_the_chain(self):
        flights = [
            _countered(1, 18, ec=(200.0, 201.0)),
            _countered(2, 19, ec=(201.0, None)),
            _countered(3, 20, ec=(250.0, 251.0)),
            _countered(4, 21, ec=(None, 252.0)),
            _countered(5, 22, ec=(260.0, 261.0)),
        ]
        (gap,) = dc.check_counters(flights)
        assert (gap.flight_id, gap.kind, gap.gps) == (5, dc.ENGINE_COUNTER, "252.0")

    def test_listed_dismissed_and_refound(self, client, app):
        uid, _tid, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        with app.app_context():
            for day, start, end in ((1, 10.0, 11.0), (2, 12.0, 13.0)):
                db.session.add(
                    Flight(
                        aircraft_id=ac_id,
                        date=date(2025, 3, day),
                        departure_icao="EBAW",
                        arrival_icao="EBAW",
                        engine_time_counter_start=start,
                        engine_time_counter_end=end,
                    )
                )
            db.session.commit()
            later = Flight.query.filter_by(date=date(2025, 3, 2)).one().id
        page = _results_page(client).data.decode()
        assert "Engine counter start" in page
        assert "Previous flight ended at 11.0" in page
        assert "Open the flight to check its counters" in page
        assert "Use the GPS value" not in page
        assert f'id="aircraft-{ac_id}"' in page
        # The aircraft's own page points to it too.
        detail = client.get(f"/aircraft/{ac_id}").data.decode()
        assert "one counter gap between consecutive flights in this log." in detail
        assert f"/config/data-checks#aircraft-{ac_id}" in detail
        # Not for a pilot, who can't open Data checks.
        with app.app_context():
            tu = TenantUser.query.filter_by(user_id=uid).one()
            tu.role = Role.PILOT
            db.session.commit()
        assert 'id="counter-gaps-note"' not in client.get(f"/aircraft/{ac_id}").text
        with app.app_context():
            TenantUser.query.filter_by(user_id=uid).one().role = Role.OWNER
            db.session.commit()
        client.post(
            f"/config/data-checks/{later}/dismiss", data={"key": "engine_counter:11.0"}
        )
        page = _results_page(client).data.decode()
        assert "Engine counter start" not in page
        assert 'id="counter-gaps-note"' not in client.get(f"/aircraft/{ac_id}").text
        with app.app_context():
            assert dc.find(db.session.get(Flight, later), "engine_counter:11.0")
            assert dc.find(db.session.get(Flight, later), "flight_counter:11.0") is None
            assert dc.find(db.session.get(Flight, later), "arrival:EDRK") is None

    def test_aircraft_page_reads_current_cached_gaps(self, app, monkeypatch):
        """The aircraft page takes its counter gaps from the aircraft's
        cached findings while they are current, and finds them from its
        counters otherwise."""
        _uid, _tid, ac_id = _make_user_and_aircraft(app)
        with app.app_context():
            for day, start, end in ((1, 10.0, 11.0), (2, 12.0, 13.0)):
                db.session.add(
                    Flight(
                        aircraft_id=ac_id,
                        date=date(2025, 3, day),
                        departure_icao="EBAW",
                        arrival_icao="EBAW",
                        engine_time_counter_start=start,
                        engine_time_counter_end=end,
                    )
                )
            db.session.commit()
            computed = dc.open_counter_gaps(ac_id)  # no cache yet
            assert [(f.kind, f.gps) for f in computed] == [(dc.ENGINE_COUNTER, "11.0")]
            dc.aircraft_findings(ac_id)
            db.session.commit()

            def counted(_aircraft_id):
                raise AssertionError("counters read again")

            with monkeypatch.context() as patched:
                patched.setattr(dc, "counter_gaps", counted)
                assert dc.open_counter_gaps(ac_id) == computed
            # A changed flight makes the cache stale: counted again.
            Flight.query.filter_by(
                date=date(2025, 3, 2)
            ).one().engine_time_counter_start = 11.0
            db.session.commit()
            assert dc.open_counter_gaps(ac_id) == []


class TestGpsReviewHints:
    """The GPS import review page runs the same checks on a segment about to
    be linked, and applies a correction only when ticked on its card."""

    def _setup(self, client, app, monkeypatch, email):
        import io

        from aircraft import gps_import  # pyright: ignore[reportMissingImports]

        from tests.test_gps_import import _gpx_bytes

        # The test track runs from 51.0,4.0 to 51.3,4.3: name those fields.
        monkeypatch.setattr(
            gps_import,
            "_load_airports",
            lambda: {"EBAW": (51.0, 4.0), "EDRK": (51.3, 4.3), "EDBK": EDBK},
        )
        uid, _tid, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        with app.app_context():
            f = Flight(
                aircraft_id=ac_id,
                date=date(2024, 6, 1),
                departure_icao="EBAW",
                arrival_icao="EDBK",
                departure_time=time(10, 0),
                arrival_time=time(10, 3),
            )
            db.session.add(f)
            db.session.commit()
            fid = f.id
        client.post(
            f"/aircraft/{ac_id}/gps-import",
            data={"gps_files": (io.BytesIO(_gpx_bytes()), "f.gpx")},
            content_type="multipart/form-data",
        )
        page = client.get(f"/aircraft/{ac_id}/gps-import/review").data.decode()
        return ac_id, fid, page

    def test_hint_shown_and_left_as_logged(self, client, app, monkeypatch):
        ac_id, fid, page = self._setup(client, app, monkeypatch, "h1@example.com")
        assert "The logbook and this GPS track differ:" in page
        assert "Logbook: EDBK · GPS: EDRK" in page
        assert 'name="data_check_fix"' in page and 'value="arrival:EDRK"' in page
        client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "none"},
        )
        with app.app_context():
            f = db.session.get(Flight, fid)
            assert f.gps_track_id is not None and f.arrival_icao == "EDBK"

    def test_ticked_correction_is_applied(self, client, app, monkeypatch):
        ac_id, fid, _page = self._setup(client, app, monkeypatch, "h2@example.com")
        client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={
                "seg_idx": "0",
                "pilot_role": "none",
                "data_check_fix": ["arrival:EDRK", "date:2099-01-01"],
            },
        )
        with app.app_context():
            f = db.session.get(Flight, fid)
            assert f.arrival_icao == "EDRK" and "paper logbook says EDBK" in f.notes
            assert f.date == date(2024, 6, 1)  # a key that doesn't apply: ignored

    def test_no_track_to_compare(self, app):
        from aircraft.routes import _data_check_hints  # pyright: ignore[reportMissingImports]

        seg = {"block_off_utc": "2024-06-01T10:00:00+00:00"}
        with app.app_context():
            assert _data_check_hints(_flight(), {**seg, "track_geojson": None}) == []


class TestOverlaps:
    def _f(self, fid, t0, t1, day=18):
        return _flight(
            id=fid, date=date(2025, 3, day), departure_time=t0, arrival_time=t1
        )

    def test_a_landing_logged_before_its_takeoff_is_its_own_finding(self):
        flights = [
            self._f(1, time(10, 57), time(10, 47)),  # typo: 23 h 50 "overnight"
            self._f(2, time(7, 44), time(9, 11), day=19),  # the next morning
            self._f(3, time(23, 30), time(0, 20)),  # a real flight past midnight
            self._f(4, time(0, 10), time(0, 40), day=19),  # overlaps flight 3
            self._f(5, None, time(9, 0)),  # incomplete: not checked
        ]
        overlaps = {f.flight_id: f for f in dc.check_overlaps(flights)}
        # The typo no longer overlaps the next day; a real overnight still does.
        assert sorted(overlaps) == [4]
        assert overlaps[4].other_flight_id == 3
        (wrong,) = dc.check_times_order(flights)
        assert (wrong.flight_id, wrong.kind, wrong.logged) == (
            1,
            dc.TIMES_ORDER,
            "10:57–10:47",
        )
        assert wrong.key == "times_order:10:57–10:47:"

    def test_overlapping_flights_of_one_aircraft(self):
        flights = [
            self._f(1, time(9, 0), time(10, 0)),
            self._f(2, time(10, 0), time(11, 0)),  # follows on: fine
            self._f(3, time(10, 57), time(12, 0)),  # 3 min: logbook rounding
            self._f(4, time(9, 30), time(10, 30)),  # overlaps 1 and 2
            self._f(5, time(9, 30), time(10, 30), day=19),  # another day
            self._f(6, None, None),  # no times: not compared
        ]
        found = {f.flight_id: f for f in dc.check_overlaps(flights)}
        # 4 overlaps 1; 2 then overlaps 4 (each listed once, on the later).
        assert sorted(found) == [2, 4]
        assert (found[4].logged, found[4].gps) == ("09:30–10:30", "09:00–10:00")
        assert found[2].gps == "09:30–10:30" and found[4].kind == dc.OVERLAP
        assert found[4].suggestion == ""
        assert found[4].other_flight_id == 1
        assert found[2].other_flight_id == 4

    def test_listed_on_the_page_and_dismissed(self, client, app):
        uid, _tid, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        with app.app_context():
            for t0, t1 in ((time(9, 0), time(10, 0)), (time(9, 30), time(10, 30))):
                db.session.add(
                    Flight(
                        aircraft_id=ac_id,
                        date=date(2025, 3, 3),
                        departure_icao="EBAW",
                        arrival_icao="EBAW",
                        departure_time=t0,
                        arrival_time=t1,
                    )
                )
            db.session.commit()
            earlier = Flight.query.filter_by(departure_time=time(9, 0)).one().id
            later = Flight.query.filter_by(departure_time=time(9, 30)).one().id

            # Simulate findings cached before the second flight ID was stored.
            dc.aircraft_findings(ac_id)
            db.session.flush()
            cache = db.session.get(AppSetting, f"data_checks:aircraft:{ac_id}")
            old_value = json.loads(cache.value)
            old_value["fingerprint"] = "3|" + old_value["fingerprint"].split("|", 1)[1]
            for finding in old_value["findings"]:
                del finding["other_flight_id"]
            cache.value = json.dumps(old_value)
            db.session.commit()
        page = _results_page(client).data.decode()
        assert "Overlapping flight" in page
        assert "Another flight of this aircraft is logged 09:00–10:00 that day" in page
        other_url = f"/aircraft/OO-GPS/flights/{earlier}"
        assert f'href="/aircraft/OO-GPS/flights/{later}"' in page
        # Each finding links to its flight among the others in the logbook.
        logbook_url = f"/aircraft/OO-GPS/flights?flight_row={later}"
        assert f'href="{logbook_url}"' in page
        logbook = client.get(logbook_url).get_data(as_text=True)
        assert "oh-logbook-focus" in logbook
        assert f'Open <a href="{other_url}">the other flight</a> to compare' in page
        assert client.get(other_url).status_code == 200

        client.get("/set-language/fr")
        french_page = _results_page(client).text
        assert f'Ouvrez <a href="{other_url}">l’autre vol</a>' in french_page
        client.get("/set-language/en")
        client.post(
            f"/config/data-checks/{later}/dismiss", data={"key": "overlap:09:00–10:00"}
        )
        assert "Overlapping flight<" not in _results_page(client).data.decode()
        with app.app_context():
            assert dc.find(db.session.get(Flight, later), "overlap:09:00–10:00")
