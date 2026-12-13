"""Reviewing both logbooks read together (#696): a pilot-logbook row linked
to an airframe row is saved with it as one flight; rows in one book only
are saved on their own."""

import json
from datetime import date, time
from decimal import Decimal

import pytest
from models import (  # pyright: ignore[reportMissingImports]
    Flight,
    LogbookPhotoUpdate,
    User,
    db,
)

from tests.test_logbook_photo_updates import _login, _photo, _world


def _f(value, source="read"):
    return {"value": value, "source": source}


AIRFRAME_ROW = {
    "row": 1,
    "status": "new",
    "flight_id": None,
    "fields": {
        "date": _f("2026-11-13"),
        "pilot": _f("VOGEL"),
        "from": _f("EBNM"),
        "to": _f("EBAW"),
        "takeoff": _f("14:48"),
        "landing": _f("15:30"),
        "pax": _f(1),
        "landings": _f(2),
        "flight_end": _f(1562.4),
        "engine_end": _f(1982.4),
        "flight_start": _f(1561.7, "implied"),
        "engine_start": _f(1981.2, "implied"),
    },
}


def _pilot_row(number, linked=None, status="new", flight_id=None, **extra):
    fields = {
        "date": _f("2026-11-13"),
        "registration": _f("OO-LB"),
        "from": _f("EBNM"),
        "departure": _f("14:36"),
        "to": _f("EBAW"),
        "arrival": _f("15:42"),
        "landings_day": _f(2),
        "landings_night": _f(None),
        "night": _f(None),
        "se": _f("1:06"),
        "pic_time": _f("1:06"),
        "dual": _f(None),
    }
    fields.update(extra)
    return {
        "row": number,
        "status": status,
        "flight_id": flight_id,
        "airframe_row": linked,
        "fields": fields,
    }


def read_both(app, client):
    """An update read from both books: airframe row 1 is pilot row 6;
    pilot row 7 is only in the pilot logbook (another aircraft); pilot
    row 5 completes a recorded flight of the hangar's aircraft."""
    uid, _tid, ac = _world(app)
    _login(client, uid)
    client.post(
        "/logbook-photos/new",
        data={"aircraft_id": ac, "airframe_left": _photo(), "pilot_left": _photo()},
        content_type="multipart/form-data",
    )
    with app.app_context():
        recorded = Flight(
            aircraft_id=ac,
            date=date(2026, 11, 13),
            departure_icao="EBAW",
            arrival_icao="EBNM",
            takeoff_time=time(10, 54),
            landing_time=time(11, 30),
        )
        db.session.add(recorded)
        db.session.flush()
        result = {
            "airframe": [AIRFRAME_ROW],
            "pilot": [
                _pilot_row(
                    5,
                    status="recorded",
                    flight_id=recorded.id,
                    **{
                        "from": _f("EBAW"),
                        "to": _f("EBNM"),
                        "departure": _f("10:42"),
                        "arrival": _f("11:42"),
                        "se": _f("1:00"),
                        "pic_time": _f("1:00"),
                    },
                ),
                _pilot_row(6, linked=1),
                _pilot_row(
                    7,
                    registration=_f("OO-ABC"),
                    **{"from": _f("LFAV"), "to": _f("EBAW")},
                    night=_f("0:48"),
                ),
            ],
            "links": [[1, 6]],
            "errors": {},
        }
        update = LogbookPhotoUpdate.query.one()
        update.reading_status = "done"
        update.reading_result = json.dumps(result)
        db.session.commit()
        return {
            "update": update.id,
            "user": uid,
            "aircraft": ac,
            "recorded": recorded.id,
        }


@pytest.fixture
def both(app, client):
    return read_both(app, client)


FORM = {
    "a1_include": "1",
    "a1_date": "2026-11-13",
    "a1_pilot": "VOGEL",
    "a1_from": "EBNM",
    "a1_to": "EBAW",
    "a1_takeoff": "14:48",
    "a1_landing": "15:30",
    "a1_pax": "1",
    "a1_landings": "2",
    "a1_flight_end": "1562.4",
    "a1_engine_end": "1982.4",
    "p6_departure": "14:36",
    "p6_arrival": "15:42",
    "p6_landings_day": "2",
    "p6_se": "1:06",
    "p6_pic_time": "1:06",
    "p5_departure_add": "1",
    "p5_departure": "10:42",
    "p5_pic_time_add": "1",
    "p5_pic_time": "1:00",
    "p7_include": "1",
    "p7_date": "2026-11-14",
    "p7_registration": "oo-abc",
    "p7_from": "LFAV",
    "p7_departure": "16:18",
    "p7_to": "EBAW",
    "p7_arrival": "17:12",
    "p7_night": "0:48",
    "p7_se": "0:54",
    "p7_pic_time": "0:54",
}


