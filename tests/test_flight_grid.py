"""Entering several flights at once in a spreadsheet-like grid (#885)."""

from datetime import date, time, timedelta
from decimal import Decimal

import pytest
from flights import grid  # pyright: ignore[reportMissingImports]
from logbook_photos.review import Invalid  # pyright: ignore[reportMissingImports]
from models import (  # pyright: ignore[reportMissingImports]
    Aircraft,
    AircraftFuelTank,
    CrewRole,
    Flight,
    Role,
    User,
    db,
)

from tests.test_logbook_photo_updates import _login, _world


def _form(*lines, rows=None):
    data = {"rows": str(rows if rows is not None else len(lines))}
    for i, line in enumerate(lines):
        for name, value in line.items():
            data[f"r{i}_{name}"] = value
    return data


def _line(**values):
    line = {
        "date": "2026-11-13",
        "registration": "OO-LB",
        "pilot": "Me",
        "role": "pic",
        "from": "EBAW",
        "to": "EBNM",
    }
    line.update(values)
    return line


@pytest.fixture
def world(app, client):
    uid, tid, ac = _world(app)
    with app.app_context():
        user = db.session.get(User, uid)
        user.name = "Me"
        db.session.add(
            Flight(
                aircraft_id=ac,
                date=date(2026, 11, 1),
                departure_icao="EBAW",
                arrival_icao="EBAW",
                flight_time_counter_start=Decimal("100.0"),
                flight_time_counter_end=Decimal("101.0"),
                engine_time_counter_start=Decimal("200.0"),
                engine_time_counter_end=Decimal("201.2"),
            )
        )
        db.session.commit()
    _login(client, uid)
    return uid, tid, ac


def _new_flights(app, ac=None):
    with app.app_context():
        query = Flight.query.filter(Flight.date != date(2026, 11, 1))
        if ac is not None:
            query = query.filter_by(aircraft_id=ac)
        return query.order_by(Flight.id).all()


class TestPage:
    def test_opens_on_the_aircraft_with_its_counters(self, app, client, world):
        _uid, _tid, ac = world
        html = client.get(f"/flights/grid?aircraft_id={ac}").get_data(as_text=True)
        assert 'name="r0_registration" value="OO-LB"' in html
        assert 'name="r0_flight_start" value="101.0"' in html
        assert 'name="r0_engine_start" value="201.2"' in html
        assert 'name="r0_pilot" value="Me"' in html
        assert 'name="r0_from"' in html and "data-airport-ac=" in html
        assert "data-grid-cal" in html
        assert 'name="r4_date"' in html and 'name="r5_date"' not in html
        assert 'value="5" data-grid-rows' in html

    def test_a_single_aircraft_is_chosen_without_asking(self, app, client, world):
        html = client.get("/flights/grid").get_data(as_text=True)
        assert 'name="r0_registration" value="OO-LB"' in html

    def test_several_aircraft_and_none_chosen(self, app, client, world):
        _uid, tid, _ac = world
        with app.app_context():
            db.session.add(
                Aircraft(
                    tenant_id=tid, registration="OO-XX", make="Cessna", model="152"
                )
            )
            db.session.commit()
        html = client.get("/flights/grid").get_data(as_text=True)
        assert 'name="r0_registration" value=""' in html
        assert "OOXX" in html  # the aircraft's data for the page's checks

    def test_an_aircraft_without_counters(self, app, client):
        uid, _tid, ac = _world(app)
        _login(client, uid)
        html = client.get(f"/flights/grid?aircraft_id={ac}").get_data(as_text=True)
        assert 'name="r0_flight_start" value=""' in html

    def test_without_pilot_access_is_forbidden(self, app, client):
        uid, _tid, _ac = _world(app, role=Role.VIEWER)
        _login(client, uid)
        assert client.get("/flights/grid").status_code == 403

    def test_linked_from_both_logbooks(self, app, client, world):
        _uid, _tid, ac = world
        aircraft_page = client.get(f"/aircraft/{ac}/flights").get_data(as_text=True)
        assert f"/flights/grid?aircraft_id={ac}" in aircraft_page
        assert "/flights/grid" in client.get("/pilot/logbook").get_data(as_text=True)

    def test_linked_from_the_flight_form_but_not_when_editing(self, app, client, world):
        _uid, _tid, ac = world
        form = client.get(f"/flights/new?aircraft_id={ac}").get_data(as_text=True)
        assert f"/flights/grid?aircraft_id={ac}" in form
        assert 'id="flight-grid-link"' in client.get("/flights/new").get_data(
            as_text=True
        )
        with app.app_context():
            flight_id = Flight.query.filter_by(aircraft_id=ac).first().id
        edit = client.get(f"/flights/{flight_id}/edit").get_data(as_text=True)
        assert 'id="flight-grid-link"' not in edit


