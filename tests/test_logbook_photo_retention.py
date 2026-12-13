"""Original logbook photos go to the trash some months after their flights
were saved, and are deleted from it a month later (#890)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from models import LogbookPhoto, LogbookPhotoUpdate, db  # pyright: ignore[reportMissingImports]
from services import logbook_photo_retention as retention  # pyright: ignore[reportMissingImports]

from tests.test_logbook_photo_updates import _folder, _login, _photo, _world

SAVED = datetime(2026, 1, 31, 12, tzinfo=UTC)


def _saved_update(app, client, *, page=True, saved_at=SAVED):
    uid, _tid, ac = _world(app)
    _login(client, uid)
    client.post(
        "/logbook-photos/new",
        data={"aircraft_id": ac, "airframe_left": _photo()},
        content_type="multipart/form-data",
    )
    with app.app_context():
        update = LogbookPhotoUpdate.query.one()
        update.status = "saved"
        update.saved_at = saved_at
        photo = update.photos[0]
        if page:
            photo.page_filename = "page-straightened.jpg"
            (_folder(app) / photo.page_filename).write_bytes(b"\xff\xd8\xffpage")
        db.session.commit()
        return update.id, photo.id, photo.filename


def _run(app, now):
    with app.app_context():
        return retention.run(app.config["UPLOAD_FOLDER"], now=now)


class TestSetting:
    @pytest.mark.parametrize(
        ("value", "months"),
        [
            (None, 6),
            ("", 6),
            ("3", 3),
            (" 12 ", 12),
            ("0", None),
            ("-1", 6),
            ("six", 6),
        ],
    )
    def test_months(self, monkeypatch, value, months):
        if value is None:
            monkeypatch.delenv(retention.KEEP_ENV, raising=False)
        else:
            monkeypatch.setenv(retention.KEEP_ENV, value)
        assert retention.keep_months() == months

    @pytest.mark.parametrize(
        ("moment", "months", "expected"),
        [
            (datetime(2026, 8, 31), 6, datetime(2027, 2, 28)),
            (datetime(2027, 8, 31), 6, datetime(2028, 2, 29)),
            (datetime(2026, 1, 15), 11, datetime(2026, 12, 15)),
            (datetime(2026, 1, 15), 12, datetime(2027, 1, 15)),
        ],
    )
    def test_add_months(self, moment, months, expected):
        assert retention.add_months(moment, months) == expected


class TestRun:
    def test_trash_then_delete(self, app, client):
        update_id, photo_id, filename = _saved_update(app, client)
        original = _folder(app) / filename
        # 31 January + 6 months: 31 July. Not the day before.
        assert _run(app, datetime(2026, 7, 30, 13, tzinfo=UTC)) == (0, 0)
        assert original.is_file()
        moved = datetime(2026, 7, 31, 13, tzinfo=UTC)
        assert _run(app, moved) == (1, 0)
        assert not original.exists()
        with app.app_context():
            photo = db.session.get(LogbookPhoto, photo_id)
            trashed = Path(app.config["UPLOAD_FOLDER"]) / photo.original_trash
            assert photo.original_trashed_at is not None
        assert trashed.read_bytes().startswith(b"\xff\xd8")
        # Shown as the straightened page from now on.
        r = client.get(f"/logbook-photos/{update_id}/photos/{photo_id}")
        assert r.status_code == 200 and r.data == b"\xff\xd8\xffpage"
        html = client.get(f"/logbook-photos/{update_id}").get_data(as_text=True)
        assert "The original photo was deleted" in html
        # A month in the trash, then gone (and its folder with it).
        assert _run(app, moved + timedelta(days=29)) == (0, 0)
        assert _run(app, moved + timedelta(days=31)) == (0, 1)
        assert not trashed.exists() and not trashed.parent.exists()
        with app.app_context():
            photo = db.session.get(LogbookPhoto, photo_id)
            assert photo.original_trash is None and photo.original_trashed_at
        assert _run(app, moved + timedelta(days=60)) == (0, 0)

    def test_kept_without_a_straightened_page(self, app, client):
        _saved_update(app, client, page=False)
        assert _run(app, SAVED + timedelta(days=400)) == (0, 0)

    def test_kept_when_the_straightened_page_is_missing(self, app, client):
        _update_id, _photo_id, _filename = _saved_update(app, client)
        (_folder(app) / "page-straightened.jpg").unlink()
        assert _run(app, SAVED + timedelta(days=400)) == (0, 0)

    def test_an_original_already_missing(self, app, client):
        _update_id, photo_id, filename = _saved_update(app, client)
        (_folder(app) / filename).unlink()
        assert _run(app, SAVED + timedelta(days=400)) == (1, 0)
        with app.app_context():
            assert db.session.get(LogbookPhoto, photo_id).original_trash is None

    def test_pending_updates_keep_their_originals(self, app, client):
        update_id, _photo_id, filename = _saved_update(app, client)
        with app.app_context():
            update = db.session.get(LogbookPhotoUpdate, update_id)
            update.status = "pending"
            db.session.commit()
        assert _run(app, SAVED + timedelta(days=400)) == (0, 0)
        assert (_folder(app) / filename).is_file()

    def test_kept_for_ever(self, app, client, monkeypatch):
        monkeypatch.setenv(retention.KEEP_ENV, "0")
        update_id, _photo_id, _filename = _saved_update(app, client)
        assert _run(app, SAVED + timedelta(days=4000)) == (0, 0)
        html = client.get(f"/logbook-photos/{update_id}").get_data(as_text=True)
        assert "logbook-originals-kept-until" not in html


class TestPage:
    def test_says_until_when(self, app, client):
        update_id, _photo_id, _filename = _saved_update(app, client)
        html = client.get(f"/logbook-photos/{update_id}").get_data(as_text=True)
        assert "kept until 2026-07-31" in html

    def test_saving_records_when(self, app, client):
        from tests.test_logbook_photo_review import read_page

        page = read_page(app, client)
        client.post(
            f"/logbook-photos/{page['update']}/save",
            data={
                "a3_include": "1",
                "a3_date": "2026-11-13",
                "a3_flight_end": "1560.8",
            },
        )
        with app.app_context():
            update = db.session.get(LogbookPhotoUpdate, page["update"])
            assert update.status == "saved" and update.saved_at is not None

    def test_a_photo_without_any_image_left(self, app, client):
        update_id, photo_id, _filename = _saved_update(app, client, page=False)
        with app.app_context():
            db.session.get(LogbookPhoto, photo_id).original_trashed_at = SAVED
            db.session.commit()
        assert (
            client.get(f"/logbook-photos/{update_id}/photos/{photo_id}").status_code
            == 404
        )