def test_the_review_shows_both_books(client, both):
    html = client.get(f"/logbook-photos/{both['update']}").get_data(as_text=True)
    assert "From your pilot logbook" in html and 'name="p6_departure"' in html
    assert "One flight only in your pilot logbook" in html
    assert "One recorded flight your pilot logbook can complete" in html
    assert 'name="p5_departure_add"' in html


def test_saving_both_books(app, client, both):
    r = client.post(f"/logbook-photos/{both['update']}/save", data=FORM)
    assert r.status_code == 302 and "/flights" in r.headers["Location"]
    with app.app_context():
        one = Flight.query.filter_by(takeoff_time=time(14, 48)).one()
        # One flight: the airframe page's counters and the pilot's times.
        assert float(one.flight_time_counter_start) == 1561.7
        assert (one.departure_time, one.arrival_time) == (time(14, 36), time(15, 42))
        assert float(one.function_pic) == 1.1 and one.pic_user_id == both["user"]
        assert one.pic_name == "VOGEL"
        only_pilot = Flight.query.filter_by(other_aircraft_registration="OO-ABC").one()
        assert only_pilot.aircraft_id is None and only_pilot.pic_user_id == both["user"]
        assert float(only_pilot.night_time) == 0.8
        recorded = db.session.get(Flight, both["recorded"])
        assert recorded.departure_time == time(10, 42)
        assert float(recorded.function_pic) == 1.0
        assert recorded.pic_user_id == both["user"]  # they were on it


def test_photo_review_rounds_half_tenths_up(app, client, both) -> None:
    response = client.post(
        f"/logbook-photos/{both['update']}/save",
        data={**FORM, "p7_night": "1:15", "p7_se": "1:45"},
    )
    assert response.status_code == 302
    with app.app_context():
        flight = Flight.query.filter_by(other_aircraft_registration="OO-ABC").one()
        assert flight.night_time == Decimal("1.3")
        assert flight.single_pilot_se == Decimal("1.8")


def test_a_duration_must_be_hours_and_minutes(app, client, both):
    r = client.post(
        f"/logbook-photos/{both['update']}/save", data={**FORM, "p7_night": "late"}
    )
    assert r.status_code == 400 and "H:MM" in r.get_data(as_text=True)
    with app.app_context():
        assert Flight.query.filter_by(other_aircraft_registration="OO-ABC").count() == 0


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("p7_se", "150:00", "H:MM"),
        ("p7_dual", "-1", "H:MM"),
        ("p7_dual", "Infinity", "H:MM"),
        ("p7_registration", "X" * 20, "too long"),
        ("p7_date", "", "needs a date"),
    ],
)
def test_pilot_values_are_checked(app, client, both, field, value, message):
    r = client.post(
        f"/logbook-photos/{both['update']}/save", data={**FORM, field: value}
    )
    assert r.status_code == 400 and message in r.get_data(as_text=True)


def test_left_out_pilot_rows_and_crew_already_known(app, client, both):
    with app.app_context():
        db.session.get(Flight, both["recorded"]).second_crew_user_id = both["user"]
        db.session.commit()
    form = {k: v for k, v in FORM.items() if not k.startswith("p7_include")}
    client.post(f"/logbook-photos/{both['update']}/save", data=form)
    with app.app_context():
        assert Flight.query.filter_by(other_aircraft_registration="OO-ABC").count() == 0
        assert db.session.get(Flight, both["recorded"]).pic_user_id is None