class TestSave:
    def test_lines_on_one_aircraft_chain_their_counters(self, app, client, world):
        uid, _tid, ac = world
        response = client.post(
            "/flights/grid",
            data=_form(
                _line(
                    takeoff="10:00",
                    landing="11:12",
                    off="09:50",
                    on="11:20",
                    flight_end="102.2",
                    engine_end="202.7",
                    landings="2",
                    night_landings="1",
                    pax="1",
                    night="0:30",
                ),
                _line(**{"from": "EBNM", "to": "EBAW"}, flight_end="103.0"),
                {"date": "2026-11-13", "registration": "OO-LB"},  # carried only
                rows=6,
            ),
        )
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/aircraft/OO-LB/flights")
        first, second = _new_flights(app, ac)
        assert first.flight_time_counter_start == Decimal("101.0")
        assert first.flight_time == Decimal("1.2")
        assert first.engine_time_counter_start == Decimal("201.2")
        assert first.engine_time == Decimal("1.5")
        assert (first.takeoff_time, first.departure_time) == (time(10), time(9, 50))
        assert (first.landing_count, first.landings_day, first.landings_night) == (
            2,
            1,
            1,
        )
        assert first.night_time == Decimal("0.5")
        assert first.passenger_count == 1
        assert first.pic_user_id == uid and first.function_pic == Decimal("1.5")
        assert first.single_pilot_se == Decimal("1.5")
        assert second.flight_time_counter_start == Decimal("102.2")
        assert second.flight_time == Decimal("0.8")
        # No engine counter on the second line: its start isn't kept.
        assert second.engine_time_counter_start is None
        assert second.departure_icao == "EBNM"

    def test_another_pilots_flight_stays_out_of_my_logbook(self, app, client, world):
        _uid, _tid, ac = world
        client.post(
            "/flights/grid",
            data=_form(_line(pilot="Janssens", role="none", flight_end="101.5")),
        )
        (flight,) = _new_flights(app, ac)
        assert flight.pic_name == "Janssens"
        assert flight.pic_user_id is None and flight.function_pic is None

    def test_dual_puts_me_in_the_second_seat(self, app, client, world):
        uid, _tid, ac = world
        client.post(
            "/flights/grid",
            data=_form(_line(pilot="Instructor", role="dual", off="10:00", on="11:00")),
        )
        (flight,) = _new_flights(app, ac)
        assert flight.second_crew_user_id == uid
        assert flight.second_crew_role == CrewRole.STUDENT
        assert flight.function_dual == Decimal("1.0")
        assert flight.pic_name == "Instructor"

    def test_another_registration_goes_to_my_logbook_only(self, app, client, world):
        uid, _tid, _ac = world
        response = client.post(
            "/flights/grid",
            data=_form(
                _line(registration="oo-lb", flight_end="101.4"),
                _line(registration="F-GABC", off="12:00", on="13:30", to=""),
                _line(registration="F-GXYZ", takeoff="14:00", landing="14:30"),
            ),
        )
        assert response.headers["Location"].endswith("/pilot/logbook")
        own, other, third = _new_flights(app)
        assert own.aircraft_id is not None
        assert (
            other.aircraft_id is None and other.other_aircraft_registration == "F-GABC"
        )
        assert other.engine_time == Decimal("1.5") and other.pic_user_id == uid
        assert other.arrival_icao == "ZZZZ"
        assert third.flight_time == Decimal("0.5")

    def test_other_pilots_on_two_aircraft_go_to_the_fleet_list(
        self, app, client, world
    ):
        _uid, tid, _ac = world
        with app.app_context():
            db.session.add(
                Aircraft(
                    tenant_id=tid, registration="OO-XX", make="Cessna", model="152"
                )
            )
            db.session.commit()
        response = client.post(
            "/flights/grid",
            data=_form(
                _line(role="none", pilot="A", to="EBAW"),
                _line(role="none", pilot="B", registration="OO-XX", to="EBAW"),
            ),
        )
        assert response.headers["Location"].endswith("/flights")

    def test_notes_are_kept(self, app, client, world):
        _uid, _tid, ac = world
        client.post("/flights/grid", data=_form(_line(notes="Touch-and-goes")))
        (flight,) = _new_flights(app, ac)
        assert flight.notes == "Touch-and-goes"

    def test_explicit_times_and_starts_win(self, app, client, world):
        _uid, _tid, ac = world
        client.post(
            "/flights/grid",
            data=_form(
                _line(
                    flight_start="150.0",
                    flight_end="151.0",
                    flight_time="0.9",
                    engine_time="1:06",
                )
            ),
        )
        (flight,) = _new_flights(app, ac)
        assert flight.flight_time_counter_start == Decimal("150.0")
        assert flight.flight_time == Decimal("0.9")
        assert flight.engine_time == Decimal("1.1")

    def test_missing_values_are_saved_anyway(self, app, client, world):
        _uid, _tid, ac = world
        response = client.post("/flights/grid", data=_form(_line(to="", pax="2")))
        assert response.status_code == 302
        (flight,) = _new_flights(app, ac)
        assert flight.arrival_icao == "ZZZZ" and flight.flight_time is None

    def test_an_empty_grid_saves_nothing(self, app, client, world):
        response = client.post(
            "/flights/grid", data=_form({"date": "2026-11-13"}, rows=5)
        )
        assert response.status_code == 400
        assert "the grid is empty" in response.get_data(as_text=True)


