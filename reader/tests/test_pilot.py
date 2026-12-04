"""Reading a pilot-logbook page: the cross-checks, with the fake model of
test_airframe (real pages are tested privately: personal logbooks)."""

import numpy as np
from openhangar_reader import pilot
from openhangar_reader.pilot import read_pilot
from tests.test_airframe import FakeReader

FIELDS = (
    "date",
    "type",
    "registration",
    "pic",
    "from",
    "departure",
    "to",
    "arrival",
    "night",
    "ifr",
    "landings_day",
    "landings_night",
    "se",
    "me",
    "multi",
    "total",
    "capacity",
    "pic_time",
    "copilot",
    "dual",
    "instructor",
)


def _page(reader, rows, total=4):
    cells = {}
    for r in range(1, total + 1):
        values = rows[r - 1] if r <= len(rows) else {}
        for f in FIELDS:
            if f in values:
                cells[(r, f)] = reader.cell(values[f], 20 if values[f] == "//" else 100)
            else:
                cells[(r, f)] = np.full((30, 100), 255, np.uint8)
    return cells


CTX = {
    "today": "2026-11-30",
    "recent": [
        {
            "id": 1,
            "date": "2026-11-02",
            "from": "EGMC",
            "to": "EGHF",
            "departure": "09:54",
            "arrival": "11:12",
            "total": "1:18",
        },
        {
            "id": 2,
            "date": "2026-11-05",
            "from": "EBAW",
            "to": "EBAW",
            "departure": None,
            "total": "0:42",
        },
    ],
    "airfields": {"EBAW": 5, "EGHF": 2, "EGMC": 1, "EBNM": 2},
    "registrations": ["OO-QXA"],
    "types": ["DR401"],
    "pic_names": [],
    "airfield_codes": ["EBAW", "EGHF", "EGMC", "EBNM", "LFAV"],
    "aircraft_flights": [
        {
            "id": 50,
            "date": "2026-11-27",
            "from": "EBNM",
            "to": "EBAW",
            "takeoff": "14:36",
            "landing": "15:24",
        },
        {
            "id": 51,
            "date": "2026-11-13",
            "from": "EBNM",
            "to": "EBAW",
            "takeoff": "14:48",
            "landing": "15:30",
        },
    ],
}

ROW_RECORDED = {
    "date": "02/11/26",
    "type": "DR401",
    "registration": "00-QXA",
    "pic": "SELF",
    "from": "EGMC",
    "departure": "0954",
    "to": "EGHF",
    "arrival": "1112",
    "landings_day": "1",
    "se": "1:18",
    "total": "1:18",
    "pic_time": "1:18",
}


def _values(row):
    return {k: v["value"] for k, v in row["fields"].items()}


def test_recorded_rows_new_rows_and_the_aircrafts_flights():
    reader = FakeReader()
    page = [
        ROW_RECORDED,
        # No times written: matched by airfields and total.
        {
            "date": "//",
            "type": "//",
            "registration": "//",
            "pic": "//",
            "from": "EBAW",
            "to": "EBAW",
            "landings_day": "0",
            "se": "0:42",
            "total": "0:42",
        },
        # The aircraft's flight from its airframe logbook (13/11, not the
        # later 27/11 one that fits too): its date.
        {
            "date": "30/11/26",
            "type": "//",
            "registration": "//",
            "pic": "//",
            "from": "EBNM",
            "departure": "1436",
            "to": "EBAW",
            "arrival": "1542",
            "night": "0:48",
            "landings_day": "2",
            "se": "1:06",
            "total": "1:06",
            "pic_time": "1:06",
        },
        # New: a first visit to LFAV, read with a misreading of the total.
        {
            "date": "22/11/26",
            "type": "//",
            "registration": "//",
            "pic": "//",
            "from": "EBAW",
            "departure": "1448",
            "to": "LFAV",
            "arrival": "1554",
            "landings_day": "1",
            "landings_night": "//",  # a stray mark: little ink
            "se": "1:06",
            "total": "1:66",
            "pic_time": "1:06",
        },
    ]
    rows = read_pilot(reader, _page(reader, page), 4, CTX)
    assert [(r["status"], r["flight_id"]) for r in rows] == [
        ("recorded", 1),
        ("recorded", 2),
        ("recorded", 51),
        ("new", None),
    ]
    first = _values(rows[0])
    assert first["registration"] == "OO-QXA"  # 0 read for O
    assert (first["departure"], first["arrival"], first["total"]) == (
        "09:54",
        "11:12",
        "1:18",
    )
    assert _values(rows[1])["date"] == "2026-11-05"
    assert _values(rows[1])["total"] == "0:42"
    third = rows[2]["fields"]
    assert third["date"]["value"] == "2026-11-13"
    assert third["type"] == {"value": "DR401", "source": "implied"}
    assert third["night"]["value"] == "0:48"
    fourth = rows[3]["fields"]
    assert fourth["to"] == {"value": "LFAV", "source": "doubtful"}
    assert fourth["total"]["value"] == "1:06"  # the SE and PIC columns agree
    assert fourth["date"]["value"] == "2026-11-22"
    # Both landing columns seem written: the unclear one is left out.
    assert fourth["landings_day"]["value"] == 1
    assert fourth["landings_night"] == {"value": None, "source": "doubtful"}


