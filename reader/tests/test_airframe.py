"""Reading an airframe page: the cross-checks, with a fake model that knows
what each synthetic cell says (the real model is tested on real photos,
privately: they are personal logbooks)."""

import numpy as np
from openhangar_reader.airframe import _dist, counter_chain, ditto, read_airframe

FIELDS = (
    "date",
    "pilot",
    "from",
    "to",
    "takeoff",
    "landing",
    "flight",
    "engine",
    "pax",
    "landings",
)


class FakeReader:
    """Scores 0 for a cell's true text, lower the further a candidate is."""

    def __init__(self) -> None:
        self.truth: dict[bytes, str] = {}

    def cell(self, text: str, width: int = 100) -> np.ndarray:
        img = np.full((30, width), 255, np.uint8)
        img[10:20, 5 : min(width - 5, 45)] = 0  # ink
        img[0, len(self.truth) % width] = 0  # makes every cell unique
        img[1, len(self.truth) // width] = 0
        self.truth[img.tobytes()] = text
        return img

    def encode(self, image) -> str:
        return self.truth.get(np.asarray(image).tobytes(), "")

    def score(self, hidden: str, text: str) -> float:
        return 0.0 if text == hidden else -5.0 - _dist(text, hidden)

    def read(self, image, chars=None, max_len=16) -> str:
        return self.encode(image)

    def best(self, image, candidates):
        hidden = self.encode(image)
        return sorted(((self.score(hidden, c), c) for c in candidates), reverse=True)


def _page(reader: FakeReader, rows: list[dict[str, str]], total: int = 4):
    cells = {}
    for r in range(1, total + 1):
        values = rows[r - 1] if r <= len(rows) else {}
        for f in FIELDS:
            if f in values:
                width = 20 if values[f] == '"' else 100
                cells[(r, f)] = reader.cell(values[f], width)
            else:
                cells[(r, f)] = np.full((30, 100), 255, np.uint8)
    return cells


CTX = {
    "today": "2026-11-30",
    "recent": [
        {
            "date": "2026-11-01",
            "from": "EBAW",
            "to": "EGHF",
            "flight_end": 1559.0,
            "engine_end": 1977.6,
            "takeoff": "09:00",
            "landing": "10:12",
        },
        {
            "id": 42,
            "date": "2026-11-02",
            "from": "EGHF",
            "to": "EBAW",
            "flight_end": 1560.2,
            "engine_end": 1979.1,
            "takeoff": "16:30",
            "landing": "17:42",
        },
    ],
    "airfields": {"EBAW": 3, "EGHF": 2, "EBNM": 1},
    "pilots": ["JANSSENS", "VOGEL"],
    "previous_pilot": "VOGEL",
    "airfield_codes": ["EBAW", "EGHF", "EBNM", "LFAV"],
}

PAGE = [
    # The last recorded flight, written again on this page.
    {
        "date": "02/11/26",
        "pilot": "JANSSENS",
        "from": "EGHF",
        "to": "EBAW",
        "takeoff": "1630",
        "landing": "1742",
        "flight": "1560.2/1.2",
        "engine": "1979.1/1.5",
        "pax": "1",
        "landings": "1",
    },
    # A new flight.
    {
        "date": "13/11/26",
        "pilot": "VOGEL",
        "from": "EBAW",
        "to": "EBNM",
        "takeoff": "1054",
        "landing": "1130",
        "flight": "1560.8/0.6",
        "engine": "1980.1/1.0",
        "pax": "1",
        "landings": "2",
    },
    # Same day, same pilot (ditto marks), to an airfield never used before.
    {
        "date": '"',
        "pilot": '"',
        "from": "EBNM",
        "to": "LFAV",
        "takeoff": "1200",
        "landing": "1242",
        "flight": "1561.5/0.7",
        "engine": "1981.0/0.9",
        "pax": "0",
        "landings": "1",
    },
]


def _values(row):
    return {k: v["value"] for k, v in row["fields"].items()}


def test_a_page_continuing_the_recorded_flights():
    reader = FakeReader()
    rows = read_airframe(reader, _page(reader, PAGE), 4, CTX)
    assert [r["status"] for r in rows] == ["recorded", "new", "new"]  # row 4 empty

    # Matched to recorded flight 42; the fields say what the page says.
    assert rows[0]["flight_id"] == 42 and rows[1]["flight_id"] is None
    recorded = rows[0]["fields"]
    assert recorded["date"] == {"value": "2026-11-02", "source": "read"}
    assert recorded["flight_end"]["value"] == 1560.2

    expected = {
        "date": "2026-11-13",
        "pilot": "VOGEL",
        "from": "EBAW",
        "to": "EBNM",
        "takeoff": "10:54",
        "landing": "11:30",
        "flight_start": 1560.2,
        "flight_end": 1560.8,
        "engine_start": 1979.1,
        "engine_end": 1980.1,
        "pax": 1,
        "landings": 2,
    }
    assert expected.items() <= _values(rows[1]).items()

    third = rows[2]["fields"]
    assert third["date"] == {"value": "2026-11-13", "source": "implied"}
    assert third["pilot"] == {"value": "VOGEL", "source": "implied"}
    # A real ICAO code never used by this aircraft: proposed, but to check.
    assert third["to"] == {"value": "LFAV", "source": "doubtful"}
    assert third["from"]["value"] == "EBNM"
    assert (third["takeoff"]["value"], third["landing"]["value"]) == ("12:00", "12:42")


def test_an_unknown_code_is_not_proposed_as_an_airfield():
    reader = FakeReader()
    page = [dict(PAGE[1], to="XQZW")]
    rows = read_airframe(reader, _page(reader, page, 2), 2, CTX)
    assert rows[0]["fields"]["to"]["value"] in CTX["airfields"]


def test_a_misreading_of_a_known_pilot_is_not_a_new_pilot():
    reader = FakeReader()
    page = [dict(PAGE[1], pilot="KLEN")]
    rows = read_airframe(reader, _page(reader, page, 2), 2, CTX)
    assert rows[0]["fields"]["pilot"]["value"] == "VOGEL"


def test_a_new_pilot_is_proposed_but_doubtful():
    reader = FakeReader()
    page = [dict(PAGE[1], pilot="DUPONT")]
    rows = read_airframe(reader, _page(reader, page, 2), 2, CTX)
    assert rows[0]["fields"]["pilot"] == {"value": "DUPONT", "source": "doubtful"}


def test_without_any_history():
    reader = FakeReader()
    page = [dict(PAGE[1], flight="0.6/0.6", engine="1.0/1.0", takeoff="99")]
    rows = read_airframe(reader, _page(reader, page, 2), 2, {"today": "2026-11-30"})
    fields = rows[0]["fields"]
    assert rows[0]["status"] == "new"
    assert fields["pilot"] == {"value": "VOGEL", "source": "doubtful"}
    assert fields["to"] == {"value": "EBNM", "source": "doubtful"}
    assert fields["flight_end"]["value"] == 0.6
    # An unreadable takeoff time: nothing proposed.
    assert fields["takeoff"] == {"value": None, "source": "doubtful"}


def test_an_empty_page():
    reader = FakeReader()
    assert read_airframe(reader, _page(reader, [], 2), 2, CTX) == []


def test_missing_single_digits_are_left_empty():
    reader = FakeReader()
    page = [{k: v for k, v in PAGE[1].items() if k not in ("pax", "landings")}]
    rows = read_airframe(reader, _page(reader, page, 1), 1, CTX)
    assert rows[0]["fields"]["pax"] == {"value": None, "source": "doubtful"}


def test_counter_chain_prefers_the_written_values():
    reader = FakeReader()
    cells = {
        (1, "flight"): reader.cell("10.5/0.5"),
        (2, "flight"): reader.cell("11.2/0.7"),
    }
    start, ends, sources = counter_chain(
        reader, cells, [1, 2], "flight", [9.0, 10.0], [1.0, 1.0]
    )
    assert (start, ends, sources) == (10.0, [10.5, 11.2], ["read", "read"])


def test_ditto_marks():
    assert ditto(np.full((30, 20), 255, np.uint8), 100)  # nothing written
    reader = FakeReader()
    assert ditto(reader.cell('"', 20), 100)
    assert not ditto(reader.cell("13/11/26"), 100)
