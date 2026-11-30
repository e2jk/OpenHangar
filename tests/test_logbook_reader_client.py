"""Reading photographed airframe logbooks with the companion reader (#695):
the context sent, the HTTP call, storing the proposals and showing them."""

import io
import json
import urllib.error
from datetime import date, time

import pytest
from models import (  # pyright: ignore[reportMissingImports]
    Flight,
    LogbookPhotoUpdate,
    User,
    db,
)
from services import logbook_reader  # pyright: ignore[reportMissingImports]

from tests.test_logbook_photo_updates import _login, _photo, _world

URL = "http://reader:8080"


@pytest.fixture
def reader_on(monkeypatch):
    monkeypatch.setenv("OPENHANGAR_LOGBOOK_READER_URL", URL + "/")
    started: list[int] = []
    monkeypatch.setattr(logbook_reader, "start", started.append)
    return started


def _upload(app, client, data=None):
    uid, _tid, ac = _world(app)
    _login(client, uid)
    client.post(
        "/logbook-photos/new",
        data=data or {"aircraft_id": ac, "airframe_left": _photo()},
        content_type="multipart/form-data",
    )
    with app.app_context():
        return uid, ac, LogbookPhotoUpdate.query.one().id


def _set(app, update_id, **values):
    with app.app_context():
        update = db.session.get(LogbookPhotoUpdate, update_id)
        for k, v in values.items():
            setattr(update, k, v)
        db.session.commit()


class TestQueueing:
    def test_only_http_urls_are_used(self, monkeypatch):
        monkeypatch.setenv("OPENHANGAR_LOGBOOK_READER_URL", "file:///etc/passwd")
        assert logbook_reader.reader_url() is None
        monkeypatch.setenv("OPENHANGAR_LOGBOOK_READER_URL", "https://reader.lan/")
        assert logbook_reader.reader_url() == "https://reader.lan"

    def test_off_without_the_url(self, app, client, monkeypatch):
        monkeypatch.delenv("OPENHANGAR_LOGBOOK_READER_URL", raising=False)
        _uid, _ac, update_id = _upload(app, client)
        with app.app_context():
            assert db.session.get(LogbookPhotoUpdate, update_id).reading_status is None
        html = client.get(f"/logbook-photos/{update_id}").get_data(as_text=True)
        assert "comes next" in html

    def test_airframe_photos_are_queued(self, app, client, reader_on):
        _uid, _ac, update_id = _upload(app, client)
        assert reader_on == [update_id]
        with app.app_context():
            assert (
                db.session.get(LogbookPhotoUpdate, update_id).reading_status == "queued"
            )
        html = client.get(f"/logbook-photos/{update_id}").get_data(as_text=True)
        assert "logbook-reading-queued" in html

    def test_pilot_log_photos_alone_are_not_read_yet(self, app, client, reader_on):
        uid, _tid, _ac = _world(app)
        _login(client, uid)
        client.post(
            "/logbook-photos/new",
            data={"pilot_left": _photo()},
            content_type="multipart/form-data",
        )
        assert reader_on == []

    def test_read_again_after_a_failure_but_not_while_queued(
        self, app, client, reader_on
    ):
        _uid, _ac, update_id = _upload(app, client)
        client.post(f"/logbook-photos/{update_id}/read")
        assert reader_on == [update_id]  # still queued: not sent twice
        _set(app, update_id, reading_status="failed", reading_error="unreachable")
        r = client.post(f"/logbook-photos/{update_id}/read")
        assert r.status_code == 302 and reader_on == [update_id, update_id]


class TestDetail:
    def test_proposed_rows_are_shown(self, app, client, reader_on):
        _uid, _ac, update_id = _upload(app, client)
        rows = [
            {"row": 1, "status": "recorded", "fields": {}},
            {
                "row": 2,
                "status": "new",
                "fields": {
                    "date": {"value": "2026-11-13", "source": "read"},
                    "to": {"value": "EBNM", "source": "doubtful"},
                    "pax": {"value": None, "source": "read"},
                    "landings": {"value": None, "source": "read"},
                },
            },
        ]
        _set(app, update_id, reading_status="done", reading_result=json.dumps(rows))
        html = client.get(f"/logbook-photos/{update_id}").get_data(as_text=True)
        assert "One row on these pages is already recorded" in html
        assert "One new flight read from the photos" in html
        assert "2026-11-13" in html and "EBNM ?" in html

    def test_no_new_rows(self, app, client, reader_on):
        _uid, _ac, update_id = _upload(app, client)
        _set(app, update_id, reading_status="done", reading_result="[]")
        html = client.get(f"/logbook-photos/{update_id}").get_data(as_text=True)
        assert "No new flights were found" in html

    def test_logbook_not_found_asks_for_a_new_photo(self, app, client, reader_on):
        _uid, _ac, update_id = _upload(app, client)
        _set(app, update_id, reading_status="failed", reading_error="logbook-not-found")
        html = client.get(f"/logbook-photos/{update_id}").get_data(as_text=True)
        assert "Retake it" in html and "Read again" in html

    def test_other_failures_name_the_error(self, app, client, monkeypatch):
        monkeypatch.delenv("OPENHANGAR_LOGBOOK_READER_URL", raising=False)
        _uid, _ac, update_id = _upload(app, client)
        _set(app, update_id, reading_status="failed", reading_error="unreachable")
        html = client.get(f"/logbook-photos/{update_id}").get_data(as_text=True)
        assert "(unreachable)" in html and "Read again" not in html


