"""Both logbooks read together: linking and settling shared values, with
the fake model of test_airframe."""

from openhangar_reader import joint, service
from tests.test_airframe import FakeReader


def _row(number, status="new", airframe_row=None, **fields):
    return {
        "row": number,
        "status": status,
        "airframe_row": airframe_row,
        "fields": {k: {"value": v[0], "source": v[1]} for k, v in fields.items()},
    }


def test_airframe_rows_as_aircraft_flights():
    rows = [
        _row(1, date=("2026-11-13", "read"), takeoff=("10:00", "read")),
        _row(2, status="recorded", date=("2026-11-14", "read")),
        _row(3, date=(None, "doubtful")),
    ]
    flights = joint.as_aircraft_flights(rows)
    assert [(f["id"], f["airframe_row"], f["takeoff"]) for f in flights] == [
        ("airframe:1", 1, "10:00")
    ]


def test_linked_rows_settle_their_shared_values():
    reader = FakeReader()
    airframe_cells = {
        (1, "date"): reader.cell("13/11/26"),
        (2, "date"): reader.cell("//", 20),
        (2, "to"): reader.cell("LFAC"),
        (3, "date"): reader.cell("22/11/26"),
    }
    pilot_cells = {
        (5, "date"): reader.cell("13/11/26"),
        (6, "date"): reader.cell("//", 20),
        (6, "to"): reader.cell("LFAV"),
        (7, "date"): reader.cell("x"),
    }
    airframe = [
        _row(1, date=("2026-11-13", "read")),  # another pilot's flight
        _row(2, date=("2026-11-17", "doubtful"), to=("LFAC", "doubtful")),
        _row(3, date=("2026-11-22", "read"), to=("EBAW", "read")),
    ]
    pilot = [
        _row(5, status="recorded", date=("2026-11-13", "read")),
        _row(6, airframe_row=2, date=("2026-11-15", "read"), to=("LFAV", "read")),
        _row(7, airframe_row=3, date=("2026-11-22", "implied"), to=("EBAW", "read")),
        _row(8, date=("2026-11-27", "read")),  # in one book only
    ]
    links = joint.settle(reader, airframe, pilot, airframe_cells, pilot_cells)
    assert links == [(2, 6), (3, 7)]
    # Both date cells ditto marks: the rows above's date.
    assert airframe[1]["fields"]["date"]["value"] == "2026-11-13"
    assert pilot[1]["fields"]["date"]["value"] == "2026-11-13"
    # Different readings: scored on both photos (a tie here: one each).
    assert airframe[1]["fields"]["to"]["value"] == pilot[1]["fields"]["to"]["value"]
    assert pilot[3]["fields"]["date"]["value"] == "2026-11-27"


def test_a_pair_without_readable_dates_follows_the_previous():
    reader = FakeReader()
    airframe = [_row(1, date=("2026-11-13", "implied"))]
    pilot = [_row(1, airframe_row=1, date=("2026-11-14", "implied"))]
    joint.settle(reader, airframe, pilot, {}, {})
    assert airframe[0]["fields"]["date"] == {"value": "2026-11-13", "source": "implied"}


def test_a_pair_missing_a_date_is_left_alone():
    reader = FakeReader()
    airframe = [_row(1, date=(None, "doubtful"))]
    pilot = [_row(1, airframe_row=1, date=("2026-11-14", "read"))]
    assert joint.settle(reader, airframe, pilot, {}, {}) == [(1, 1)]
    assert pilot[0]["fields"]["date"]["value"] == "2026-11-14"


def test_both_books_in_one_request(monkeypatch):
    calls = []

    def book(payload, reader, context):
        calls.append(
            (payload["layout"], [f["id"] for f in context.get("aircraft_flights", [])])
        )
        if payload["layout"] == "airframe-be":
            rows = [_row(1, date=("2026-11-13", "read"))]
        else:
            rows = [_row(1, airframe_row=1, date=("2026-11-13", "read"))]
        return 200, {"rows": rows}, {}

    monkeypatch.setattr(service, "_book", book)
    payload = {
        "books": {
            "airframe": {"layout": "airframe-be"},
            "pilot": {"layout": "pilot-easa"},
        },
        "context": {"pilot": {"aircraft_flights": [{"id": 7}]}},
    }
    status, body = service.read(payload, FakeReader())
    assert status == 200 and body["links"] == [(1, 1)]
    assert calls == [("airframe-be", []), ("pilot-easa", [7, "airframe:1"])]


def test_one_book_only_and_none(monkeypatch):
    monkeypatch.setattr(
        service,
        "_book",
        lambda payload, reader, context: (422, {"error": "logbook-not-found"}, {}),
    )
    status, body = service.read({"books": {"pilot": {"layout": "pilot-easa"}}}, None)
    assert status == 200 and body["pilot"] == {"error": "logbook-not-found"}
    assert service.read({"books": {}}, None) == (422, {"error": "no-book"})


def test_values_as_written():
    assert joint._texts("to", "EBAW") == "EBAW"
    assert joint._texts("date", "2026-11-13") == "13/11/26"


def test_landings_settled_on_both_books():
    reader = FakeReader()
    airframe = [_row(1, date=("2026-11-13", "read"), landings=(2, "read"))]
    pilot = [
        _row(
            1,
            airframe_row=1,
            date=("2026-11-13", "read"),
            landings_day=(1, "doubtful"),
            landings_night=(None, "read"),
        )
    ]
    a_cells = {(1, "landings"): reader.cell("2")}
    p_cells = {(1, "landings_day"): reader.cell("2")}
    joint.settle(reader, airframe, pilot, a_cells, p_cells)
    assert pilot[0]["fields"]["landings_day"]["value"] == 2


def test_values_from_ditto_marks_are_left_alone():
    reader = FakeReader()
    airframe = [_row(1, date=("2026-11-13", "read"), to=("EBAW", "implied"))]
    pilot = [
        _row(1, airframe_row=1, date=("2026-11-13", "read"), to=("EBNM", "implied"))
    ]
    joint.settle(reader, airframe, pilot, {}, {})
    assert pilot[0]["fields"]["to"]["value"] == "EBNM"
