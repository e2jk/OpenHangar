"""Page corners placed by hand on a logbook photo (#888): the editor, the
corners kept with the photos and sent to the reader."""

import json

import pytest
from models import LogbookPhoto, LogbookPhotoUpdate, db  # pyright: ignore[reportMissingImports]
from services import logbook_reader  # pyright: ignore[reportMissingImports]

from tests.test_logbook_photo_updates import _login, _photo, _world
from tests.test_logbook_reader_client import URL, _Response

LEFT = [[0.05, 0.1], [0.5, 0.1], [0.5, 0.9], [0.05, 0.9]]
RIGHT = [[0.5, 0.1], [0.95, 0.1], [0.95, 0.9], [0.5, 0.9]]


@pytest.fixture
def reader_on(monkeypatch):
    monkeypatch.setenv("OPENHANGAR_LOGBOOK_READER_URL", URL + "/")
    started: list[int] = []
    monkeypatch.setattr(logbook_reader, "start", started.append)
    return started


def _upload(app, client, **photos):
    uid, _tid, ac = _world(app)
    _login(client, uid)
    client.post(
        "/logbook-photos/new",
        data={"aircraft_id": ac, **(photos or {"airframe_left": _photo()})},
        content_type="multipart/form-data",
    )
    with app.app_context():
        update = LogbookPhotoUpdate.query.one()
        photos_ = {p.slot: p.id for p in update.photos}
        return update.id, photos_


def _url(update_id, book="airframe", spread=1):
    return f"/logbook-photos/{update_id}/{book}/spreads/{spread}/corners"


class TestEditor:
    def test_one_photo_of_a_spread_has_eight_handles(self, app, client):
        update_id, photos = _upload(app, client)
        html = client.get(_url(update_id)).get_data(as_text=True)
        assert "Place the page corners" in html and "data-corners-editor" in html
        assert "blue for the left page" in html
        # Two pages, started inside the photo's edges.
        assert "[[0.05, 0.08], [0.5, 0.08]" in html
        assert f'name="corners_{photos["left"]}"' in html
        assert "Let the reader find the pages again" not in html  # none placed

    def test_two_photos_have_four_handles_each(self, app, client):
        update_id, _photos = _upload(
            app, client, airframe_left=_photo(), airframe_right=_photo("r.jpg")
        )
        html = client.get(_url(update_id)).get_data(as_text=True)
        assert html.count("data-corners-editor") == 2
        assert "[[0.08, 0.08], [0.92, 0.08], [0.92, 0.92], [0.08, 0.92]]" in html
        assert "Right page" in html

    def test_unknown_book_or_spread(self, app, client):
        update_id, _photos = _upload(app, client)
        assert client.get(_url(update_id, "pilot")).status_code == 404
        assert client.get(_url(update_id, spread=2)).status_code == 404

    def test_the_review_page_links_to_it(self, app, client):
        update_id, _photos = _upload(app, client)
        html = client.get(f"/logbook-photos/{update_id}").get_data(as_text=True)
        assert _url(update_id) in html

    def test_not_once_saved(self, app, client):
        update_id, _photos = _upload(app, client)
        with app.app_context():
            db.session.get(LogbookPhotoUpdate, update_id).status = "saved"
            db.session.commit()
        r = client.get(_url(update_id))
        assert r.status_code == 302 and r.headers["Location"].endswith(
            f"/logbook-photos/{update_id}"
        )
        html = client.get(f"/logbook-photos/{update_id}").get_data(as_text=True)
        assert "data-page-corners-link" not in html