def test_a_pilot_only_update(app, client):
    uid, _tid, _ac = _world(app)
    _login(client, uid)
    client.post(
        "/logbook-photos/new",
        data={"pilot_left": _photo()},
        content_type="multipart/form-data",
    )
    with app.app_context():
        update = LogbookPhotoUpdate.query.one()
        update.reading_status = "done"
        update.reading_result = json.dumps(
            {
                "pilot": [_pilot_row(1)],
                "links": [],
                "errors": {"airframe": "logbook-not-found"},
            }
        )
        db.session.commit()
        update_id = update.id
    html = client.get(f"/logbook-photos/{update_id}").get_data(as_text=True)
    assert "The aircraft logbook photo could not be read" in html
    r = client.post(
        f"/logbook-photos/{update_id}/save",
        data={"p1_include": "1", "p1_date": "2026-11-13", "p1_se": "1:06"},
    )
    assert r.status_code == 302 and r.headers["Location"].endswith("/pilot/logbook")
    with app.app_context():
        assert Flight.query.one().single_pilot_se == Decimal("1.1")


def test_a_pilot_row_cell_and_an_unknown_book(client, both):
    base = f"/logbook-photos/{both['update']}"
    assert client.get(f"{base}/pilot/rows/6/date.jpg").status_code == 404  # no strip
    assert client.get(f"{base}/other/rows/6/date.jpg").status_code == 404


def test_saved_flights_keep_their_photos(app, client, both):
    client.post(f"/logbook-photos/{both['update']}/save", data=FORM)
    with app.app_context():
        one = Flight.query.filter_by(takeoff_time=time(14, 48)).one()
        only_pilot = Flight.query.filter_by(other_aircraft_registration="OO-ABC").one()
        assert one.logbook_photo_update_id == both["update"]
        assert only_pilot.logbook_photo_update_id == both["update"]
        # A recorded flight that was only completed isn't "from" the photos.
        assert db.session.get(Flight, both["recorded"]).logbook_photo_update_id is None
        ids = one.id, only_pilot.id
    html = client.get(f"/aircraft/{both['aircraft']}/flights/{ids[0]}").get_data(
        as_text=True
    )
    assert "Added from photos of the paper logbook" in html
    assert f"/logbook-photos/{both['update']}" in html
    html = client.get(f"/pilot/logbook/{ids[1]}/view").get_data(as_text=True)
    assert "flight-logbook-photos" in html


def test_another_pilot_sees_where_a_flight_came_from_without_the_link(
    app, client, both
):
    client.post(f"/logbook-photos/{both['update']}/save", data=FORM)
    with app.app_context():
        other = User(email="other@example.com", password_hash="x", is_active=True)
        db.session.add(other)
        db.session.flush()
        flight = Flight.query.filter_by(takeoff_time=time(14, 48)).one()
        flight.logbook_photo_update.created_by_user_id = other.id
        db.session.commit()
        flight_id = flight.id
    html = client.get(f"/aircraft/{both['aircraft']}/flights/{flight_id}").get_data(
        as_text=True
    )
    assert "Added from photos" in html and "See the photos" not in html


def test_the_review_says_where_the_logbooks_stop(app, client, both):
    html = client.get(f"/logbook-photos/{both['update']}").get_data(as_text=True)
    assert "Where your logbooks in OpenHangar stop" in html
    # No airframe flight with counters, no pilot flight yet in this hangar.
    assert "no flight with counters recorded yet" in html
    assert "no flight recorded yet" in html
    with app.app_context():
        db.session.add_all(
            [
                Flight(
                    aircraft_id=both["aircraft"],
                    date=date(2026, 11, 2),
                    departure_icao="EGHF",
                    arrival_icao="EBAW",
                    flight_time_counter_end=1560.2,
                ),
                Flight(
                    date=date(2026, 11, 3),
                    departure_icao="EBAW",
                    arrival_icao="LFAV",
                    other_aircraft_registration="OO-ABC",
                    departure_time=time(10, 0),
                    arrival_time=time(11, 6),
                    pic_user_id=both["user"],
                ),
            ]
        )
        db.session.commit()
    html = client.get(f"/logbook-photos/{both['update']}").get_data(as_text=True)
    assert "2026-11-02 · EGHF → EBAW · counters 1560.2 / —" in html
    assert "2026-11-03 · OO-ABC · EBAW → LFAV · 10:00–11:06" in html


def test_the_upload_form_gives_photo_tips(app, client):
    uid, _tid, _ac = _world(app)
    _login(client, uid)
    html = client.get("/logbook-photos/new").get_data(as_text=True)
    assert "logbook-photo-tips" in html and "hold still" in html
