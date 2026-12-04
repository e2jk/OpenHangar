"""Data checks on a pilot's own flights, on their logbook page (#761):
flights they are crew on, the hangar's aircraft or a standalone entry,
with "use the GPS value" and "dismiss"; counter gaps and overlaps stay
with the aircraft's owners."""

from datetime import date, time

import pw_hash as _pw_hash  # pyright: ignore[reportMissingImports]
from models import (  # pyright: ignore[reportMissingImports]
    AppSetting,
    DataCheckDismissal,
    Flight,
    GpsTrack,
    User,
    db,
)
from services import data_checks as dc  # pyright: ignore[reportMissingImports]

from tests.test_data_checks import (  # pyright: ignore[reportMissingImports]
    EBAW,
    EDRK,
    _line,
    _t,
)
from tests.test_gps_import import (  # pyright: ignore[reportMissingImports]
    _login,
    _make_user_and_aircraft,
)


def _flight(app, pic, aircraft_id=None, arr="EDBK", track=True, **kw):
    """A flight logged EBAW → *arr* whose GPS track ends at EDRK."""
    with app.app_context():
        track_id = None
        if track:
            t = GpsTrack(
                geojson=_line(EBAW, EDRK),
                block_off_utc=_t(9, 5),
                block_on_utc=_t(10, 50),
            )
            db.session.add(t)
            db.session.flush()
            track_id = t.id
        f = Flight(
            aircraft_id=aircraft_id,
            pic_user_id=pic,
            date=date(2025, 3, 18),
            departure_icao="EBAW",
            arrival_icao=arr,
            departure_time=time(9, 0),
            arrival_time=time(11, 0),
            gps_track_id=track_id,
            **kw,
        )
        db.session.add(f)
        db.session.commit()
        return f.id


def _other_pilot(app):
    with app.app_context():
        u = User(email="other@example.com", password_hash=_pw_hash.hash("pw"))
        db.session.add(u)
        db.session.commit()
        return u.id


def _findings(app, uid):
    with app.app_context():
        found = dc.pilot_open_findings(uid)
        db.session.commit()
        return found


class TestPilotFindings:
    def test_own_flights_aircraft_and_standalone(self, app):
        uid, _tid, ac_id = _make_user_and_aircraft(app)
        on_aircraft = _flight(app, uid, ac_id)
        standalone = _flight(app, None, second_crew_user_id=uid)
        _flight(app, uid, ac_id, arr="EDRK")  # matches its track
        _flight(app, uid, ac_id, track=False)  # nothing to compare
        _flight(app, _other_pilot(app), ac_id)  # someone else's
        found = _findings(app, uid)
        assert sorted((f.flight_id, f.kind, f.gps) for f in found) == [
            (on_aircraft, dc.ARRIVAL, "EDRK"),
            (standalone, dc.ARRIVAL, "EDRK"),
        ]

    def test_pilot_landings_are_theirs(self, app):
        uid, _tid, ac_id = _make_user_and_aircraft(app)
        fid = _flight(
            app,
            uid,
            ac_id,
            track=False,
            landing_count=1,
            landings_day=2,
            landings_night=0,
        )
        assert [(f.flight_id, f.kind) for f in _findings(app, uid)] == [
            (fid, dc.PILOT_LANDINGS)
        ]

    def test_cached_until_a_flight_changes(self, app, monkeypatch):
        uid, _tid, ac_id = _make_user_and_aircraft(app)
        fid = _flight(app, uid, ac_id)
        assert len(_findings(app, uid)) == 1
        with app.app_context():
            assert db.session.get(AppSetting, f"data_checks:pilot:{uid}") is not None
        checks = []
        real = dc._check_pilot
        monkeypatch.setattr(dc, "_check_pilot", lambda u: checks.append(u) or real(u))
        assert len(_findings(app, uid)) == 1
        assert checks == []
        with app.app_context():
            db.session.get(Flight, fid).arrival_icao = "EDRK"
            db.session.commit()
        assert _findings(app, uid) == []
        assert checks == [uid]

    def test_dismissed_ones_are_left_out(self, app):
        uid, _tid, ac_id = _make_user_and_aircraft(app)
        fid = _flight(app, uid, ac_id)
        (finding,) = _findings(app, uid)
        with app.app_context():
            db.session.add(
                DataCheckDismissal(
                    flight_id=fid, key=finding.key, dismissed_by_user_id=uid
                )
            )
            db.session.commit()
        assert _findings(app, uid) == []


