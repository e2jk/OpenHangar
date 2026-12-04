"""One way to import a reviewed GPS segment, for the aircraft's import and
the pilot's own (services.gps_confirm, #644): where the two used to differ,
one rule."""

from datetime import date, time

import pw_hash as _pw_hash  # pyright: ignore[reportMissingImports]
from models import (  # pyright: ignore[reportMissingImports]
    Aircraft,
    Flight,
    GpsTrack,
    User,
    db,
)
from services import gps_confirm  # pyright: ignore[reportMissingImports]

from tests.test_gps_import import (  # pyright: ignore[reportMissingImports]
    _login,
    _make_user_and_aircraft,
)


def _seg(**kw):
    seg = {
        "block_off_utc": "2024-06-01T10:00:00+00:00",
        "block_on_utc": "2024-06-01T11:00:00+00:00",
        "flight_time_raw_h": 1.0,
        "flight_time_rounded_h": 1.0,
        "departure_icao": "EBNM",
        "arrival_icao": "EBAW",
        "is_ground_only": False,
        "landing_count": 1,
        "track_geojson": None,
        "matched_flight_id": None,
        "matched_flight_str": None,
    }
    seg.update(kw)
    return seg


def _files(device_id=None):
    meta = {"original_filename": "f.gpx", "format": "gpx", "tmp_path": "/tmp/x"}
    if device_id:
        meta["device_id"] = device_id
    return [meta]


def _set_review(client, uid, ac_id, seg, files=None):
    with client.session_transaction() as sess:
        sess["gps_import"] = {
            "user_id": uid,
            "aircraft_id": ac_id,
            "files": files or _files(),
            "skipped_empty": 0,
            "segments": [seg],
            "other_aircraft": False,
            "other_ac_make_model": "",
            "other_ac_reg": "",
        }


def _flight(app, ac_id, **kw):
    with app.app_context():
        fields = {
            "date": date(2024, 6, 1),
            "departure_icao": "EBNM",
            "arrival_icao": "EBAW",
            "departure_time": time(10, 0),
            "arrival_time": time(11, 0),
        }
        f = Flight(aircraft_id=ac_id, **{**fields, **kw})
        db.session.add(f)
        db.session.commit()
        return f.id


def _confirm(client, ac_id, **data):
    return client.post(
        f"/aircraft/{ac_id}/gps-import/confirm-one",
        data={"seg_idx": "0", "pilot_role": "pic", **data},
    )


def test_remarks_never_replace_a_flights_notes(app, client):
    uid, _tid, ac_id = _make_user_and_aircraft(app)
    fid = _flight(app, ac_id, notes="From the paper logbook")
    _login(client, uid)
    _set_review(client, uid, ac_id, _seg(matched_flight_id=fid))
    _confirm(client, ac_id, remarks="Typed on the review")
    with app.app_context():
        flight = db.session.get(Flight, fid)
        assert flight.notes == "From the paper logbook"
        assert flight.engine_time is not None  # the time it lacked, from GPS
        assert flight.gps_track_id is not None


def test_a_new_flights_track_keeps_the_device(app, client):
    uid, _tid, ac_id = _make_user_and_aircraft(app)
    _login(client, uid)
    _set_review(client, uid, ac_id, _seg(), files=_files(device_id="GARMIN-1"))
    _confirm(client, ac_id)
    with app.app_context():
        flight = Flight.query.filter_by(aircraft_id=ac_id).one()
        assert db.session.get(GpsTrack, flight.gps_track_id).device_id == "GARMIN-1"


def test_only_an_offered_flight_can_be_picked(app, client):
    uid, _tid, ac_id = _make_user_and_aircraft(app)
    offered = _flight(app, ac_id)
    not_offered = _flight(app, ac_id, departure_time=time(14, 0))
    _login(client, uid)
    seg = _seg(
        matched_flight_id=offered,
        matched_ambiguous=True,
        matched_candidates=[{"id": offered, "str": "offered"}],
    )
    _set_review(client, uid, ac_id, seg)
    _confirm(client, ac_id, matched_flight_id=str(not_offered))
    with app.app_context():
        assert db.session.get(Flight, not_offered).gps_track_id is None
        assert db.session.get(Flight, offered).gps_track_id is None
        assert Flight.query.filter_by(aircraft_id=ac_id).count() == 3


