"""A counter photo on the flight form read by the optional logbook reader
(#641): the reading fills the counter field, checked like a typed value."""

import io
import json
import urllib.error
from datetime import date
from typing import Any, Self

import pytest
from flask import Flask
from flask.testing import FlaskClient
from models import Flight, db  # pyright: ignore[reportMissingImports]
from services import logbook_reader  # pyright: ignore[reportMissingImports]

from tests.test_flights import _add_aircraft, _create_user_and_tenant, _login
from tests.test_photo_hints import photo

URL = "http://reader.lan:8080"


class _Response(io.BytesIO):
    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


@pytest.fixture
def reader(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The reader answers `answer["body"]`; what it was sent is kept."""
    monkeypatch.setenv("OPENHANGAR_LOGBOOK_READER_URL", URL)
    seen: dict[str, Any] = {"body": {"value": 1556.6}}

    def urlopen(request: Any, timeout: float) -> _Response:
        seen["url"] = request.full_url
        seen["sent"] = json.loads(request.data)
        return _Response(json.dumps(seen["body"]).encode())

    monkeypatch.setattr(logbook_reader.urllib.request, "urlopen", urlopen)
    return seen


def _post(client: FlaskClient, **form: Any) -> Any:
    data = {"photo": (io.BytesIO(photo()), "hobbs.jpg"), **form}
    return client.post(
        "/flights/photo-hints", data=data, content_type="multipart/form-data"
    )


def _world(app: Flask, client: FlaskClient) -> int:
    _uid, tid = _create_user_and_tenant(app)
    ac = _add_aircraft(app, tid)
    with app.app_context():
        db.session.add_all(
            [
                Flight(
                    aircraft_id=ac,
                    date=date(2026, 10, 29),
                    flight_time_counter_end=1555.1,
                    engine_time_counter_end=1972.8,
                ),
                Flight(aircraft_id=ac, date=date(2026, 10, 30)),
            ]
        )
        db.session.commit()
    _login(app, client)
    return ac


def test_an_after_flight_photo_reads_the_end_counter(
    app: Flask, client: FlaskClient, reader: dict[str, Any]
) -> None:
    ac = _world(app, client)
    out = _post(client, slot="flight_counter_photo", aircraft_id=str(ac))
    assert out.json["counter"] == {"field": "flight_time_counter_end", "value": 1556.6}
    # The reader is told what to expect: the last recorded reading.
    assert reader["url"] == URL + "/counter"
    assert reader["sent"]["kind"] == "flight"
    assert reader["sent"]["previous"] == 1555.1
    assert reader["sent"]["photo"]["jpeg_b64"]
    # The start value already typed wins over the recorded one.
    _post(client, slot="engine_counter_photo", aircraft_id=str(ac), previous="1980.4")
    assert reader["sent"] == {**reader["sent"], "kind": "engine", "previous": 1980.4}
    out = _post(
        client, slot="engine_counter_photo_preflight", aircraft_id=str(ac), previous="x"
    )
    assert out.json["counter"]["field"] == "engine_time_counter_start"
    assert reader["sent"]["previous"] == 1972.8


@pytest.mark.parametrize(
    "body",
    [{"value": None}, {"error": "no-counter"}, {"value": True}, {"value": -1}, []],
)
def test_nothing_read_offers_nothing(
    app: Flask, client: FlaskClient, reader: dict[str, Any], body: Any
) -> None:
    ac = _world(app, client)
    reader["body"] = body
    out = _post(client, slot="flight_counter_photo", aircraft_id=str(ac))
    assert out.status_code == 200 and "counter" not in out.json


def test_no_reading_without_a_counter_slot_reader_or_aircraft(
    app: Flask, client: FlaskClient, reader: dict[str, Any], monkeypatch: Any
) -> None:
    ac = _world(app, client)
    for form in (
        {"slot": "fuel_photo", "aircraft_id": str(ac)},
        {"slot": "flight_counter_photo"},
        {"slot": "flight_counter_photo", "aircraft_id": "999999"},
    ):
        assert "counter" not in _post(client, **form).json
    assert "url" not in reader
    # Not a photo at all: refused before the reader is asked.
    bad = client.post(
        "/flights/photo-hints",
        data={
            "photo": (io.BytesIO(b"not an image"), "x.jpg"),
            "slot": "flight_counter_photo",
            "aircraft_id": str(ac),
        },
        content_type="multipart/form-data",
    )
    assert "counter" not in bad.json and "url" not in reader
    monkeypatch.delenv("OPENHANGAR_LOGBOOK_READER_URL")
    assert (
        "counter"
        not in _post(client, slot="flight_counter_photo", aircraft_id=str(ac)).json
    )


def test_an_unreachable_reader_reads_nothing(
    app: Flask, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert logbook_reader.read_counter(b"x", "flight", None) is None
    monkeypatch.setenv("OPENHANGAR_LOGBOOK_READER_URL", URL)

    def urlopen(request: Any, timeout: float) -> Any:
        raise urllib.error.URLError("down")

    monkeypatch.setattr(logbook_reader.urllib.request, "urlopen", urlopen)
    assert logbook_reader.read_counter(b"x", "flight", None) is None


def test_no_recorded_counter_yet(app: Flask) -> None:
    _uid, tid = _create_user_and_tenant(app)
    ac = _add_aircraft(app, tid)
    with app.app_context():
        assert logbook_reader.last_counter(ac, "engine") is None


def test_the_form_has_the_counter_labels(app: Flask, client: FlaskClient) -> None:
    _world(app, client)
    page = client.get("/flights/new").get_data(as_text=True)
    assert "Check it against the counter." in page and "Use this value" in page
