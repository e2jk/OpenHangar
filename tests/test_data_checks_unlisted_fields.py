"""Data checks for airfields not in the airfield list (#760): a flight's
track compared with the previous flight's of the same aircraft."""

from datetime import date, time
from types import SimpleNamespace

from models import Flight, GpsTrack, db  # pyright: ignore[reportMissingImports]
from services import data_checks as dc  # pyright: ignore[reportMissingImports]

from tests.test_data_checks import EBAW, EDRK, _line, _t
from tests.test_gps_import import (  # pyright: ignore[reportMissingImports]
    _login,
    _make_user_and_aircraft,
)

AIRPORTS = {"EBAW": EBAW, "EDRK": EDRK}
STRIP = (50.80, 5.20)  # a private strip, not in the list
NEAR_STRIP = (50.81, 5.21)  # about 1.3 km from it
ELSEWHERE = (50.50, 4.50)


def _row(fid, dep, arr, start, end, day=18, dep_time=9, track=True):
    return SimpleNamespace(
        id=fid,
        aircraft_id=1,
        date=date(2025, 3, day),
        departure_icao=dep,
        arrival_icao=arr,
        departure_time=time(dep_time, 0) if dep_time is not None else None,
        track_id=fid if track else None,
        first_point=[start[1], start[0]],
        last_point=[end[1], end[0]],
    )


def _check(*rows):
    return [
        (f.flight_id, f.logged, f.gps, f.other_flight_id)
        for f in dc.check_unlisted_fields(list(rows), AIRPORTS)
    ]


def test_same_strip_logged_but_tracks_apart():
    found = _check(
        _row(2, "XSTR", "EBAW", ELSEWHERE, EBAW, dep_time=14),
        _row(1, "EBAW", "XSTR", EBAW, STRIP),
    )
    assert found == [(2, "XSTR", "XSTR", 1)]
    (finding,) = dc.check_unlisted_fields(
        [
            _row(1, "EBAW", "XSTR", EBAW, STRIP),
            _row(2, "XSTR", "EBAW", ELSEWHERE, EBAW, dep_time=14),
        ],
        AIRPORTS,
    )
    assert finding.kind == dc.UNLISTED_FIELD and finding.distance_km > 5


def test_two_codes_for_one_place():
    assert _check(
        _row(1, "EBAW", "XSTR", EBAW, STRIP),
        _row(2, "XSTX", "EBAW", NEAR_STRIP, EBAW, day=19),
    ) == [(2, "XSTX", "XSTR", 1)]


def test_consistent_hand_overs_are_fine():
    assert (
        _check(
            _row(1, "EBAW", "XSTR", EBAW, STRIP),
            _row(2, "XSTR", "EBAW", NEAR_STRIP, EBAW, dep_time=None),
            _row(3, "EBAW", "EDRK", EBAW, EDRK, day=20),  # both listed: not here
            _row(4, "EDRK", "EBAW", ELSEWHERE, EBAW, day=21),
        )
        == []
    )


def test_blank_codes_and_untracked_flights_are_skipped():
    assert (
        _check(
            _row(1, "EBAW", "", EBAW, STRIP),
            _row(2, "XSTR", "EBAW", ELSEWHERE, EBAW, day=19),
            _row(3, "EBAW", "XSTR", EBAW, STRIP, day=20, track=False),
            _row(4, "XSTR", "EBAW", ELSEWHERE, EBAW, day=21),
        )
        == []
    )
    bad = _row(5, "XSTR", "EBAW", ELSEWHERE, EBAW, day=22)
    bad.first_point = None
    assert _check(_row(4, "XSTR", "XSTR", ELSEWHERE, STRIP, day=21), bad) == []


def _tracked(app, ac_id, dep, arr, start, end, day):
    with app.app_context():
        t = GpsTrack(
            geojson=_line(start, end),
            block_off_utc=_t(9, 5, day=day),
            block_on_utc=_t(10, 50, day=day),
        )
        db.session.add(t)
        db.session.flush()
        f = Flight(
            aircraft_id=ac_id,
            date=date(2025, 3, day),
            departure_icao=dep,
            arrival_icao=arr,
            departure_time=time(9, 0),
            arrival_time=time(11, 0),
            gps_track_id=t.id,
        )
        db.session.add(f)
        db.session.commit()
        return f.id


def test_on_the_page_and_dismissable(app, client, monkeypatch):
    from services import data_check_runner  # pyright: ignore[reportMissingImports]

    monkeypatch.setattr(
        data_check_runner,
        "start",
        lambda a, tid, *, force=False: data_check_runner.run(tid, force=force),
    )
    uid, tid, ac_id = _make_user_and_aircraft(app)
    first = _tracked(app, ac_id, "EBAW", "XSTR", EBAW, STRIP, 18)
    second = _tracked(app, ac_id, "XSTR", "EBAW", ELSEWHERE, EBAW, 19)
    _login(client, uid)
    with app.app_context():
        data_check_runner.run(tid, force=True)
    html = client.get("/config/data-checks").get_data(as_text=True)
    assert "Airfield not in the list" in html
    assert "but its track ended" in html
    assert f"flights/{first}" in html or f"flight/{first}" in html
    with app.app_context():
        flight = db.session.get(Flight, second)
        (finding,) = [
            f for f in dc.aircraft_findings(ac_id) if f.kind == dc.UNLISTED_FIELD
        ]
        assert dc.find(flight, finding.key) == finding
        assert dc.find(flight, f"{dc.UNLISTED_FIELD}:OTHER") is None
    resp = client.post(
        f"/config/data-checks/{second}/dismiss", data={"key": finding.key}
    )
    assert resp.status_code == 302
    html = client.get("/config/data-checks").get_data(as_text=True)
    assert "but its track ended" not in html


def test_two_codes_wording(app, client, monkeypatch):
    from services import data_check_runner  # pyright: ignore[reportMissingImports]

    monkeypatch.setattr(
        data_check_runner,
        "start",
        lambda a, tid, *, force=False: data_check_runner.run(tid, force=force),
    )
    uid, tid, ac_id = _make_user_and_aircraft(app)
    _tracked(app, ac_id, "EBAW", "XSTR", EBAW, STRIP, 18)
    _tracked(app, ac_id, "XSTX", "EBAW", NEAR_STRIP, EBAW, 19)
    _login(client, uid)
    with app.app_context():
        data_check_runner.run(tid, force=True)
    html = client.get("/config/data-checks").get_data(as_text=True)
    assert "where this one starts" in html