def test_the_picked_flight_gets_the_track(app, client):
    uid, _tid, ac_id = _make_user_and_aircraft(app)
    first = _flight(app, ac_id)
    second = _flight(app, ac_id, departure_time=time(14, 0))
    _login(client, uid)
    seg = _seg(
        matched_flight_id=first,
        matched_ambiguous=True,
        matched_candidates=[{"id": first, "str": "a"}, {"id": second, "str": "b"}],
    )
    _set_review(client, uid, ac_id, seg)
    _confirm(client, ac_id, matched_flight_id=str(second))
    with app.app_context():
        assert db.session.get(Flight, second).gps_track_id is not None
        assert db.session.get(Flight, first).gps_track_id is None


def _other_user(app, email):
    with app.app_context():
        u = User(email=email, password_hash=_pw_hash.hash("pw"))
        db.session.add(u)
        db.session.commit()
        return u.id


def test_a_full_flight_still_gets_its_missing_times(app):
    uid, _tid, ac_id = _make_user_and_aircraft(app)
    pic = _other_user(app, "pic@example.com")
    fid = _flight(app, ac_id, pic_user_id=pic)
    with app.test_request_context():
        entry, linked = gps_confirm.import_segment(
            _seg(matched_flight_id=fid),
            _files(),
            uid=uid,
            pilot_role="pic",
            dep_icao="EBNM",
            arr_icao="EBAW",
            aircraft=None,
        )
        db.session.commit()
        assert linked and entry.id == fid
        assert entry.pic_user_id == pic  # the logbook names the crew
        assert entry.engine_time is not None  # the block time it lacked


def test_a_taxi_part_fills_no_times(app):
    uid, _tid, ac_id = _make_user_and_aircraft(app)
    fid = _flight(app, ac_id)
    with app.test_request_context():
        ac = db.session.get(Aircraft, ac_id)
        entry, linked = gps_confirm.import_segment(
            _seg(matched_flight_id=fid, matched_ground_role="taxi"),
            _files(),
            uid=uid,
            pilot_role="none",
            dep_icao="EBNM",
            arr_icao="EBNM",
            aircraft=ac,
        )
        assert linked and entry.engine_time is None and entry.flight_time is None


def test_a_match_on_another_aircraft_is_not_linked(app):
    uid, tid, ac_id = _make_user_and_aircraft(app)
    with app.app_context():
        other = Aircraft(tenant_id=tid, registration="OO-OTH", make="P", model="28")
        db.session.add(other)
        db.session.commit()
        other_id = other.id
    fid = _flight(app, other_id)
    with app.test_request_context():
        ac = db.session.get(Aircraft, ac_id)
        entry, linked = gps_confirm.import_segment(
            _seg(matched_flight_id=fid),
            _files(),
            uid=uid,
            pilot_role="none",
            dep_icao="EBNM",
            arr_icao="EBAW",
            aircraft=ac,
        )
        assert not linked and entry.aircraft_id == ac_id and entry.id != fid


def test_logbook_import_of_a_deleted_match_uses_the_chosen_aircraft(app):
    from pilots.routes import _pilot_confirm_segment  # pyright: ignore

    uid, _tid, ac_id = _make_user_and_aircraft(app)
    state = {"segments": [_seg(matched_flight_id=999999)], "files": _files()}
    form = {"resolution": "managed_aircraft", "aircraft_id": str(ac_id)}
    with app.test_request_context():
        entry, matched = _pilot_confirm_segment(state, 0, form, uid, "pic")
        assert matched is None
        assert entry.aircraft_id == ac_id and entry.pic_user_id == uid


def test_logbook_import_without_a_chosen_aircraft_goes_to_another_aircraft(app):
    from pilots.routes import _pilot_confirm_segment  # pyright: ignore

    uid, _tid, _ac_id = _make_user_and_aircraft(app)
    state = {"segments": [_seg()], "files": _files()}
    form = {"resolution": "managed_aircraft", "aircraft_id": ""}
    with app.test_request_context():
        entry, matched = _pilot_confirm_segment(state, 0, form, uid, "pic")
        assert matched is None
        assert entry.aircraft_id is None and entry.pic_user_id == uid