class TestSave:
    def test_saved_and_read_again(self, app, client, reader_on):
        update_id, photos = _upload(app, client)
        r = client.post(
            _url(update_id),
            data={f"corners_{photos['left']}": json.dumps([LEFT, RIGHT])},
        )
        assert r.status_code == 302
        with app.app_context():
            photo = db.session.get(LogbookPhoto, photos["left"])
            assert photo.corners == [LEFT, RIGHT]
            assert db.session.get(LogbookPhotoUpdate, update_id).reading_status == (
                "queued"
            )
        assert reader_on == [update_id, update_id]  # on upload, then again
        html = client.get(_url(update_id)).get_data(as_text=True)
        assert "Let the reader find the pages again" in html
        assert "[[0.05, 0.1], [0.5, 0.1]" in html  # where they were placed
        detail = client.get(f"/logbook-photos/{update_id}").get_data(as_text=True)
        assert "corners placed by hand" in detail

    def test_without_the_reader_they_are_only_kept(self, app, client):
        update_id, photos = _upload(app, client)
        html = client.get(_url(update_id)).get_data(as_text=True)
        assert "Save the corners" in html
        client.post(
            _url(update_id),
            data={f"corners_{photos['left']}": json.dumps([LEFT, RIGHT])},
        )
        with app.app_context():
            assert db.session.get(LogbookPhoto, photos["left"]).corners == [LEFT, RIGHT]
            assert db.session.get(LogbookPhotoUpdate, update_id).reading_status is None

    def test_back_to_finding_the_pages(self, app, client, reader_on):
        update_id, photos = _upload(app, client)
        with app.app_context():
            db.session.get(LogbookPhoto, photos["left"]).corners = [LEFT, RIGHT]
            db.session.commit()
        client.post(_url(update_id), data={"action": "clear"})
        with app.app_context():
            assert db.session.get(LogbookPhoto, photos["left"]).corners is None

    @pytest.mark.parametrize(
        "corners",
        [
            "",
            "not json",
            json.dumps([LEFT]),  # one page for a spread in one photo
            json.dumps([LEFT[:3], RIGHT]),
            json.dumps([[*LEFT[:3], [0.1]], RIGHT]),
            json.dumps([[*LEFT[:3], [0.1, 1.5]], RIGHT]),
            json.dumps([[*LEFT[:3], ["a", 0.5]], RIGHT]),
            json.dumps([[*LEFT[:3], None], RIGHT]),
            json.dumps({"a": 1}),
            json.dumps(["x", RIGHT]),
        ],
    )
    def test_corners_that_cant_be_used(self, app, client, corners):
        update_id, photos = _upload(app, client)
        r = client.post(_url(update_id), data={f"corners_{photos['left']}": corners})
        assert r.status_code == 302 and r.headers["Location"].endswith(_url(update_id))
        assert "could not be read" in client.get(_url(update_id)).get_data(as_text=True)
        with app.app_context():
            assert db.session.get(LogbookPhoto, photos["left"]).corners is None


class TestReading:
    def _read(self, app, client, monkeypatch, reply):
        update_id, photos = _upload(app, client)
        with app.app_context():
            db.session.get(LogbookPhoto, photos["left"]).corners = [LEFT, RIGHT]
            db.session.commit()
        sent = {}

        def urlopen(request, timeout):
            sent["body"] = json.loads(request.data)
            return _Response(json.dumps(reply).encode())

        monkeypatch.setattr(logbook_reader.urllib.request, "urlopen", urlopen)
        with app.app_context():
            logbook_reader.read_update(update_id)
            update = db.session.get(LogbookPhotoUpdate, update_id)
            update.reading_status = "done"
            db.session.commit()
        return update_id, sent["body"]

    def test_the_corners_are_sent(self, app, client, reader_on, monkeypatch):
        reply = {"airframe": {"rows": [], "corners": True}, "links": []}
        update_id, body = self._read(app, client, monkeypatch, reply)
        (photo,) = body["books"]["airframe"]["photos"]
        assert photo["corners"] == [LEFT, RIGHT]
        html = client.get(f"/logbook-photos/{update_id}").get_data(as_text=True)
        assert "too old to use the corners" not in html

    def test_a_reader_too_old_for_them(self, app, client, reader_on, monkeypatch):
        update_id, _body = self._read(
            app, client, monkeypatch, {"airframe": {"rows": []}, "links": []}
        )
        with app.app_context():
            result = json.loads(
                db.session.get(LogbookPhotoUpdate, update_id).reading_result
            )
        assert result["corners_ignored"] == ["airframe"]
        html = client.get(f"/logbook-photos/{update_id}").get_data(as_text=True)
        assert "too old to use the corners" in html