class TestLogbookSection:
    def test_listed_on_the_logbook(self, app, client):
        uid, _tid, ac_id = _make_user_and_aircraft(app)
        fid = _flight(app, uid, ac_id)
        _login(client, uid)
        html = client.get("/pilot/logbook").get_data(as_text=True)
        assert 'id="data-checks"' in html
        assert "Data checks on your flights" in html
        assert f"/pilot/logbook/data-checks/{fid}/fix" in html
        assert f"/pilot/logbook/data-checks/{fid}/dismiss" in html
        assert "EDRK" in html

    def test_no_section_without_findings(self, app, client):
        uid, _tid, ac_id = _make_user_and_aircraft(app)
        _flight(app, uid, ac_id, arr="EDRK")
        _login(client, uid)
        html = client.get("/pilot/logbook").get_data(as_text=True)
        assert 'id="data-checks"' not in html

    def test_use_the_gps_value(self, app, client):
        uid, _tid, ac_id = _make_user_and_aircraft(app)
        fid = _flight(app, uid, ac_id)
        (finding,) = _findings(app, uid)
        _login(client, uid)
        resp = client.post(
            f"/pilot/logbook/data-checks/{fid}/fix", data={"key": finding.key}
        )
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/pilot/logbook#data-checks")
        with app.app_context():
            flight = db.session.get(Flight, fid)
            assert flight.arrival_icao == "EDRK"
            assert "paper logbook says EDBK" in flight.notes
        # Already corrected: nothing left to apply.
        resp = client.post(
            f"/pilot/logbook/data-checks/{fid}/fix",
            data={"key": finding.key},
            follow_redirects=True,
        )
        assert b"This difference no longer applies." in resp.data

    def test_dismiss(self, app, client):
        uid, _tid, ac_id = _make_user_and_aircraft(app)
        fid = _flight(app, uid, ac_id)
        (finding,) = _findings(app, uid)
        _login(client, uid)
        resp = client.post(
            f"/pilot/logbook/data-checks/{fid}/dismiss", data={"key": finding.key}
        )
        assert resp.status_code == 302
        with app.app_context():
            assert DataCheckDismissal.query.filter_by(flight_id=fid).count() == 1
        assert _findings(app, uid) == []
        # A finding no longer there: nothing dismissed, same answer.
        resp = client.post(
            f"/pilot/logbook/data-checks/{fid}/dismiss", data={"key": "arrival:EBKT"}
        )
        assert resp.status_code == 302
        with app.app_context():
            assert DataCheckDismissal.query.filter_by(flight_id=fid).count() == 1

    def test_another_pilots_flight_is_not_found(self, app, client):
        uid, _tid, ac_id = _make_user_and_aircraft(app)
        fid = _flight(app, _other_pilot(app), ac_id)
        _login(client, uid)
        for action in ("fix", "dismiss"):
            resp = client.post(
                f"/pilot/logbook/data-checks/{fid}/{action}",
                data={"key": "arrival:EDRK"},
            )
            assert resp.status_code == 404
        resp = client.post(
            "/pilot/logbook/data-checks/999999/fix", data={"key": "arrival:EDRK"}
        )
        assert resp.status_code == 404

    def test_aircraft_findings_stay_with_the_owners(self, app, client):
        uid, _tid, ac_id = _make_user_and_aircraft(app)
        fid = _flight(app, uid, ac_id)
        _login(client, uid)
        for key in ("flight_counter:12.0", "overlap:09:00–11:00", ""):
            resp = client.post(
                f"/pilot/logbook/data-checks/{fid}/dismiss", data={"key": key}
            )
            assert resp.status_code == 404