class TestFuel:
    @pytest.fixture
    def tanks(self, app, world):
        _uid, _tid, ac = world
        with app.app_context():
            for name in ("Left", "Right"):
                db.session.add(
                    AircraftFuelTank(
                        aircraft_id=ac, name=name, capacity_liters=Decimal("55.0")
                    )
                )
            db.session.commit()
        return ac

    def test_a_fraction_of_the_tanks(self, app, client, tanks):
        client.post("/flights/grid", data=_form(_line(fuel="3/8")))
        (flight,) = _new_flights(app, tanks)
        assert flight.fuel_remaining_qty == Decimal(40)  # 41.25 L -> 40

    def test_litres(self, app, client, tanks):
        client.post("/flights/grid", data=_form(_line(fuel="42,5")))
        (flight,) = _new_flights(app, tanks)
        assert flight.fuel_remaining_qty == Decimal("42.5")

    def test_parse_fuel(self):
        assert grid.parse_fuel("", 100) is None
        assert grid.parse_fuel("1/2", 110) == 55
        for text, capacity in (
            ("9/8", 100),
            ("1/0", 100),
            ("1/2", None),
            ("x", 1),
            ("-3", 1),
        ):
            with pytest.raises(Invalid):
                grid.parse_fuel(text, capacity)


class TestCorrections:
    @pytest.mark.parametrize(
        ("values", "key", "message"),
        [
            ({"takeoff": "25:70"}, "r0_takeoff", "HH:MM"),
            ({"date": ""}, "r0_date", "needs a date"),
            ({"date": "32/13"}, "r0_date", "DD/MM/YYYY"),
            ({"notes": "x" * 1001}, "r0_notes", "too long"),
            ({"registration": ""}, "r0_registration", "Enter the registration"),
            ({"role": "boss"}, "r0_role", "Choose PIC"),
            ({"flight_end": "90.0"}, "r0_flight_end", "Lower than the counter"),
            (
                {"landings": "1", "night_landings": "2"},
                "r0_night_landings",
                "More night",
            ),
            ({"fuel": "3/8"}, "r0_fuel", "no fuel tank"),
            (
                {"registration": "F-GABC", "role": "none"},
                "r0_role",
                "not in the fleet",
            ),
            (
                {"registration": "F-GABC", "engine_end": "5.0"},
                "r0_engine_end",
                "only kept for fleet aircraft",
            ),
            (
                {"registration": "F-GABC", "fuel": "20"},
                "r0_fuel",
                "only kept for fleet aircraft",
            ),
            (
                {"registration": "F-ABCDEFGHIJKLMNOPQ"},
                "r0_registration",
                "too long",
            ),
        ],
    )
    def test_a_wrong_value_saves_nothing(
        self, app, client, world, values, key, message
    ):
        response = client.post(
            "/flights/grid",
            data=_form(_line(to="EBAW"), _line(**values)),
        )
        assert response.status_code == 400
        html = response.get_data(as_text=True)
        assert "nothing was saved" in html and message in html
        assert key.replace("r0_", "r1_") in html
        assert _new_flights(app) == []

    def test_a_future_date(self, app, client, world):
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        response = client.post("/flights/grid", data=_form(_line(date=tomorrow)))
        assert "in the future" in response.get_data(as_text=True)

    def test_the_page_comes_back_as_typed(self, app, client, world):
        response = client.post(
            "/flights/grid",
            data=_form(
                *[_line(pax="1", date="13/11/2026") for _i in range(6)],
                _line(takeoff="x"),
            ),
        )
        html = response.get_data(as_text=True)
        assert 'value="8" data-grid-rows' in html  # the typed lines and one more
        assert 'name="r6_takeoff" value="x"' in html and "is-invalid" in html


class TestHelpers:
    def test_lines_from_bounds_the_count(self):
        assert grid.lines_from({"rows": "x"}) == []
        assert grid.lines_from({"rows": "-3"}) == []
        assert len(grid.lines_from({"rows": "100000"})) == grid.MAX_LINES

    def test_a_line_is_used_by_more_than_carried_values(self):
        assert not grid.used(
            {"date": "2026-01-01", "registration": "OO-LB", "from": "EBAW"}
        )
        assert grid.used({"pax": "1"})

    def test_dates_typed_day_first(self):
        year = date.today().year
        assert grid.parse_date("13/11") == date(year, 11, 13)
        assert grid.parse_date("13.11.25") == date(2025, 11, 13)
        assert grid.parse_date("3-1-2024") == date(2024, 1, 3)
        assert grid.parse_date("2024-01-03") == date(2024, 1, 3)
        assert grid.parse_date(" ") is None
        for text in ("31/02/2024", "yesterday"):
            with pytest.raises(Invalid):
                grid.parse_date(text)

    def test_a_line_before_each_header_group(self):
        assert grid.separators() == {
            "off",
            "flight_start",
            "engine_start",
            "landings",
            "night",
        }

    def test_registration_key(self):
        assert grid.registration_key("oo - lb") == "OOLB"

    def test_clock_hours_past_midnight(self):
        assert grid._clock_hours(time(23, 30), time(0, 30)) == 1.0
        assert grid._clock_hours(None, time(1)) is None