def test_without_any_history():
    reader = FakeReader()
    page = [
        {
            "date": "13/11/26",
            "type": "C152",
            "registration": "OO-ABC",
            "pic": "SMITH",
            "from": "EBAW",
            "departure": "1000",
            "to": "EBNM",
            "arrival": "1100",
            "total": "1:00",
        }
    ]
    rows = read_pilot(reader, _page(reader, page, 1), 1, {"today": "2026-11-30"})
    fields = rows[0]["fields"]
    assert fields["date"]["value"] == "2026-11-13"
    assert fields["registration"] == {"value": "OO-ABC", "source": "doubtful"}
    assert fields["from"] == {"value": "EBAW", "source": "doubtful"}


def test_unreadable_times():
    reader = FakeReader()
    page = [
        {
            "date": "13/11/26",
            "from": "EBAW",
            "departure": "??",
            "to": "EBNM",
            "arrival": "1100",
            "total": "x",
        }
    ]
    rows = read_pilot(reader, _page(reader, page, 1), 1, CTX)
    fields = rows[0]["fields"]
    assert fields["departure"] == {"value": None, "source": "doubtful"}


def test_total_from_the_times_when_its_cell_is_unreadable():
    reader = FakeReader()
    page = [
        {
            "date": "13/11/26",
            "from": "EBAW",
            "departure": "1000",
            "to": "EBNM",
            "arrival": "1130",
            "total": "?",
        }
    ]
    fields = read_pilot(reader, _page(reader, page, 1), 1, CTX)[0]["fields"]
    assert fields["total"]["value"] == "1:30"


def test_an_unreadable_time_category():
    reader = FakeReader()
    page = [
        {
            "date": "13/11/26",
            "from": "EBAW",
            "to": "EBNM",
            "departure": "1000",
            "arrival": "1100",
            "total": "1:00",
            "night": "xxxxxxxxxxxx",
        }
    ]
    fields = read_pilot(reader, _page(reader, page, 1), 1, CTX)[0]["fields"]
    assert fields["night"] == {"value": None, "source": "doubtful"}


def test_an_empty_page():
    reader = FakeReader()
    assert read_pilot(reader, _page(reader, [], 2), 2, CTX) == []


def test_helpers():
    assert pilot._clock_values("830") == pilot._clock_values("0830")
    assert 8 * 60 + 30 in pilot._clock_values("08300")
    assert pilot._minutes(None) is None and pilot._minutes("ab:cd") is None
    assert pilot._canon("DD-QXA") == pilot._canon("OO-QXA")
    # Nothing to choose from and no previous value.
    reader = FakeReader()
    assert pilot._choice(reader, reader.cell("x"), "X", [], 1, None) == (
        None,
        "doubtful",
    )
