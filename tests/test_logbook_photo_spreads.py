"""Several spreads of a logbook in one logbook-photo update (#725): stored
in order, read one after the other (each continuing where the previous one
ended), and reviewed together."""

import json

import pytest
from logbook_photos import review  # pyright: ignore[reportMissingImports]
from models import (  # pyright: ignore[reportMissingImports]
    LogbookPhoto,
    LogbookPhotoUpdate,
    db,
)
from services import logbook_reader  # pyright: ignore[reportMissingImports]

from tests.test_logbook_photo_updates import _login, _photo, _world
from tests.test_logbook_reader_client import URL, _Response


@pytest.fixture
def reader_on(monkeypatch):
    monkeypatch.setenv("OPENHANGAR_LOGBOOK_READER_URL", URL)
    monkeypatch.setattr(logbook_reader, "start", lambda _update_id: None)


def _field(value):
    return {"value": value, "source": "read"}


def _upload(app, client, data):
    uid, _tid, ac = _world(app)
    _login(client, uid)
    r = client.post(
        "/logbook-photos/new",
        data={"aircraft_id": ac, **data},
        content_type="multipart/form-data",
    )
    with app.app_context():
        return r, LogbookPhotoUpdate.query.one().id


def _replies(monkeypatch, bodies):
    """The reader answers each call with the next body; returns the
    requests sent."""
    sent = []

    def urlopen(request, timeout):
        sent.append(json.loads(request.data))
        return _Response(json.dumps(bodies[len(sent) - 1]).encode())

    monkeypatch.setattr(logbook_reader.urllib.request, "urlopen", urlopen)
    return sent


def _read(app, update_id):
    with app.app_context():
        logbook_reader.read_update(update_id)
        update = db.session.get(LogbookPhotoUpdate, update_id)
        return update.reading_status, json.loads(update.reading_result or "{}")


class TestUpload:
    def test_the_form_offers_more_spreads(self, app, client):
        uid, _tid, _ac = _world(app)
        _login(client, uid)
        html = client.get("/logbook-photos/new").get_data(as_text=True)
        assert 'name="airframe_left_2"' in html and 'name="pilot_right_4"' in html
        assert "More pages of this logbook" in html

    def test_spreads_are_kept_in_order_empty_ones_skipped(self, app, client):
        r, update_id = _upload(
            app,
            client,
            {
                "airframe_left": _photo(),
                "airframe_right": _photo(),
                # Spread 2 left empty: spread 3 becomes the second.
                "airframe_right_3": _photo(),
            },
        )
        assert r.status_code == 302
        with app.app_context():
            photos = LogbookPhoto.query.filter_by(update_id=update_id).all()
            got = sorted((p.spread, p.slot) for p in photos)
        # A lone photo of a spread holds the whole spread.
        assert got == [(1, "left"), (1, "right"), (2, "left")]
        html = client.get(f"/logbook-photos/{update_id}").get_data(as_text=True)
        assert "Spread 2" in html


class TestChainedReading:
    def test_each_spread_continues_from_the_previous(
        self, app, client, reader_on, monkeypatch
    ):
        _r, update_id = _upload(
            app,
            client,
            {
                "airframe_left": _photo(),
                "airframe_left_2": _photo(),
                "pilot_left": _photo(),
                "pilot_left_2": _photo(),
            },
        )
        first = {
            "airframe": {
                "rows": [
                    {
                        "row": 1,
                        "status": "new",
                        "fields": {
                            "date": _field("2026-11-01"),
                            "from": _field("EBAW"),
                            "to": _field("EBKT"),
                            "flight_end": _field(101.5),
                        },
                    },
                    # No counter read: nothing to continue from.
                    {
                        "row": 2,
                        "status": "new",
                        "fields": {"date": _field("2026-11-02")},
                    },
                ]
            },
            "pilot": {
                "rows": [
                    {
                        "row": 1,
                        "status": "new",
                        "airframe_row": 1,
                        "fields": {"date": _field("2026-11-01"), "se": _field("1:10")},
                    },
                    {"row": 2, "status": "new", "fields": {}},  # no date
                ]
            },
            "links": [[1, 1]],
        }
        second = {
            "airframe": {
                "rows": [
                    # The first spread's row photographed again.
                    {"row": 1, "status": "recorded", "flight_id": -1, "fields": {}},
                    {"row": 2, "status": "new", "fields": {}},
                ]
            },
            "pilot": {
                "rows": [
                    {"row": 1, "status": "new", "airframe_row": 2, "fields": {}},
                    # Linked to the first spread's airframe row.
                    {"row": 2, "status": "new", "airframe_row": -1, "fields": {}},
                    {"row": 3, "status": "recorded", "flight_id": -1, "fields": {}},
                ]
            },
            "links": [[2, 1]],
        }
        sent = _replies(monkeypatch, [first, second])
        status, result = _read(app, update_id)
        assert status == "done" and len(sent) == 2
        airframe_ctx = sent[1]["context"]["airframe"]
        assert airframe_ctx["recent"][-1] == {
            "id": -1,
            "date": "2026-11-01",
            "from": "EBAW",
            "to": "EBKT",
            "flight_end": 101.5,
            "engine_end": None,
            "takeoff": None,
            "landing": None,
        }
        pilot_ctx = sent[1]["context"]["pilot"]
        assert pilot_ctx["recent"][-1]["id"] == -1
        assert pilot_ctx["recent"][-1]["total"] == "1:10"
        assert [f["airframe_row"] for f in pilot_ctx["aircraft_flights"]] == [-1, -2]
        assert [r["row"] for r in result["airframe"]] == [1, 2, 1002]
        assert [r["spread"] for r in result["airframe"]] == [1, 1, 2]
        assert [r["row"] for r in result["pilot"]] == [1, 2, 1001, 1002]
        assert [r.get("airframe_row") for r in result["pilot"]] == [1, None, 1002, 1]
        assert result["links"] == [[1, 1], [1002, 1001]]

    def test_a_book_that_failed_is_not_read_further(
        self, app, client, reader_on, monkeypatch
    ):
        _r, update_id = _upload(
            app,
            client,
            {
                "airframe_left": _photo(),
                "pilot_left": _photo(),
                "pilot_left_2": _photo(),
            },
        )
        sent = _replies(
            monkeypatch,
            [
                {
                    "airframe": {"rows": [{"row": 1, "status": "new", "fields": {}}]},
                    "pilot": {"error": "logbook-not-found"},
                    "links": [],
                }
            ],
        )
        status, result = _read(app, update_id)
        # The second spread holds only the pilot logbook, which failed.
        assert len(sent) == 1
        assert status == "done" and result["errors"] == {"pilot": "logbook-not-found"}
        assert result["airframe"][0]["spread"] == 1


class TestReview:
    def test_rows_are_named_by_spread(self, app):
        with app.test_request_context():
            rows = review.build(
                {
                    "airframe": [
                        {"row": 3, "status": "new", "fields": {}},
                        {"row": 1003, "spread": 2, "status": "new", "fields": {}},
                    ]
                },
                None,
            )["airframe"]["new"]
            assert [r.label for r in rows] == ["Row 3", "Spread 2, row 3"]
