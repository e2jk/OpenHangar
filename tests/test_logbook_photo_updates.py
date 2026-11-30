"""Pending logbook updates from photographed paper logbooks (#694): the
upload form, the pending list, the photos, discarding."""

import io
from pathlib import Path

import pw_hash as _pw_hash  # pyright: ignore[reportMissingImports]
from models import (  # pyright: ignore[reportMissingImports]
    Aircraft,
    LogbookPhoto,
    LogbookPhotoUpdate,
    Role,
    Tenant,
    TenantUser,
    User,
    db,
)
from PIL import Image
from services import images  # pyright: ignore[reportMissingImports]

from tests.test_passport_stamps import image_bytes


def _world(app, role=Role.ADMIN, email="lb@example.com"):
    with app.app_context():
        tenant = Tenant(name="Logbook Hangar")
        db.session.add(tenant)
        db.session.flush()
        user = User(email=email, password_hash=_pw_hash.hash("pw"), is_active=True)
        db.session.add(user)
        db.session.flush()
        db.session.add(TenantUser(user_id=user.id, tenant_id=tenant.id, role=role))
        ac = Aircraft(
            tenant_id=tenant.id, registration="OO-LB", make="Robin", model="DR400"
        )
        db.session.add(ac)
        db.session.commit()
        return user.id, tenant.id, ac.id


def _login(client, user_id):
    with client.session_transaction() as sess:
        sess["user_id"] = user_id


def _photo(name="page.jpg"):
    return (io.BytesIO(image_bytes()), name)


def _folder(app) -> Path:
    return Path(app.config["UPLOAD_FOLDER"]) / "logbook-photos"


class TestForm:
    def test_form_lists_the_aircraft_and_both_logbooks(self, app, client):
        uid, _tid, _ac = _world(app)
        _login(client, uid)
        html = client.get("/logbook-photos/new").get_data(as_text=True)
        assert (
            "OO-LB" in html
            and 'name="airframe_left"' in html
            and 'name="pilot_right"' in html
        )

    def test_without_pilot_access_is_forbidden(self, app, client):
        uid, _tid, _ac = _world(app, role=Role.VIEWER)
        _login(client, uid)
        assert client.get("/logbook-photos/new").status_code == 403

    def test_no_photo_is_refused(self, app, client):
        uid, _tid, ac = _world(app)
        _login(client, uid)
        r = client.post("/logbook-photos/new", data={"aircraft_id": ac})
        assert r.status_code == 400
        assert "Add at least one photo" in r.get_data(as_text=True)

    def test_airframe_photos_need_an_aircraft(self, app, client):
        uid, _tid, _ac = _world(app)
        _login(client, uid)
        r = client.post(
            "/logbook-photos/new",
            data={"airframe_left": _photo()},
            content_type="multipart/form-data",
        )
        assert r.status_code == 400
        with app.app_context():
            assert LogbookPhotoUpdate.query.count() == 0

    def test_an_invalid_image_stores_nothing(self, app, client):
        uid, _tid, ac = _world(app)
        _login(client, uid)
        # The upload folder is shared by the worker's tests: compare, don't expect empty.
        before = set(_folder(app).glob("*.jpg"))
        r = client.post(
            "/logbook-photos/new",
            data={
                "aircraft_id": ac,
                "airframe_left": _photo(),
                "airframe_right": (io.BytesIO(b"not an image"), "x.jpg"),
            },
            content_type="multipart/form-data",
        )
        assert r.status_code == 400
        with app.app_context():
            assert LogbookPhotoUpdate.query.count() == 0
        assert set(_folder(app).glob("*.jpg")) == before


class TestSaving:
    def test_both_logbooks_are_stored_as_one_pending_update(self, app, client):
        uid, tid, ac = _world(app)
        _login(client, uid)
        r = client.post(
            "/logbook-photos/new",
            data={
                "aircraft_id": ac,
                "airframe_left": _photo(),
                "pilot_left": _photo(),
                "pilot_right": _photo(),
            },
            content_type="multipart/form-data",
        )
        assert r.status_code == 302
        with app.app_context():
            update = LogbookPhotoUpdate.query.one()
            assert (update.tenant_id, update.aircraft_id, update.status) == (
                tid,
                ac,
                "pending",
            )
            got = sorted(
                (p.book, p.slot)
                for p in LogbookPhoto.query.filter_by(update_id=update.id)
            )
            # A lone airframe photo is the whole spread ("left"); the pilot
            # logbook was photographed one page at a time.
            assert got == [("airframe", "left"), ("pilot", "left"), ("pilot", "right")]
            for p in LogbookPhoto.query.all():
                assert (_folder(app) / p.filename).exists()

    def test_a_lone_right_page_counts_as_the_whole_spread(self, app, client):
        uid, _tid, _ac = _world(app)
        _login(client, uid)
        client.post(
            "/logbook-photos/new",
            data={"pilot_right": _photo()},
            content_type="multipart/form-data",
        )
        with app.app_context():
            photo = LogbookPhoto.query.one()
            assert (photo.book, photo.slot) == ("pilot", "left")
            assert LogbookPhotoUpdate.query.one().aircraft_id is None

    def test_logbook_photos_keep_more_resolution_than_other_photos(self):
        big = io.BytesIO()
        Image.new("RGB", (4000, 2000), "white").save(big, format="JPEG")
        from werkzeug.datastructures import FileStorage

        def size(max_side):
            big.seek(0)
            data = images.clean_photo(
                FileStorage(big, filename="p.jpg"), max_side=max_side
            )
            return Image.open(io.BytesIO(data)).size

        assert size(2000) == (2000, 1000)
        assert size(4096) == (4000, 2000)