class TestContext:
    def test_recent_flights_airfields_and_pilots(self, app, client):
        uid, _tid, ac = _world(app)
        with app.app_context():
            db.session.get(User, uid).name = "Emilien Klein"
            db.session.add_all(
                [
                    Flight(
                        aircraft_id=ac,
                        date=date(2026, 11, 1),
                        departure_icao="EBAW",
                        arrival_icao="EBNM",
                        flight_time_counter_end=1560.2,
                        engine_time_counter_end=1979.1,
                        takeoff_time=time(10, 5),
                        landing_time=time(11, 0),
                        pic_name="Peeters",
                    ),
                    Flight(
                        aircraft_id=ac,
                        date=date(2026, 11, 2),
                        departure_icao="EBNM",
                        arrival_icao="ZZZZ",
                        flight_time_counter_end=1561.0,
                        departure_time=time(9, 0),
                        pic_user_id=uid,
                    ),
                    Flight(aircraft_id=ac, date=date(2026, 11, 3)),  # no counter
                ]
            )
            db.session.commit()
            ctx = logbook_reader.build_context(ac, date(2026, 11, 30))
        assert ctx["today"] == "2026-11-30"
        assert [f["date"] for f in ctx["recent"]] == ["2026-11-01", "2026-11-02"]
        first, second = ctx["recent"]
        assert first["takeoff"] == "10:05" and first["landing"] == "11:00"
        assert second["engine_end"] is None and second["takeoff"] == "09:00"
        assert second["landing"] is None
        assert ctx["airfields"] == {"EBAW": 1, "EBNM": 2}
        assert ctx["pilots"] == ["PEETERS", "KLEIN"]
        assert ctx["previous_pilot"] == "KLEIN"
        assert "EBAW" in ctx["airfield_codes"]

    def test_a_pilot_without_a_name(self, app, client):
        uid, _tid, ac = _world(app)
        with app.app_context():
            db.session.add(
                Flight(
                    aircraft_id=ac,
                    date=date(2026, 11, 1),
                    flight_time_counter_end=1.0,
                    pic_user_id=uid,
                )
            )
            db.session.commit()
            ctx = logbook_reader.build_context(ac, date(2026, 11, 30))
        assert ctx["pilots"] == [] and ctx["previous_pilot"] is None


class _Response(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestReading:
    def _queued(self, app, client, reader_on):
        return _upload(app, client)[2]

    def _read(self, app, update_id):
        with app.app_context():
            logbook_reader.read_update(update_id)
            update = db.session.get(LogbookPhotoUpdate, update_id)
            return update.reading_status, update.reading_error, update.reading_result

    def test_rows_are_stored(self, app, client, reader_on, monkeypatch):
        update_id = self._queued(app, client, reader_on)
        sent = {}

        def urlopen(request, timeout):
            sent["url"] = request.full_url
            sent["body"] = json.loads(request.data)
            return _Response(json.dumps({"rows": [{"row": 1}]}).encode())

        monkeypatch.setattr(logbook_reader.urllib.request, "urlopen", urlopen)
        status, error, result = self._read(app, update_id)
        assert (status, error, json.loads(result)) == ("done", None, [{"row": 1}])
        assert sent["url"] == URL + "/read"
        assert sent["body"]["layout"] == "airframe-be"
        assert [p["slot"] for p in sent["body"]["photos"]] == ["left"]

    def test_a_reader_error_is_kept(self, app, client, reader_on, monkeypatch):
        update_id = self._queued(app, client, reader_on)

        def urlopen(request, timeout):
            body = io.BytesIO(b'{"error": "logbook-not-found"}')
            raise urllib.error.HTTPError(request.full_url, 422, "x", {}, body)

        monkeypatch.setattr(logbook_reader.urllib.request, "urlopen", urlopen)
        assert self._read(app, update_id)[:2] == ("failed", "logbook-not-found")

    def test_an_error_without_json(self, app, client, reader_on, monkeypatch):
        update_id = self._queued(app, client, reader_on)

        def urlopen(request, timeout):
            raise urllib.error.HTTPError(
                request.full_url, 502, "x", {}, io.BytesIO(b"<html>")
            )

        monkeypatch.setattr(logbook_reader.urllib.request, "urlopen", urlopen)
        assert self._read(app, update_id)[:2] == ("failed", "unreachable")

    def test_an_unreachable_reader(self, app, client, reader_on, monkeypatch):
        update_id = self._queued(app, client, reader_on)

        def urlopen(request, timeout):
            raise urllib.error.URLError("refused")

        monkeypatch.setattr(logbook_reader.urllib.request, "urlopen", urlopen)
        assert self._read(app, update_id)[:2] == ("failed", "unreachable")

    def test_nothing_to_do(self, app, client, monkeypatch):
        monkeypatch.delenv("OPENHANGAR_LOGBOOK_READER_URL", raising=False)
        with app.app_context():
            logbook_reader.read_update(999)  # no such update, reader off

    def test_start_runs_in_a_thread_with_an_app_context(self, app, monkeypatch):
        seen = []
        monkeypatch.setattr(logbook_reader, "read_update", seen.append)

        class _Thread:
            def __init__(self, target, args, **_kw):
                self.target, self.args = target, args

            def start(self):
                self.target(*self.args)

        monkeypatch.setattr(logbook_reader.threading, "Thread", _Thread)
        with app.app_context():
            logbook_reader.start(7)
        assert seen == [7]