class TestReview:
    def _saved(self, app, client):
        uid, _tid, ac = _world(app)
        _login(client, uid)
        client.post(
            "/logbook-photos/new",
            data={"aircraft_id": ac, "airframe_left": _photo()},
            content_type="multipart/form-data",
        )
        with app.app_context():
            update = LogbookPhotoUpdate.query.one()
            return uid, update.id, LogbookPhoto.query.one().id

    def test_pending_list_detail_and_photo(self, app, client):
        _uid, update_id, photo_id = self._saved(app, client)
        assert f"/logbook-photos/{update_id}" in client.get(
            "/logbook-photos/"
        ).get_data(as_text=True)
        assert "OO-LB" in client.get(f"/logbook-photos/{update_id}").get_data(
            as_text=True
        )
        r = client.get(f"/logbook-photos/{update_id}/photos/{photo_id}")
        assert r.status_code == 200 and r.mimetype == "image/jpeg"
        assert (
            client.get(
                f"/logbook-photos/{update_id}/photos/{photo_id + 99}"
            ).status_code
            == 404
        )

    def test_empty_pending_list(self, app, client):
        uid, _tid, _ac = _world(app)
        _login(client, uid)
        assert "No logbook photos waiting" in client.get("/logbook-photos/").get_data(
            as_text=True
        )

    def test_another_users_update_is_not_found(self, app, client):
        _uid, update_id, photo_id = self._saved(app, client)
        with app.app_context():
            tenant_id = LogbookPhotoUpdate.query.one().tenant_id
            other = User(
                email="other@example.com",
                password_hash=_pw_hash.hash("pw"),
                is_active=True,
            )
            db.session.add(other)
            db.session.flush()
            db.session.add(
                TenantUser(user_id=other.id, tenant_id=tenant_id, role=Role.ADMIN)
            )
            db.session.commit()
            other_id = other.id
        _login(client, other_id)
        assert client.get(f"/logbook-photos/{update_id}").status_code == 404
        assert (
            client.get(f"/logbook-photos/{update_id}/photos/{photo_id}").status_code
            == 404
        )
        assert client.post(f"/logbook-photos/{update_id}/discard").status_code == 404

    def test_discard_removes_the_update_and_its_files(self, app, client):
        _uid, update_id, _photo_id = self._saved(app, client)
        with app.app_context():
            name = LogbookPhoto.query.one().filename
        r = client.post(f"/logbook-photos/{update_id}/discard")
        assert r.status_code == 302
        with app.app_context():
            assert (
                LogbookPhotoUpdate.query.count() == 0
                and LogbookPhoto.query.count() == 0
            )
        assert not (_folder(app) / name).exists()


def test_airframe_log_links_to_the_form_with_its_aircraft(app, client):
    uid, _tid, ac = _world(app)
    _login(client, uid)
    html = client.get(f"/aircraft/{ac}/flights").get_data(as_text=True)
    assert f"/logbook-photos/new?aircraft_id={ac}" in html
    form = client.get(f"/logbook-photos/new?aircraft_id={ac}").get_data(as_text=True)
    assert f'value="{ac}" selected' in form


def test_pending_updates_are_linked_from_both_logbooks(app, client):
    uid, _tid, ac = _world(app)
    _login(client, uid)
    pages = (f"/aircraft/{ac}/flights", "/pilot/logbook")
    for page in pages:
        assert "pending-photo-updates" not in client.get(page).get_data(as_text=True)
    client.post(
        "/logbook-photos/new",
        data={"aircraft_id": ac, "airframe_left": _photo()},
        content_type="multipart/form-data",
    )
    for page in pages:
        html = client.get(page).get_data(as_text=True)
        assert "One pending photo update" in html and 'href="/logbook-photos/"' in html


def test_no_pending_count_without_a_hangar(app):
    from logbook_photos.routes import (  # pyright: ignore[reportMissingImports]
        pending_photo_updates,
    )

    with app.test_request_context():
        assert pending_photo_updates() == 0
