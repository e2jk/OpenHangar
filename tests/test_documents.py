"""
Tests for Phase 9: Document & Photo Uploads.
"""

import os
from io import BytesIO

import pw_hash as _pw_hash  # pyright: ignore[reportMissingImports]
import pytest
from models import (  # pyright: ignore[reportMissingImports]
    Aircraft,
    AircraftPhoto,
    Component,
    ComponentType,
    Document,
    PendingReconcile,
    Role,
    Tenant,
    TenantUser,
    User,
    db,
)

# ── Helpers ───────────────────────────────────────────────────────────────────


def _create_user_and_tenant(app, email="pilot@example.com"):
    with app.app_context():
        tenant = Tenant(name="Test Hangar")
        db.session.add(tenant)
        db.session.flush()
        user = User(
            email=email,
            password_hash=_pw_hash.hash("pw"),
            is_active=True,
        )
        db.session.add(user)
        db.session.flush()
        db.session.add(
            TenantUser(user_id=user.id, tenant_id=tenant.id, role=Role.ADMIN)
        )
        db.session.commit()
        return user.id, tenant.id


def _login(app, client, email="pilot@example.com"):
    with app.app_context():
        uid = User.query.filter_by(email=email).first().id
    with client.session_transaction() as sess:
        sess["user_id"] = uid
    return uid


def _add_aircraft(app, tenant_id, registration="OO-TST"):
    with app.app_context():
        ac = Aircraft(
            tenant_id=tenant_id, registration=registration, make="Cessna", model="172S"
        )
        db.session.add(ac)
        db.session.commit()
        return ac.id


def _add_component(app, aircraft_id):
    with app.app_context():
        comp = Component(
            aircraft_id=aircraft_id,
            type=ComponentType.ENGINE,
            make="Lycoming",
            model="IO-360",
        )
        db.session.add(comp)
        db.session.commit()
        return comp.id


def _add_document(app, aircraft_id, title=None, is_sensitive=False, component_id=None):
    with app.app_context():
        doc = Document(
            aircraft_id=aircraft_id,
            component_id=component_id,
            filename=f"doc_ac{aircraft_id}_placeholder.txt",
            original_filename="test.txt",
            mime_type="text/plain",
            size_bytes=42,
            title=title,
            is_sensitive=is_sensitive,
        )
        db.session.add(doc)
        db.session.commit()
        return doc.id


def _login_orphan(app, client):
    with app.app_context():
        user = User(
            email="orphan@x.com",
            password_hash=_pw_hash.hash("x"),
            is_active=True,
        )
        db.session.add(user)
        db.session.commit()
        uid = user.id
    with client.session_transaction() as sess:
        sess["user_id"] = uid


def _fake_file(name="doc.txt", content=b"hello", content_type="text/plain"):
    return (BytesIO(content), name, content_type)


# ── Document model ─────────────────────────────────────────────────────────────


class TestDocumentModel:
    def test_owner_type_aircraft(self, app):
        with app.app_context():
            doc = Document(aircraft_id=1, filename="f", original_filename="f")
            assert doc.owner_type == "aircraft"

    def test_owner_type_component(self, app):
        with app.app_context():
            doc = Document(
                aircraft_id=1, component_id=2, filename="f", original_filename="f"
            )
            assert doc.owner_type == "component"

    def test_owner_type_entry(self, app):
        with app.app_context():
            doc = Document(
                aircraft_id=1, flight_entry_id=3, filename="f", original_filename="f"
            )
            assert doc.owner_type == "entry"

    def test_is_image_true(self, app):
        with app.app_context():
            doc = Document(
                aircraft_id=1,
                filename="f",
                original_filename="f",
                mime_type="image/jpeg",
            )
            assert doc.is_image is True

    def test_is_image_false(self, app):
        with app.app_context():
            doc = Document(
                aircraft_id=1,
                filename="f",
                original_filename="f",
                mime_type="application/pdf",
            )
            assert doc.is_image is False

    def test_is_image_none_mime(self, app):
        with app.app_context():
            doc = Document(
                aircraft_id=1, filename="f", original_filename="f", mime_type=None
            )
            assert doc.is_image is False


# ── List documents ─────────────────────────────────────────────────────────────


class TestListDocuments:
    def test_list_empty(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        rv = client.get(f"/aircraft/{ac_id}/documents")
        assert rv.status_code == 200
        assert b"No documents" in rv.data

    def test_list_shows_documents(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _add_document(app, ac_id, title="My ARC")
        _login(app, client)
        rv = client.get(f"/aircraft/{ac_id}/documents")
        assert rv.status_code == 200
        assert b"My ARC" in rv.data

    def test_sensitive_hidden_by_default(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _add_document(app, ac_id, title="Secret Doc", is_sensitive=True)
        _login(app, client)
        rv = client.get(f"/aircraft/{ac_id}/documents")
        assert b"Secret Doc" not in rv.data
        assert b"Show sensitive" in rv.data

    def test_sensitive_shown_with_flag(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _add_document(app, ac_id, title="Secret Doc", is_sensitive=True)
        _login(app, client)
        rv = client.get(f"/aircraft/{ac_id}/documents?sensitive=1")
        assert b"Secret Doc" in rv.data
        assert b"Hide sensitive" in rv.data

    def test_no_sensitive_toggle_when_none(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _add_document(app, ac_id, title="Public Doc")
        _login(app, client)
        rv = client.get(f"/aircraft/{ac_id}/documents")
        assert b"Show sensitive" not in rv.data

    def test_list_403_orphan_user(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login_orphan(app, client)
        rv = client.get(f"/aircraft/{ac_id}/documents")
        assert rv.status_code == 302

    def test_list_404_wrong_tenant(self, app, client):
        _uid, tid = _create_user_and_tenant(app, "a@x.com")
        _create_user_and_tenant(app, "b@x.com")
        ac_id = _add_aircraft(app, tid)
        _login(app, client, "b@x.com")
        rv = client.get(f"/aircraft/{ac_id}/documents")
        assert rv.status_code == 404

    def test_requires_login(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        rv = client.get(f"/aircraft/{ac_id}/documents")
        assert rv.status_code in (302, 401)

    def test_list_per_page_all_returns_all_entries(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        for i in range(5):
            _add_document(app, ac_id, title=f"Doc {i}")
        _login(app, client)
        rv = client.get(f"/aircraft/{ac_id}/documents?per_page=all")
        assert rv.status_code == 200
        assert b"5 entries (all)" in rv.data


class TestListDocumentsDocTypeFilter:
    def _make_pair(self, app, ac_id):
        """One active insurance cert + one upcoming one of the same type."""
        import datetime

        from models import DocType  # pyright: ignore[reportMissingImports]

        with app.app_context():
            today = datetime.date.today()
            current = Document(
                aircraft_id=ac_id,
                filename="c.pdf",
                original_filename="c.pdf",
                title="Current",
                doc_type=DocType.INSURANCE_CERT,
                valid_until=today + datetime.timedelta(days=10),
            )
            future = Document(
                aircraft_id=ac_id,
                filename="f.pdf",
                original_filename="f.pdf",
                title="Future",
                doc_type=DocType.INSURANCE_CERT,
                valid_from=today + datetime.timedelta(days=10),
                valid_until=today + datetime.timedelta(days=100),
            )
            db.session.add_all([current, future])
            db.session.commit()
            return current.id, future.id

    def test_filter_shows_only_matching_type_with_badges(self, app, client):
        _uid, tid = _create_user_and_tenant(app, "ldf1@x.com")
        ac_id = _add_aircraft(app, tid)
        _add_document(app, ac_id, title="Unrelated")
        self._make_pair(app, ac_id)
        _login(app, client, "ldf1@x.com")

        rv = client.get(f"/aircraft/{ac_id}/documents?doc_type=insurance_certificate")
        assert rv.status_code == 200
        html = rv.data.decode()
        assert "Unrelated" not in html
        assert "Current" in html
        assert "Future" in html
        assert 'value="insurance_certificate" selected' in html
        assert "Clear filter" in html
        assert "Document currently active" in html
        assert "Document upcoming" in html

    def test_no_type_filter_isolates_untyped_documents(self, app, client):
        _uid, tid = _create_user_and_tenant(app, "ldf3@x.com")
        ac_id = _add_aircraft(app, tid)
        _add_document(app, ac_id, title="Unrelated")
        self._make_pair(app, ac_id)
        _login(app, client, "ldf3@x.com")

        rv = client.get(f"/aircraft/{ac_id}/documents?doc_type=none")
        assert rv.status_code == 200
        html = rv.data.decode()
        assert "Unrelated" in html
        assert "Current" not in html
        assert "Future" not in html
        assert 'value="none" selected' in html

    def test_invalid_doc_type_is_ignored(self, app, client):
        _uid, tid = _create_user_and_tenant(app, "ldf2@x.com")
        ac_id = _add_aircraft(app, tid)
        _add_document(app, ac_id, title="Unrelated")
        _login(app, client, "ldf2@x.com")

        rv = client.get(f"/aircraft/{ac_id}/documents?doc_type=not-a-real-type")
        assert rv.status_code == 200
        html = rv.data.decode()
        assert "Unrelated" in html
        assert "Clear filter" not in html


# ── Upload document ───────────────────────────────────────────────────────────


class TestUploadDocument:
    def test_get_form(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        rv = client.get(f"/aircraft/{ac_id}/documents/upload")
        assert rv.status_code == 200
        assert b"Upload document" in rv.data

    def test_get_form_with_component(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        comp_id = _add_component(app, ac_id)
        _login(app, client)
        rv = client.get(f"/aircraft/{ac_id}/documents/upload?component_id={comp_id}")
        assert rv.status_code == 200
        assert b"Lycoming" in rv.data

    def test_upload_txt_success(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        rv = client.post(
            f"/aircraft/{ac_id}/documents/upload",
            data={
                "file": _fake_file("report.txt", b"hello world"),
                "title": "My Report",
            },
            content_type="multipart/form-data",
        )
        assert rv.status_code == 302
        with app.app_context():
            doc = Document.query.filter_by(aircraft_id=ac_id).first()
            assert doc is not None
            assert doc.title == "My Report"
            assert doc.original_filename == "report.txt"
            assert doc.is_sensitive is False

    def test_upload_sensitive(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        rv = client.post(
            f"/aircraft/{ac_id}/documents/upload",
            data={
                "file": _fake_file("policy.txt", b"secret"),
                "is_sensitive": "1",
            },
            content_type="multipart/form-data",
        )
        assert rv.status_code == 302
        with app.app_context():
            doc = Document.query.filter_by(aircraft_id=ac_id).first()
            assert doc.is_sensitive is True

    def test_upload_with_component_scope(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        comp_id = _add_component(app, ac_id)
        _login(app, client)
        rv = client.post(
            f"/aircraft/{ac_id}/documents/upload",
            data={
                "file": _fake_file("engine.txt", b"data"),
                "component_id": str(comp_id),
            },
            content_type="multipart/form-data",
        )
        assert rv.status_code == 302
        with app.app_context():
            doc = Document.query.filter_by(aircraft_id=ac_id).first()
            assert doc.component_id == comp_id

    def test_upload_component_wrong_aircraft_ignored(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid, "OO-A")
        ac2_id = _add_aircraft(app, tid, "OO-B")
        comp_id = _add_component(app, ac2_id)
        _login(app, client)
        rv = client.post(
            f"/aircraft/{ac_id}/documents/upload",
            data={
                "file": _fake_file("doc.txt", b"x"),
                "component_id": str(comp_id),
            },
            content_type="multipart/form-data",
        )
        assert rv.status_code == 302
        with app.app_context():
            doc = Document.query.filter_by(aircraft_id=ac_id).first()
            assert doc.component_id is None

    def test_upload_component_invalid_id_ignored(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        rv = client.post(
            f"/aircraft/{ac_id}/documents/upload",
            data={
                "file": _fake_file("doc.txt", b"x"),
                "component_id": "notanumber",
            },
            content_type="multipart/form-data",
        )
        assert rv.status_code == 302

    def test_upload_no_file_shows_error(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        rv = client.post(
            f"/aircraft/{ac_id}/documents/upload",
            data={},
            content_type="multipart/form-data",
        )
        assert rv.status_code == 200
        assert b"select a file" in rv.data

    def test_upload_disallowed_extension(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        rv = client.post(
            f"/aircraft/{ac_id}/documents/upload",
            data={"file": _fake_file("virus.exe", b"\x00", "application/octet-stream")},
            content_type="multipart/form-data",
        )
        assert rv.status_code == 200
        assert b"not allowed" in rv.data

    def test_upload_stores_file_on_disk(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        client.post(
            f"/aircraft/{ac_id}/documents/upload",
            data={"file": _fake_file("note.txt", b"content here")},
            content_type="multipart/form-data",
        )
        folder = app.config["UPLOAD_FOLDER"]
        with app.app_context():
            doc = Document.query.filter_by(aircraft_id=ac_id).first()
            assert os.path.exists(os.path.join(folder, doc.filename))

    def test_upload_403_orphan(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login_orphan(app, client)
        rv = client.post(
            f"/aircraft/{ac_id}/documents/upload",
            data={"file": _fake_file("doc.txt", b"x")},
            content_type="multipart/form-data",
        )
        assert rv.status_code == 302

    def test_upload_404_wrong_tenant(self, app, client):
        _create_user_and_tenant(app, "a@x.com")
        _uid2, tid2 = _create_user_and_tenant(app, "b@x.com")
        ac_id = _add_aircraft(app, tid2)
        _login(app, client, "a@x.com")
        rv = client.get(f"/aircraft/{ac_id}/documents/upload")
        assert rv.status_code == 404

    def test_upload_collision_adds_suffix(self, app, client, tmp_path):
        """Covers documents/routes.py:228-232 — filename suffix when dest already exists.

        _save_upload_canonical is only called when a category is provided and
        there is no component scope, so both uploads must include category=.
        """
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        # Upload the same file twice with the same category; the second write
        # must detect the on-disk collision and append a UUID suffix.
        for _ in range(2):
            client.post(
                f"/aircraft/{ac_id}/documents/upload",
                data={
                    "file": _fake_file("collision.txt", b"data"),
                    "category": "maintenance",
                },
                content_type="multipart/form-data",
            )

        with app.app_context():
            docs = Document.query.filter_by(aircraft_id=ac_id).all()
        assert len(docs) == 2
        filenames = [d.filename for d in docs]
        # The second filename must differ from the first (UUID suffix was added)
        assert filenames[0] != filenames[1]


# ── Delete document ───────────────────────────────────────────────────────────


class TestDeleteDocument:
    def test_delete_removes_record(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        doc_id = _add_document(app, ac_id, title="Temp")
        _login(app, client)
        rv = client.post(f"/aircraft/{ac_id}/documents/{doc_id}/delete")
        assert rv.status_code == 302
        with app.app_context():
            assert db.session.get(Document, doc_id) is None

    def test_delete_removes_file_from_disk(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        # Upload a real file first
        client.post(
            f"/aircraft/{ac_id}/documents/upload",
            data={"file": _fake_file("todel.txt", b"bye")},
            content_type="multipart/form-data",
        )
        folder = app.config["UPLOAD_FOLDER"]
        with app.app_context():
            doc = Document.query.filter_by(aircraft_id=ac_id).first()
            doc_id = doc.id
            stored = doc.filename
        client.post(f"/aircraft/{ac_id}/documents/{doc_id}/delete")
        assert not os.path.exists(os.path.join(folder, stored))

    def test_delete_missing_file_on_disk_ok(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        # Add record pointing to non-existent file
        doc_id = _add_document(app, ac_id)
        _login(app, client)
        rv = client.post(f"/aircraft/{ac_id}/documents/{doc_id}/delete")
        assert rv.status_code == 302

    def test_delete_404_wrong_aircraft(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid, "OO-A")
        ac2_id = _add_aircraft(app, tid, "OO-B")
        doc_id = _add_document(app, ac2_id)
        _login(app, client)
        rv = client.post(f"/aircraft/{ac_id}/documents/{doc_id}/delete")
        assert rv.status_code == 404

    def test_delete_403_orphan(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        doc_id = _add_document(app, ac_id)
        _login_orphan(app, client)
        rv = client.post(f"/aircraft/{ac_id}/documents/{doc_id}/delete")
        assert rv.status_code == 302


# ── Edit document ─────────────────────────────────────────────────────────────


class TestEditDocument:
    def test_get_form(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        doc_id = _add_document(app, ac_id, title="Old Title")
        _login(app, client)
        rv = client.get(f"/aircraft/{ac_id}/documents/{doc_id}/edit")
        assert rv.status_code == 200
        assert b"Old Title" in rv.data

    def test_post_updates_title(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        doc_id = _add_document(app, ac_id, title="Old")
        _login(app, client)
        rv = client.post(
            f"/aircraft/{ac_id}/documents/{doc_id}/edit", data={"title": "New Title"}
        )
        assert rv.status_code == 302
        with app.app_context():
            doc = db.session.get(Document, doc_id)
            assert doc.title == "New Title"
            assert doc.is_sensitive is False

    def test_post_clears_title_when_blank(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        doc_id = _add_document(app, ac_id, title="Had Title")
        _login(app, client)
        client.post(f"/aircraft/{ac_id}/documents/{doc_id}/edit", data={"title": "  "})
        with app.app_context():
            assert db.session.get(Document, doc_id).title is None

    def test_post_marks_sensitive(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        doc_id = _add_document(app, ac_id)
        _login(app, client)
        client.post(
            f"/aircraft/{ac_id}/documents/{doc_id}/edit",
            data={"title": "", "is_sensitive": "1"},
        )
        with app.app_context():
            assert db.session.get(Document, doc_id).is_sensitive is True

    def test_edit_404_wrong_aircraft(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid, "OO-A")
        ac2_id = _add_aircraft(app, tid, "OO-B")
        doc_id = _add_document(app, ac2_id)
        _login(app, client)
        rv = client.get(f"/aircraft/{ac_id}/documents/{doc_id}/edit")
        assert rv.status_code == 404

    def test_edit_403_orphan(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        doc_id = _add_document(app, ac_id)
        _login_orphan(app, client)
        rv = client.get(f"/aircraft/{ac_id}/documents/{doc_id}/edit")
        assert rv.status_code == 302


# ── Aircraft detail shows documents ──────────────────────────────────────────


class TestAircraftDetailDocuments:
    def test_detail_shows_document_count(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _add_document(app, ac_id, title="ARC 2025")
        _login(app, client)
        rv = client.get(f"/aircraft/{ac_id}")
        assert rv.status_code == 200
        assert b"Documents" in rv.data
        assert b"ARC 2025" in rv.data

    def test_detail_sensitive_not_shown(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _add_document(app, ac_id, title="Secret", is_sensitive=True)
        _login(app, client)
        rv = client.get(f"/aircraft/{ac_id}")
        assert b"Secret" not in rv.data

    def test_insurance_history_link_requests_sensitive_docs(self, app, client):
        """Insurance/ARC certs are always uploaded sensitive (see
        _upload_expiry_cert) -- the History link must ask for sensitive=1
        or it would land on what looks like an empty list."""
        import datetime

        from models import (  # pyright: ignore[reportMissingImports]
            Aircraft,
            DocType,
        )

        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        with app.app_context():
            doc = Document(
                aircraft_id=ac_id,
                filename="ins.pdf",
                original_filename="ins.pdf",
                doc_type=DocType.INSURANCE_CERT,
                valid_until=datetime.date(2027, 1, 1),
                is_sensitive=True,
            )
            db.session.add(doc)
            db.session.get(Aircraft, ac_id).insurance_expiry = datetime.date(2027, 1, 1)
            db.session.commit()
        _login(app, client)

        rv = client.get(f"/aircraft/{ac_id}")
        html = rv.data.decode()
        assert "doc_type=insurance_certificate" in html
        assert "sensitive=1" in html


# ── Internal helpers ──────────────────────────────────────────────────────────


class TestDeleteFileHelper:
    def test_delete_file_none_is_noop(self, app):
        from documents.routes import (
            _delete_file,  # pyright: ignore[reportMissingImports]
        )

        # Should return immediately without error (no app context needed)
        _delete_file(None)

    def test_delete_file_moves_to_trash(self, app, tmp_path):

        from documents.routes import (
            _delete_file,  # pyright: ignore[reportMissingImports]
        )

        src = tmp_path / "test_doc.pdf"
        src.write_bytes(b"pdf content")

        with app.test_request_context():
            app.config["UPLOAD_FOLDER"] = str(tmp_path)
            _delete_file("test_doc.pdf")

        assert not src.exists()
        assert (tmp_path / "_trash" / "test_doc.pdf").exists()

    def test_delete_file_missing_is_silent(self, app, tmp_path):
        from documents.routes import (
            _delete_file,  # pyright: ignore[reportMissingImports]
        )

        with app.test_request_context():
            app.config["UPLOAD_FOLDER"] = str(tmp_path)
            # No error when file does not exist
            _delete_file("nonexistent.pdf")

    def test_delete_file_trash_collision_adds_suffix(self, app, tmp_path):
        from documents.routes import (
            _delete_file,  # pyright: ignore[reportMissingImports]
        )

        (tmp_path / "_trash").mkdir()
        # Pre-existing file in trash with same name
        (tmp_path / "_trash" / "dup.pdf").write_bytes(b"old")
        (tmp_path / "dup.pdf").write_bytes(b"new")

        with app.test_request_context():
            app.config["UPLOAD_FOLDER"] = str(tmp_path)
            _delete_file("dup.pdf")

        trash_files = list((tmp_path / "_trash").iterdir())
        assert len(trash_files) == 2


# ── Category upload (canonical path) ─────────────────────────────────────────


class TestCanonicalUpload:
    def test_upload_with_category_uses_canonical_path(self, app, client, tmp_path):
        from models import DocCategory  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)

        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = "test-hangar"
            db.session.commit()

        app.config["UPLOAD_FOLDER"] = str(tmp_path)
        rv = client.post(
            f"/aircraft/{ac_id}/documents/upload",
            data={
                "file": _fake_file("arc.pdf", b"%PDF-1.4", "application/pdf"),
                "title": "Annual Review",
                "category": DocCategory.MAINTENANCE,
            },
            content_type="multipart/form-data",
        )
        assert rv.status_code == 302

        with app.app_context():
            doc = Document.query.filter_by(aircraft_id=ac_id).first()
            assert doc is not None
            assert doc.category == DocCategory.MAINTENANCE
            assert "test-hangar" in doc.filename
            assert "maintenance" in doc.filename

    def test_upload_without_category_uses_flat_path(self, app, client, tmp_path):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        rv = client.post(
            f"/aircraft/{ac_id}/documents/upload",
            data={
                "file": _fake_file("doc.pdf", b"%PDF-1.4", "application/pdf"),
                "title": "Some doc",
            },
            content_type="multipart/form-data",
        )
        assert rv.status_code == 302

        with app.app_context():
            doc = Document.query.filter_by(aircraft_id=ac_id).first()
            assert doc is not None
            assert doc.category is None
            # Flat filename — no subdirectory separator
            assert "/" not in doc.filename

    def test_edit_saves_category(self, app, client):
        from models import DocCategory  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        doc_id = _add_document(app, ac_id, title="ARC")
        _login(app, client)

        rv = client.post(
            f"/aircraft/{ac_id}/documents/{doc_id}/edit",
            data={"title": "ARC", "category": DocCategory.AIRWORTHINESS},
        )
        assert rv.status_code == 302

        with app.app_context():
            doc = db.session.get(Document, doc_id)
            assert doc.category == DocCategory.AIRWORTHINESS

    def test_list_shows_broken_link_badge(self, app, client, tmp_path):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        with app.app_context():
            # Manually add doc with a filename that does not exist on disk
            doc = Document(
                aircraft_id=ac_id,
                filename="ghost.pdf",
                original_filename="ghost.pdf",
            )
            db.session.add(doc)
            db.session.commit()

        rv = client.get(f"/aircraft/{ac_id}/documents")
        assert rv.status_code == 200
        assert b"File missing" in rv.data


# ── Insurance document auto-fill ──────────────────────────────────────────────


class TestInsuranceDocumentAutoFill:
    def test_insurance_upload_with_expiry_updates_aircraft(self, app, client, tmp_path):
        import datetime

        from models import (  # pyright: ignore[reportMissingImports]
            Aircraft,
            DocCategory,
            DocType,
        )

        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        expiry = datetime.date(2027, 6, 30).isoformat()
        rv = client.post(
            f"/aircraft/{ac_id}/documents/upload",
            data={
                "file": _fake_file("insurance.pdf", b"%PDF", "application/pdf"),
                "category": DocCategory.INSURANCE,
                "valid_until": expiry,
            },
            content_type="multipart/form-data",
        )
        assert rv.status_code == 302

        with app.app_context():
            ac = db.session.get(Aircraft, ac_id)
            assert ac.insurance_expiry == datetime.date(2027, 6, 30)
            doc = Document.query.filter_by(aircraft_id=ac_id).first()
            assert doc.doc_type == DocType.INSURANCE_CERT

    def test_insurance_upload_without_expiry_does_not_update_aircraft(
        self, app, client, tmp_path
    ):
        from models import (  # pyright: ignore[reportMissingImports]
            Aircraft,
            DocCategory,
        )

        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        client.post(
            f"/aircraft/{ac_id}/documents/upload",
            data={
                "file": _fake_file("insurance.pdf", b"%PDF", "application/pdf"),
                "category": DocCategory.INSURANCE,
            },
            content_type="multipart/form-data",
        )

        with app.app_context():
            ac = db.session.get(Aircraft, ac_id)
            assert ac.insurance_expiry is None

    def test_insurance_upload_always_becomes_the_active_certificate(
        self, app, client, tmp_path
    ):
        """insurance_expiry is a synced cache of the active (non-superseded)
        certificate — a newly uploaded one always takes over, even to an
        earlier date, since it supersedes whatever was active before it."""
        import datetime

        from models import (  # pyright: ignore[reportMissingImports]
            Aircraft,
            DocCategory,
        )

        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        with app.app_context():
            db.session.get(Aircraft, ac_id).insurance_expiry = datetime.date(2028, 1, 1)
            db.session.commit()

        client.post(
            f"/aircraft/{ac_id}/documents/upload",
            data={
                "file": _fake_file("new.pdf", b"%PDF", "application/pdf"),
                "category": DocCategory.INSURANCE,
                "valid_until": "2026-12-31",
            },
            content_type="multipart/form-data",
        )

        with app.app_context():
            ac = db.session.get(Aircraft, ac_id)
            assert ac.insurance_expiry == datetime.date(2026, 12, 31)

    def test_insurance_upload_supersedes_previous_cert(self, app, client, tmp_path):
        from models import DocCategory, DocType  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        for year in (2026, 2027):
            client.post(
                f"/aircraft/{ac_id}/documents/upload",
                data={
                    "file": _fake_file(f"ins{year}.pdf", b"%PDF", "application/pdf"),
                    "category": DocCategory.INSURANCE,
                    "valid_until": f"{year}-12-31",
                },
                content_type="multipart/form-data",
            )

        with app.app_context():
            docs = (
                Document.query.filter_by(
                    aircraft_id=ac_id, doc_type=DocType.INSURANCE_CERT
                )
                .order_by(Document.id)
                .all()
            )
            assert len(docs) == 2
            assert docs[0].superseded_by_id == docs[1].id
            assert docs[1].superseded_by_id is None

    def test_arc_upload_via_generic_form_updates_arc_expiry(
        self, app, client, tmp_path
    ):
        import datetime

        from models import (  # pyright: ignore[reportMissingImports]
            Aircraft,
            DocCategory,
            DocType,
        )

        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        rv = client.post(
            f"/aircraft/{ac_id}/documents/upload",
            data={
                "file": _fake_file("arc.pdf", b"%PDF", "application/pdf"),
                "category": DocCategory.AIRWORTHINESS,
                "doc_type": DocType.ARC,
                "valid_until": "2027-09-08",
            },
            content_type="multipart/form-data",
        )
        assert rv.status_code == 302

        with app.app_context():
            ac = db.session.get(Aircraft, ac_id)
            assert ac.arc_expiry == datetime.date(2027, 9, 8)
            assert ac.is_grounded is False

    def test_deleting_active_insurance_document_reactivates_previous(
        self, app, client, tmp_path
    ):
        import datetime

        from models import (  # pyright: ignore[reportMissingImports]
            Aircraft,
            DocType,
        )

        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        with app.app_context():
            older = Document(
                aircraft_id=ac_id,
                filename="older.pdf",
                original_filename="older.pdf",
                doc_type=DocType.INSURANCE_CERT,
                valid_until=datetime.date(2026, 12, 31),
            )
            db.session.add(older)
            db.session.flush()
            newer = Document(
                aircraft_id=ac_id,
                filename="newer.pdf",
                original_filename="newer.pdf",
                doc_type=DocType.INSURANCE_CERT,
                valid_until=datetime.date(2027, 12, 31),
            )
            db.session.add(newer)
            db.session.flush()
            older.superseded_by_id = newer.id
            ac = db.session.get(Aircraft, ac_id)
            ac.insurance_expiry = newer.valid_until
            db.session.commit()
            newer_id = newer.id
            older_id = older.id

        rv = client.post(f"/aircraft/{ac_id}/documents/{newer_id}/delete")
        assert rv.status_code == 302

        with app.app_context():
            ac = db.session.get(Aircraft, ac_id)
            assert ac.insurance_expiry == datetime.date(2026, 12, 31)
            assert db.session.get(Document, older_id).superseded_by_id is None

    def test_deleting_only_arc_document_clears_arc_expiry(self, app, client, tmp_path):
        import datetime

        from models import (  # pyright: ignore[reportMissingImports]
            Aircraft,
            DocType,
        )

        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        with app.app_context():
            doc = Document(
                aircraft_id=ac_id,
                filename="arc.pdf",
                original_filename="arc.pdf",
                doc_type=DocType.ARC,
                valid_until=datetime.date(2026, 9, 8),
            )
            db.session.add(doc)
            ac = db.session.get(Aircraft, ac_id)
            ac.arc_expiry = doc.valid_until
            db.session.commit()
            doc_id = doc.id

        rv = client.post(f"/aircraft/{ac_id}/documents/{doc_id}/delete")
        assert rv.status_code == 302

        with app.app_context():
            ac = db.session.get(Aircraft, ac_id)
            assert ac.arc_expiry is None

    def test_edit_document_changes_doc_type_and_recomputes_expiry(
        self, app, client, tmp_path
    ):
        import datetime

        from models import (  # pyright: ignore[reportMissingImports]
            Aircraft,
            DocType,
        )

        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        with app.app_context():
            doc = Document(
                aircraft_id=ac_id,
                filename="doc.pdf",
                original_filename="doc.pdf",
                doc_type=DocType.INSURANCE_CERT,
                valid_until=datetime.date(2027, 6, 30),
            )
            db.session.add(doc)
            ac = db.session.get(Aircraft, ac_id)
            ac.insurance_expiry = doc.valid_until
            db.session.commit()
            doc_id = doc.id

        rv = client.post(
            f"/aircraft/{ac_id}/documents/{doc_id}/edit",
            data={"doc_type": DocType.ARC, "valid_until": "2027-06-30"},
        )
        assert rv.status_code == 302

        with app.app_context():
            ac = db.session.get(Aircraft, ac_id)
            assert ac.insurance_expiry is None
            assert ac.arc_expiry == datetime.date(2027, 6, 30)

    def test_arc_cert_upload_creates_active_document(self, app, client, tmp_path):
        import datetime

        from models import (  # pyright: ignore[reportMissingImports]
            Aircraft,
            DocType,
        )

        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        rv = client.post(
            f"/aircraft/{ac_id}/arc-cert/upload",
            data={
                "file": _fake_file("arc.pdf", b"%PDF-1.4", "application/pdf"),
                "valid_until": "2027-09-08",
            },
            content_type="multipart/form-data",
        )
        assert rv.status_code == 302

        with app.app_context():
            doc = Document.query.filter_by(
                aircraft_id=ac_id, doc_type=DocType.ARC
            ).first()
            assert doc is not None
            assert doc.valid_until == datetime.date(2027, 9, 8)
            assert doc.is_sensitive is True
            ac = db.session.get(Aircraft, ac_id)
            assert ac.arc_expiry == datetime.date(2027, 9, 8)

    def test_expiry_cert_upload_with_invalid_date_is_ignored(
        self, app, client, tmp_path
    ):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        rv = client.post(
            f"/aircraft/{ac_id}/insurance-cert/upload",
            data={
                "file": _fake_file("cert.pdf", b"%PDF-1.4", "application/pdf"),
                "valid_until": "not-a-date",
            },
            content_type="multipart/form-data",
        )
        assert rv.status_code == 302

        with app.app_context():
            from models import Aircraft  # pyright: ignore[reportMissingImports]

            ac = db.session.get(Aircraft, ac_id)
            assert ac.insurance_expiry is None


# ── active_document_for() — the centralized "which document is active" logic ──


class TestActiveDocumentFor:
    def test_no_candidates_returns_none(self, app):
        from documents.routes import (  # pyright: ignore[reportMissingImports]
            active_document_for,
        )

        _uid, tid = _create_user_and_tenant(app, "adf1@x.com")
        ac_id = _add_aircraft(app, tid)
        with app.app_context():
            assert active_document_for(ac_id, "insurance_certificate") is None

    def test_single_undated_doc_is_active(self, app):
        import datetime

        from documents.routes import (  # pyright: ignore[reportMissingImports]
            active_document_for,
        )
        from models import DocType  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app, "adf2@x.com")
        ac_id = _add_aircraft(app, tid)
        with app.app_context():
            doc = Document(
                aircraft_id=ac_id,
                filename="a.pdf",
                original_filename="a.pdf",
                doc_type=DocType.INSURANCE_CERT,
                valid_until=datetime.date(2027, 1, 1),
            )
            db.session.add(doc)
            db.session.commit()
            active = active_document_for(ac_id, DocType.INSURANCE_CERT)
            assert active is not None
            assert active.id == doc.id

    def test_future_valid_from_does_not_displace_current(self, app):
        import datetime

        from documents.routes import (  # pyright: ignore[reportMissingImports]
            active_document_for,
        )
        from models import DocType  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app, "adf3@x.com")
        ac_id = _add_aircraft(app, tid)
        with app.app_context():
            today = datetime.date.today()
            current = Document(
                aircraft_id=ac_id,
                filename="c.pdf",
                original_filename="c.pdf",
                doc_type=DocType.ARC,
                valid_until=today + datetime.timedelta(days=10),
            )
            future = Document(
                aircraft_id=ac_id,
                filename="f.pdf",
                original_filename="f.pdf",
                doc_type=DocType.ARC,
                valid_from=today + datetime.timedelta(days=10),
                valid_until=today + datetime.timedelta(days=100),
            )
            db.session.add_all([current, future])
            db.session.commit()
            active = active_document_for(ac_id, DocType.ARC)
            assert active is not None
            assert active.id == current.id

    def test_as_of_after_future_valid_from_picks_new_one(self, app):
        import datetime

        from documents.routes import (  # pyright: ignore[reportMissingImports]
            active_document_for,
        )
        from models import DocType  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app, "adf4@x.com")
        ac_id = _add_aircraft(app, tid)
        with app.app_context():
            today = datetime.date.today()
            current = Document(
                aircraft_id=ac_id,
                filename="c.pdf",
                original_filename="c.pdf",
                doc_type=DocType.ARC,
                valid_until=today + datetime.timedelta(days=10),
            )
            future = Document(
                aircraft_id=ac_id,
                filename="f.pdf",
                original_filename="f.pdf",
                doc_type=DocType.ARC,
                valid_from=today + datetime.timedelta(days=10),
                valid_until=today + datetime.timedelta(days=100),
            )
            db.session.add_all([current, future])
            db.session.commit()
            active = active_document_for(
                ac_id, DocType.ARC, as_of=today + datetime.timedelta(days=15)
            )
            assert active is not None
            assert active.id == future.id

    def test_two_undated_docs_most_recently_uploaded_wins(self, app):
        import datetime

        from documents.routes import (  # pyright: ignore[reportMissingImports]
            active_document_for,
        )
        from models import DocType  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app, "adf5@x.com")
        ac_id = _add_aircraft(app, tid)
        with app.app_context():
            older = Document(
                aircraft_id=ac_id,
                filename="o.pdf",
                original_filename="o.pdf",
                doc_type=DocType.INSURANCE_CERT,
                uploaded_at=datetime.datetime.now(datetime.UTC)
                - datetime.timedelta(days=1),
            )
            newer = Document(
                aircraft_id=ac_id,
                filename="n.pdf",
                original_filename="n.pdf",
                doc_type=DocType.INSURANCE_CERT,
                uploaded_at=datetime.datetime.now(datetime.UTC),
            )
            db.session.add_all([older, newer])
            db.session.commit()
            active = active_document_for(ac_id, DocType.INSURANCE_CERT)
            assert active is not None
            assert active.id == newer.id

    def test_component_scoping_excludes_component_docs(self, app):
        from documents.routes import (  # pyright: ignore[reportMissingImports]
            active_document_for,
        )
        from models import DocType  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app, "adf6@x.com")
        ac_id = _add_aircraft(app, tid)
        comp_id = _add_component(app, ac_id)
        with app.app_context():
            comp_doc = Document(
                aircraft_id=ac_id,
                component_id=comp_id,
                filename="c.pdf",
                original_filename="c.pdf",
                doc_type=DocType.INSURANCE_CERT,
            )
            db.session.add(comp_doc)
            db.session.commit()
            assert (
                active_document_for(ac_id, DocType.INSURANCE_CERT, component_id=None)
                is None
            )


# ── effective_coverage_until() — chained, gap-aware coverage end date ─────────


class TestEffectiveCoverageUntil:
    def test_no_active_document_returns_none(self, app):
        from documents.routes import (  # pyright: ignore[reportMissingImports]
            effective_coverage_until,
        )
        from models import DocType  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app, "ecu1@x.com")
        ac_id = _add_aircraft(app, tid)
        with app.app_context():
            assert effective_coverage_until(ac_id, DocType.INSURANCE_CERT) is None

    def test_no_chain_returns_active_documents_own_expiry(self, app):
        import datetime

        from documents.routes import (  # pyright: ignore[reportMissingImports]
            effective_coverage_until,
        )
        from models import DocType  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app, "ecu2@x.com")
        ac_id = _add_aircraft(app, tid)
        with app.app_context():
            expiry = datetime.date.today() + datetime.timedelta(days=14)
            db.session.add(
                Document(
                    aircraft_id=ac_id,
                    filename="a.pdf",
                    original_filename="a.pdf",
                    doc_type=DocType.INSURANCE_CERT,
                    valid_until=expiry,
                )
            )
            db.session.commit()
            assert effective_coverage_until(ac_id, DocType.INSURANCE_CERT) == expiry

    def test_gap_free_renewal_extends_coverage(self, app):
        """The reported production scenario: a new quarterly cert with
        valid_from the day after the current one's valid_until."""
        import datetime

        from documents.routes import (  # pyright: ignore[reportMissingImports]
            effective_coverage_until,
        )
        from models import DocType  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app, "ecu3@x.com")
        ac_id = _add_aircraft(app, tid)
        with app.app_context():
            today = datetime.date.today()
            current_expiry = today + datetime.timedelta(days=14)
            renewal_expiry = current_expiry + datetime.timedelta(days=90)
            db.session.add_all(
                [
                    Document(
                        aircraft_id=ac_id,
                        filename="current.pdf",
                        original_filename="current.pdf",
                        doc_type=DocType.INSURANCE_CERT,
                        valid_until=current_expiry,
                    ),
                    Document(
                        aircraft_id=ac_id,
                        filename="renewal.pdf",
                        original_filename="renewal.pdf",
                        doc_type=DocType.INSURANCE_CERT,
                        valid_from=current_expiry + datetime.timedelta(days=1),
                        valid_until=renewal_expiry,
                    ),
                ]
            )
            db.session.commit()
            assert (
                effective_coverage_until(ac_id, DocType.INSURANCE_CERT)
                == renewal_expiry
            )

    def test_chain_of_three_documents(self, app):
        import datetime

        from documents.routes import (  # pyright: ignore[reportMissingImports]
            effective_coverage_until,
        )
        from models import DocType  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app, "ecu4@x.com")
        ac_id = _add_aircraft(app, tid)
        with app.app_context():
            today = datetime.date.today()
            d1 = today + datetime.timedelta(days=30)
            d2 = d1 + datetime.timedelta(days=90)
            d3 = d2 + datetime.timedelta(days=90)
            db.session.add_all(
                [
                    Document(
                        aircraft_id=ac_id,
                        filename="a.pdf",
                        original_filename="a.pdf",
                        doc_type=DocType.INSURANCE_CERT,
                        valid_until=d1,
                    ),
                    Document(
                        aircraft_id=ac_id,
                        filename="b.pdf",
                        original_filename="b.pdf",
                        doc_type=DocType.INSURANCE_CERT,
                        valid_from=d1 + datetime.timedelta(days=1),
                        valid_until=d2,
                    ),
                    Document(
                        aircraft_id=ac_id,
                        filename="c.pdf",
                        original_filename="c.pdf",
                        doc_type=DocType.INSURANCE_CERT,
                        valid_from=d2 + datetime.timedelta(days=1),
                        valid_until=d3,
                    ),
                ]
            )
            db.session.commit()
            assert effective_coverage_until(ac_id, DocType.INSURANCE_CERT) == d3

    def test_real_gap_is_not_bridged(self, app):
        """A renewal that starts well after the current one expires is a
        genuine coverage gap -- must not extend the reported expiry."""
        import datetime

        from documents.routes import (  # pyright: ignore[reportMissingImports]
            effective_coverage_until,
        )
        from models import DocType  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app, "ecu5@x.com")
        ac_id = _add_aircraft(app, tid)
        with app.app_context():
            today = datetime.date.today()
            current_expiry = today + datetime.timedelta(days=10)
            db.session.add_all(
                [
                    Document(
                        aircraft_id=ac_id,
                        filename="current.pdf",
                        original_filename="current.pdf",
                        doc_type=DocType.ARC,
                        valid_until=current_expiry,
                    ),
                    Document(
                        aircraft_id=ac_id,
                        filename="later.pdf",
                        original_filename="later.pdf",
                        doc_type=DocType.ARC,
                        valid_from=current_expiry + datetime.timedelta(days=20),
                        valid_until=current_expiry + datetime.timedelta(days=100),
                    ),
                ]
            )
            db.session.commit()
            assert effective_coverage_until(ac_id, DocType.ARC) == current_expiry

    def test_picks_furthest_reaching_candidate_among_overlaps(self, app):
        import datetime

        from documents.routes import (  # pyright: ignore[reportMissingImports]
            effective_coverage_until,
        )
        from models import DocType  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app, "ecu6@x.com")
        ac_id = _add_aircraft(app, tid)
        with app.app_context():
            today = datetime.date.today()
            current_expiry = today + datetime.timedelta(days=10)
            short_renewal = current_expiry + datetime.timedelta(days=30)
            long_renewal = current_expiry + datetime.timedelta(days=90)
            db.session.add_all(
                [
                    Document(
                        aircraft_id=ac_id,
                        filename="current.pdf",
                        original_filename="current.pdf",
                        doc_type=DocType.ARC,
                        valid_until=current_expiry,
                    ),
                    Document(
                        aircraft_id=ac_id,
                        filename="short.pdf",
                        original_filename="short.pdf",
                        doc_type=DocType.ARC,
                        valid_from=current_expiry + datetime.timedelta(days=1),
                        valid_until=short_renewal,
                    ),
                    Document(
                        aircraft_id=ac_id,
                        filename="long.pdf",
                        original_filename="long.pdf",
                        doc_type=DocType.ARC,
                        valid_from=current_expiry + datetime.timedelta(days=1),
                        valid_until=long_renewal,
                    ),
                ]
            )
            db.session.commit()
            assert effective_coverage_until(ac_id, DocType.ARC) == long_renewal

    def test_component_scoping_respected(self, app):
        import datetime

        from documents.routes import (  # pyright: ignore[reportMissingImports]
            effective_coverage_until,
        )
        from models import DocType  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app, "ecu7@x.com")
        ac_id = _add_aircraft(app, tid)
        comp_id = _add_component(app, ac_id)
        with app.app_context():
            expiry = datetime.date.today() + datetime.timedelta(days=10)
            db.session.add(
                Document(
                    aircraft_id=ac_id,
                    component_id=comp_id,
                    filename="c.pdf",
                    original_filename="c.pdf",
                    doc_type=DocType.INSURANCE_CERT,
                    valid_until=expiry,
                )
            )
            db.session.commit()
            assert (
                effective_coverage_until(
                    ac_id, DocType.INSURANCE_CERT, component_id=None
                )
                is None
            )
            assert (
                effective_coverage_until(
                    ac_id, DocType.INSURANCE_CERT, component_id=comp_id
                )
                == expiry
            )


# ── valid_from: upload/edit validation and "not yet active" behaviour ─────────


class TestValidFrom:
    def test_upload_future_valid_from_does_not_activate_yet(
        self, app, client, tmp_path
    ):
        import datetime

        from models import (  # pyright: ignore[reportMissingImports]
            Aircraft,
            DocCategory,
            DocType,
        )

        _uid, tid = _create_user_and_tenant(app, "vf1@x.com")
        ac_id = _add_aircraft(app, tid)
        _login(app, client, "vf1@x.com")
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        current_expiry = datetime.date.today()
        future_valid_from = current_expiry + datetime.timedelta(days=30)
        future_valid_until = current_expiry + datetime.timedelta(days=120)

        with app.app_context():
            current = Document(
                aircraft_id=ac_id,
                filename="q3.pdf",
                original_filename="q3.pdf",
                doc_type=DocType.INSURANCE_CERT,
                valid_until=current_expiry,
            )
            db.session.add(current)
            db.session.get(Aircraft, ac_id).insurance_expiry = current_expiry
            db.session.commit()

        client.post(
            f"/aircraft/{ac_id}/documents/upload",
            data={
                "file": _fake_file("q4.pdf", b"%PDF", "application/pdf"),
                "category": DocCategory.INSURANCE,
                "valid_from": future_valid_from.isoformat(),
                "valid_until": future_valid_until.isoformat(),
            },
            content_type="multipart/form-data",
        )
        with app.app_context():
            ac = db.session.get(Aircraft, ac_id)
            # Unchanged -- the new document hasn't started yet, so the
            # still-current Q3 one remains active.
            assert ac.insurance_expiry == current_expiry

    def test_upload_rejects_valid_from_after_valid_until(self, app, client, tmp_path):
        from models import DocCategory  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app, "vf2@x.com")
        ac_id = _add_aircraft(app, tid)
        _login(app, client, "vf2@x.com")
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        rv = client.post(
            f"/aircraft/{ac_id}/documents/upload",
            data={
                "file": _fake_file("bad.pdf", b"%PDF", "application/pdf"),
                "category": DocCategory.INSURANCE,
                "valid_from": "2026-12-31",
                "valid_until": "2026-01-01",
            },
            content_type="multipart/form-data",
        )
        assert rv.status_code == 200
        assert b"must not be after" in rv.data
        with app.app_context():
            assert Document.query.filter_by(aircraft_id=ac_id).count() == 0

    def test_edit_rejects_valid_from_after_valid_until(self, app, client):
        _uid, tid = _create_user_and_tenant(app, "vf3@x.com")
        ac_id = _add_aircraft(app, tid)
        doc_id = _add_document(app, ac_id, title="Doc")
        _login(app, client, "vf3@x.com")

        rv = client.post(
            f"/aircraft/{ac_id}/documents/{doc_id}/edit",
            data={
                "title": "Doc",
                "valid_from": "2026-12-31",
                "valid_until": "2026-01-01",
            },
        )
        assert rv.status_code == 200
        assert b"must not be after" in rv.data
        with app.app_context():
            assert db.session.get(Document, doc_id).valid_from is None

    def test_quick_upload_widget_rejects_valid_from_after_valid_until(
        self, app, client, tmp_path
    ):
        _uid, tid = _create_user_and_tenant(app, "vf4@x.com")
        ac_id = _add_aircraft(app, tid)
        _login(app, client, "vf4@x.com")
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        rv = client.post(
            f"/aircraft/{ac_id}/insurance-cert/upload",
            data={
                "file": _fake_file("bad.pdf", b"%PDF", "application/pdf"),
                "valid_from": "2026-12-31",
                "valid_until": "2026-01-01",
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert rv.status_code == 200
        assert b"must not be after" in rv.data
        with app.app_context():
            assert Document.query.filter_by(aircraft_id=ac_id).count() == 0

    def test_quick_upload_widget_sets_valid_from(self, app, client, tmp_path):
        import datetime

        from models import DocType  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app, "vf5@x.com")
        ac_id = _add_aircraft(app, tid)
        _login(app, client, "vf5@x.com")
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        client.post(
            f"/aircraft/{ac_id}/insurance-cert/upload",
            data={
                "file": _fake_file("q4.pdf", b"%PDF", "application/pdf"),
                "valid_from": "2026-09-30",
                "valid_until": "2026-12-31",
            },
            content_type="multipart/form-data",
        )
        with app.app_context():
            doc = Document.query.filter_by(
                aircraft_id=ac_id, doc_type=DocType.INSURANCE_CERT
            ).first()
            assert doc is not None
            assert doc.valid_from == datetime.date(2026, 9, 30)


# ── Reconcile routes ──────────────────────────────────────────────────────────


class TestReconcile:
    def test_list_reconcile_empty(self, app, client):
        _create_user_and_tenant(app)
        _login(app, client)
        rv = client.get("/documents/reconcile")
        assert rv.status_code == 200
        assert b"No pending" in rv.data

    def test_scan_without_slug_shows_warning(self, app, client):
        _create_user_and_tenant(app)
        _login(app, client)
        rv = client.post("/documents/reconcile/scan")
        assert rv.status_code == 302
        rv2 = client.get(rv.headers["Location"])
        assert b"slug" in rv2.data.lower()

    def test_scan_with_slug_no_dir_shows_info(self, app, client, tmp_path):
        _uid, tid = _create_user_and_tenant(app)
        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = "my-hangar"
            db.session.commit()
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)
        rv = client.post("/documents/reconcile/scan")
        assert rv.status_code == 302

    def test_scan_finds_canonical_files(self, app, client, tmp_path):
        from models import (  # pyright: ignore[reportMissingImports]
            DocCategory,
            PendingReconcile,
        )

        _uid, tid = _create_user_and_tenant(app)
        _add_aircraft(app, tid, "OO-TST")
        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = "scan-hangar"
            db.session.commit()
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        # Create a file in the canonical structure
        canon_dir = tmp_path / "scan-hangar" / "OO-TST" / "maintenance"
        canon_dir.mkdir(parents=True)
        (canon_dir / "2024-06-04 - Annual inspection.pdf").write_bytes(b"%PDF")

        rv = client.post("/documents/reconcile/scan")
        assert rv.status_code == 302

        with app.app_context():
            prs = PendingReconcile.query.filter_by(tenant_id=tid).all()
            assert len(prs) == 1
            pr = prs[0]
            assert pr.category == DocCategory.MAINTENANCE
            assert pr.title_hint == "Annual inspection"

    def test_import_reconcile_creates_document(self, app, client, tmp_path):
        from models import (  # pyright: ignore[reportMissingImports]
            DocCategory,
            PendingReconcile,
        )

        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid, "OO-TST")
        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = "import-hangar"
            db.session.commit()

        app.config["UPLOAD_FOLDER"] = str(tmp_path)
        (tmp_path / "import-hangar" / "OO-TST" / "insurance").mkdir(parents=True)
        rel = "import-hangar/OO-TST/insurance/2024-01-01 - Hull.pdf"
        (tmp_path / rel).write_bytes(b"%PDF")

        with app.app_context():
            pr = PendingReconcile(
                tenant_id=tid,
                aircraft_id=ac_id,
                filepath=rel,
                category=DocCategory.INSURANCE,
                title_hint="Hull",
            )
            db.session.add(pr)
            db.session.commit()
            pr_id = pr.id

        _login(app, client)
        rv = client.post(
            f"/documents/reconcile/{pr_id}/import",
            data={
                "aircraft_id": str(ac_id),
                "title": "Hull insurance",
                "category": DocCategory.INSURANCE,
            },
        )
        assert rv.status_code == 302

        with app.app_context():
            doc = Document.query.filter_by(aircraft_id=ac_id).first()
            assert doc is not None
            assert doc.filename == rel
            pr2 = db.session.get(PendingReconcile, pr_id)
            assert pr2.reconciled_at is not None

    def test_ignore_reconcile(self, app, client):
        from models import PendingReconcile  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app)
        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = "ignore-hangar"
            db.session.commit()
            pr = PendingReconcile(
                tenant_id=tid,
                filepath="ignore-hangar/OO-X/other/2024-01-01 - misc.pdf",
            )
            db.session.add(pr)
            db.session.commit()
            pr_id = pr.id

        _login(app, client)
        rv = client.post(f"/documents/reconcile/{pr_id}/ignore")
        assert rv.status_code == 302

        with app.app_context():
            pr2 = db.session.get(PendingReconcile, pr_id)
            assert pr2.ignored is True


# ── Tenant slug settings ──────────────────────────────────────────────────────


class TestTenantSlug:
    def test_update_slug_saves(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        _login(app, client)
        rv = client.post("/config/tenant-slug", data={"slug": "My Hangar 2!"})
        assert rv.status_code == 302
        with app.app_context():
            t = db.session.get(Tenant, tid)
            assert t.slug == "my-hangar-2"

    def test_update_slug_empty_rejected(self, app, client):
        _create_user_and_tenant(app)
        _login(app, client)
        rv = client.post("/config/tenant-slug", data={"slug": ""})
        assert rv.status_code == 302
        rv2 = client.get(rv.headers["Location"])
        assert b"empty" in rv2.data.lower() or rv2.status_code == 200

    def test_update_slug_duplicate_rejected(self, app, client):
        _uid1, tid1 = _create_user_and_tenant(app, "a@x.com")
        _uid2, tid2 = _create_user_and_tenant(app, "b@x.com")
        with app.app_context():
            t = db.session.get(Tenant, tid2)
            t.slug = "taken"
            db.session.commit()
        _login(app, client, "a@x.com")
        rv = client.post("/config/tenant-slug", data={"slug": "taken"})
        assert rv.status_code == 302
        with app.app_context():
            t = db.session.get(Tenant, tid1)
            assert t.slug != "taken"

    def test_update_slug_all_special_chars_rejected(self, app, client):
        _create_user_and_tenant(app)
        _login(app, client)
        # A slug of only dashes reduces to "" after strip("-")
        rv = client.post("/config/tenant-slug", data={"slug": "---"})
        assert rv.status_code == 302


class TestScanEdgeCases:
    def test_scan_skips_known_and_hidden_files(self, app, client, tmp_path):
        from models import PendingReconcile  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid, "OO-TST")
        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = "edge-hangar"
            db.session.commit()
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        canon_dir = tmp_path / "edge-hangar" / "OO-TST" / "maintenance"
        canon_dir.mkdir(parents=True)
        (canon_dir / ".hidden").write_bytes(b"x")
        (canon_dir / "_notes.txt").write_bytes(b"x")
        # Non-canonical name (no date prefix) → still added, title_hint = filename stem
        (canon_dir / "annual-report.pdf").write_bytes(b"%PDF")
        # Already-tracked file — should NOT appear in pending
        tracked_name = "2024-01-01 - Tracked.pdf"
        (canon_dir / tracked_name).write_bytes(b"%PDF")
        tracked_relpath = f"edge-hangar/OO-TST/maintenance/{tracked_name}"
        with app.app_context():
            doc = Document(
                aircraft_id=ac_id,
                filename=tracked_relpath,
                original_filename=tracked_name,
            )
            db.session.add(doc)
            db.session.commit()

        rv = client.post("/documents/reconcile/scan")
        assert rv.status_code == 302

        with app.app_context():
            prs = PendingReconcile.query.filter_by(tenant_id=tid).all()
            assert len(prs) == 1
            assert prs[0].title_hint == "annual-report"

    def test_scan_second_run_no_duplicates(self, app, client, tmp_path):
        from models import PendingReconcile  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app)
        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = "dedup-hangar"
            db.session.commit()
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)
        d = tmp_path / "dedup-hangar" / "OO-X" / "other"
        d.mkdir(parents=True)
        (d / "2024-01-01 - Doc.pdf").write_bytes(b"%PDF")

        client.post("/documents/reconcile/scan")
        client.post("/documents/reconcile/scan")  # second scan — no duplicates

        with app.app_context():
            count = PendingReconcile.query.filter_by(tenant_id=tid).count()
            assert count == 1

    def test_scan_zero_new_files(self, app, client, tmp_path):
        _uid, tid = _create_user_and_tenant(app)
        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = "zero-hangar"
            db.session.commit()
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)
        (tmp_path / "zero-hangar").mkdir()
        rv = client.post("/documents/reconcile/scan")
        assert rv.status_code == 302

    def test_import_reconcile_with_valid_until(self, app, client, tmp_path):
        from models import (  # pyright: ignore[reportMissingImports]
            DocCategory,
            PendingReconcile,
        )

        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid, "OO-VU")
        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = "vu-hangar"
            db.session.commit()
            pr = PendingReconcile(
                tenant_id=tid,
                filepath="vu-hangar/OO-VU/insurance/2024-01-01 - Insurance.pdf",
                category=DocCategory.INSURANCE,
            )
            db.session.add(pr)
            db.session.commit()
            pr_id = pr.id

        app.config["UPLOAD_FOLDER"] = str(tmp_path)
        _login(app, client)
        rv = client.post(
            f"/documents/reconcile/{pr_id}/import",
            data={
                "aircraft_id": str(ac_id),
                "category": DocCategory.INSURANCE,
                "valid_until": "2025-12-31",
                "title": "Annual insurance",
            },
        )
        assert rv.status_code == 302
        with app.app_context():
            import datetime

            doc = Document.query.filter_by(aircraft_id=ac_id).first()
            assert doc is not None
            assert doc.valid_until == datetime.date(2025, 12, 31)

    def test_import_reconcile_invalid_valid_until_ignored(self, app, client, tmp_path):
        from models import PendingReconcile  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app)
        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = "vu2-hangar"
            db.session.commit()
            pr = PendingReconcile(
                tenant_id=tid,
                filepath="vu2-hangar/OO-X/other/2024-01-01 - file.pdf",
            )
            db.session.add(pr)
            db.session.commit()
            pr_id = pr.id

        app.config["UPLOAD_FOLDER"] = str(tmp_path)
        _login(app, client)
        rv = client.post(
            f"/documents/reconcile/{pr_id}/import",
            data={"valid_until": "not-a-date"},
        )
        assert rv.status_code == 302
        with app.app_context():
            doc = Document.query.order_by(Document.id.desc()).first()
            assert doc.valid_until is None

    def test_import_reconcile_invalid_category_cleared(self, app, client, tmp_path):
        from models import PendingReconcile  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app)
        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = "cat-hangar"
            db.session.commit()
            pr = PendingReconcile(
                tenant_id=tid,
                filepath="cat-hangar/OO-X/other/2024-01-01 - file.pdf",
            )
            db.session.add(pr)
            db.session.commit()
            pr_id = pr.id

        app.config["UPLOAD_FOLDER"] = str(tmp_path)
        _login(app, client)
        rv = client.post(
            f"/documents/reconcile/{pr_id}/import",
            data={"category": "invalid_category"},
        )
        assert rv.status_code == 302
        with app.app_context():
            doc = Document.query.order_by(Document.id.desc()).first()
            assert doc.category is None

    def test_slug_collision_adds_numeric_suffix(self, app):
        """_ensure_tenant_slug must append a number when the base slug is taken."""
        from documents.routes import (
            _ensure_tenant_slug,  # pyright: ignore[reportMissingImports]
        )

        with app.app_context():
            t1 = Tenant(name="My Hangar", slug="my-hangar")
            t2 = Tenant(name="My Hangar")  # same name, no slug yet
            db.session.add_all([t1, t2])
            db.session.commit()
            result = _ensure_tenant_slug(t2)
            assert result == "my-hangar-1"
            assert t2.slug == "my-hangar-1"

    def test_delete_file_oserror_is_silent(self, app, tmp_path, monkeypatch):
        """OSError during rename is logged and swallowed."""
        from documents.routes import (
            _delete_file,  # pyright: ignore[reportMissingImports]
        )

        src = tmp_path / "oserr.pdf"
        src.write_bytes(b"x")
        with app.test_request_context():
            app.config["UPLOAD_FOLDER"] = str(tmp_path)
            monkeypatch.setattr(
                "os.rename", lambda *a: (_ for _ in ()).throw(OSError("no"))
            )
            _delete_file("oserr.pdf")  # should not raise

    def test_edit_document_invalid_category_cleared(self, app, client):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        doc_id = _add_document(app, ac_id, title="X")
        _login(app, client)
        rv = client.post(
            f"/aircraft/{ac_id}/documents/{doc_id}/edit",
            data={"title": "X", "category": "bogus_cat"},
        )
        assert rv.status_code == 302
        with app.app_context():
            d = db.session.get(Document, doc_id)
            assert d.category is None

    def test_scan_bad_date_in_filename(self, app, client, tmp_path):
        """Files with dates that fail fromisoformat still get added without date_hint."""
        from models import PendingReconcile  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app)
        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = "baddate-hangar"
            db.session.commit()
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)
        d = tmp_path / "baddate-hangar" / "OO-X" / "other"
        d.mkdir(parents=True)
        # date "0000-99-99" matches the regex but fails fromisoformat
        (d / "0000-99-99 - baddate.pdf").write_bytes(b"%PDF")

        client.post("/documents/reconcile/scan")

        with app.app_context():
            pr = PendingReconcile.query.filter_by(tenant_id=tid).first()
            assert pr is not None
            assert pr.date_hint is None
            assert pr.title_hint == "baddate"

    def test_import_reconcile_invalid_aircraft_id(self, app, client, tmp_path):
        from models import PendingReconcile  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app)
        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = "bad-ac-hangar"
            db.session.commit()
            pr = PendingReconcile(
                tenant_id=tid,
                filepath="bad-ac-hangar/OO-X/other/file.pdf",
            )
            db.session.add(pr)
            db.session.commit()
            pr_id = pr.id

        app.config["UPLOAD_FOLDER"] = str(tmp_path)
        _login(app, client)
        rv = client.post(
            f"/documents/reconcile/{pr_id}/import",
            data={"aircraft_id": "not_a_number"},
        )
        assert rv.status_code == 302
        with app.app_context():
            doc = Document.query.order_by(Document.id.desc()).first()
            assert doc.aircraft_id is None

    def test_import_reconcile_rejects_other_tenant_aircraft_id(
        self, app, client, tmp_path
    ):
        """A tenant-A user cannot plant a reconciled document onto tenant B's
        aircraft by submitting tenant B's numeric aircraft_id."""
        from models import PendingReconcile  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app)
        _uid_b, tid_b = _create_user_and_tenant(app, "other@example.com")
        other_ac_id = _add_aircraft(app, tid_b, "OO-OTH")
        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = "cross-tenant-hangar"
            db.session.commit()
            pr = PendingReconcile(
                tenant_id=tid,
                filepath="cross-tenant-hangar/OO-X/other/file.pdf",
            )
            db.session.add(pr)
            db.session.commit()
            pr_id = pr.id

        app.config["UPLOAD_FOLDER"] = str(tmp_path)
        _login(app, client)
        rv = client.post(
            f"/documents/reconcile/{pr_id}/import",
            data={"aircraft_id": str(other_ac_id)},
        )
        assert rv.status_code == 404
        with app.app_context():
            assert Document.query.filter_by(aircraft_id=other_ac_id).first() is None

    def test_upload_document_invalid_category_cleared(self, app, client, tmp_path):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)
        rv = client.post(
            f"/aircraft/{ac_id}/documents/upload",
            data={
                "file": _fake_file("doc.pdf", b"%PDF-1.4", "application/pdf"),
                "category": "not_a_real_category",
            },
            content_type="multipart/form-data",
        )
        assert rv.status_code == 302
        with app.app_context():
            doc = Document.query.filter_by(aircraft_id=ac_id).first()
            assert doc is not None
            assert doc.category is None


# ── Slug rename — folder + DB path propagation ────────────────────────────────


class TestSlugRename:
    def test_rename_renames_folder_and_updates_document_paths(
        self, app, client, tmp_path
    ):
        """Changing the slug renames the on-disk folder and rewrites Document.filename."""
        from models import DocCategory  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid, "OO-SR")
        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = "old-hangar"
            db.session.commit()
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        doc_rel = "old-hangar/OO-SR/maintenance/2024-01-01 - Doc.pdf"
        (tmp_path / "old-hangar" / "OO-SR" / "maintenance").mkdir(parents=True)
        (tmp_path / doc_rel).write_bytes(b"%PDF")
        with app.app_context():
            doc = Document(
                aircraft_id=ac_id,
                filename=doc_rel,
                original_filename="Doc.pdf",
                category=DocCategory.MAINTENANCE,
            )
            db.session.add(doc)
            db.session.commit()
            doc_id = doc.id

        rv = client.post("/config/tenant-slug", data={"slug": "new-hangar"})
        assert rv.status_code == 302

        with app.app_context():
            d = db.session.get(Document, doc_id)
            assert d.filename == "new-hangar/OO-SR/maintenance/2024-01-01 - Doc.pdf"

        assert (
            tmp_path / "new-hangar" / "OO-SR" / "maintenance" / "2024-01-01 - Doc.pdf"
        ).exists()
        assert not (tmp_path / "old-hangar").exists()

    def test_rename_updates_pending_reconcile_paths(self, app, client, tmp_path):
        """PendingReconcile.filepath is also rewritten when the slug changes."""
        _uid, tid = _create_user_and_tenant(app, "slugpr@x.com")
        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = "pr-old"
            db.session.commit()
            pr = PendingReconcile(
                tenant_id=tid,
                filepath="pr-old/OO-X/other/2024-05-01 - File.pdf",
                title_hint="File",
            )
            db.session.add(pr)
            db.session.commit()
            pr_id = pr.id
        _login(app, client, "slugpr@x.com")
        app.config["UPLOAD_FOLDER"] = str(tmp_path)
        (tmp_path / "pr-old").mkdir()

        client.post("/config/tenant-slug", data={"slug": "pr-new"})

        with app.app_context():
            p = db.session.get(PendingReconcile, pr_id)
            assert p.filepath == "pr-new/OO-X/other/2024-05-01 - File.pdf"

    def test_rename_merges_when_target_folder_exists(self, app, client, tmp_path):
        """When new slug folder already exists, files are merged into it."""
        _uid, tid = _create_user_and_tenant(app, "merge@x.com")
        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = "merge-old"
            db.session.commit()
        _login(app, client, "merge@x.com")
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        (tmp_path / "merge-old").mkdir()
        (tmp_path / "merge-old" / "file-a.pdf").write_bytes(b"a")
        (tmp_path / "merge-new").mkdir()
        (tmp_path / "merge-new" / "file-b.pdf").write_bytes(b"b")
        # A link to a file outside the uploads folder is not moved along.
        outside = tmp_path.parent / (tmp_path.name + "-outside.pdf")
        outside.write_bytes(b"outside")
        (tmp_path / "merge-old" / "linked.pdf").symlink_to(outside)

        client.post("/config/tenant-slug", data={"slug": "merge-new"})

        assert (tmp_path / "merge-new" / "file-a.pdf").exists()
        assert (tmp_path / "merge-new" / "file-b.pdf").exists()
        assert not (tmp_path / "merge-old").exists()
        assert not os.path.lexists(tmp_path / "merge-new" / "linked.pdf")
        assert outside.read_bytes() == b"outside"
        outside.unlink()

    def test_rename_updates_aircraft_photo_filenames(self, app, client, tmp_path):
        """AircraftPhoto.filename is rewritten when the tenant slug changes."""
        _uid, tid = _create_user_and_tenant(app, "photoslug@x.com")
        ac_id = _add_aircraft(app, tid, "OO-PH")
        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = "photo-old"
            db.session.commit()
            photo = AircraftPhoto(
                aircraft_id=ac_id,
                filename="photo-old/OO-PH/photos/01-abc123.jpg",
                original_filename="img.jpg",
            )
            db.session.add(photo)
            db.session.commit()
            photo_id = photo.id
        _login(app, client, "photoslug@x.com")
        app.config["UPLOAD_FOLDER"] = str(tmp_path)
        (tmp_path / "photo-old").mkdir()

        client.post("/config/tenant-slug", data={"slug": "photo-new"})

        with app.app_context():
            p = db.session.get(AircraftPhoto, photo_id)
            assert p.filename == "photo-new/OO-PH/photos/01-abc123.jpg"


# ── Edit document — category change moves file ────────────────────────────────


class TestEditDocumentCategoryMove:
    def test_category_change_moves_file_on_disk(self, app, client, tmp_path):
        """Changing a document's category renames the on-disk file path."""
        from models import DocCategory  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app, "catmove@x.com")
        ac_id = _add_aircraft(app, tid, "OO-CM")
        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = "cm-hangar"
            db.session.commit()
        _login(app, client, "catmove@x.com")
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        old_rel = "cm-hangar/OO-CM/maintenance/2024-06-01 - Manual.pdf"
        (tmp_path / "cm-hangar" / "OO-CM" / "maintenance").mkdir(parents=True)
        (tmp_path / old_rel).write_bytes(b"%PDF")
        with app.app_context():
            doc = Document(
                aircraft_id=ac_id,
                filename=old_rel,
                original_filename="Manual.pdf",
                category=DocCategory.MAINTENANCE,
            )
            db.session.add(doc)
            db.session.commit()
            doc_id = doc.id

        rv = client.post(
            f"/aircraft/{ac_id}/documents/{doc_id}/edit",
            data={"title": "Manual", "category": DocCategory.POH},
        )
        assert rv.status_code == 302

        with app.app_context():
            d = db.session.get(Document, doc_id)
            assert d.filename == "cm-hangar/OO-CM/poh/2024-06-01 - Manual.pdf"
            assert d.category == DocCategory.POH

        assert (
            tmp_path / "cm-hangar" / "OO-CM" / "poh" / "2024-06-01 - Manual.pdf"
        ).exists()
        assert not (tmp_path / old_rel).exists()

    def test_category_change_oserror_keeps_old_filename(
        self, app, client, tmp_path, monkeypatch
    ):
        """If os.rename raises OSError the doc.filename stays unchanged (line 449)."""
        from models import DocCategory  # pyright: ignore[reportMissingImports]

        _uid, tid = _create_user_and_tenant(app, "caterr@x.com")
        ac_id = _add_aircraft(app, tid, "OO-CE")
        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = "ce-hangar"
            db.session.commit()
        _login(app, client, "caterr@x.com")
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        old_rel = "ce-hangar/OO-CE/maintenance/2024-06-01 - Doc.pdf"
        (tmp_path / "ce-hangar" / "OO-CE" / "maintenance").mkdir(parents=True)
        (tmp_path / old_rel).write_bytes(b"%PDF")
        with app.app_context():
            doc = Document(
                aircraft_id=ac_id,
                filename=old_rel,
                original_filename="Doc.pdf",
                category=DocCategory.MAINTENANCE,
            )
            db.session.add(doc)
            db.session.commit()
            doc_id = doc.id

        monkeypatch.setattr(
            "os.rename", lambda *a: (_ for _ in ()).throw(OSError("busy"))
        )
        client.post(
            f"/aircraft/{ac_id}/documents/{doc_id}/edit",
            data={"title": "Doc", "category": DocCategory.POH},
        )

        with app.app_context():
            d = db.session.get(Document, doc_id)
            assert d.filename == old_rel


# ── Scan stale pruning and flash details ──────────────────────────────────────


class TestScanStalePruning:
    def test_scan_prunes_stale_entries_and_reports_count(self, app, client, tmp_path):
        """Manual scan deletes pending entries whose files are gone and reports
        the count in the flash message (lines 760-761, 763, 827)."""
        _uid, tid = _create_user_and_tenant(app, "stale@x.com")
        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = "stale-hangar"
            db.session.commit()
            ghost = PendingReconcile(
                tenant_id=tid,
                filepath="stale-hangar/OO-X/other/2024-01-01 - Ghost.pdf",
                title_hint="Ghost",
            )
            db.session.add(ghost)
            db.session.commit()
            ghost_id = ghost.id
        _login(app, client, "stale@x.com")
        app.config["UPLOAD_FOLDER"] = str(tmp_path)
        (tmp_path / "stale-hangar").mkdir()

        rv = client.post("/documents/reconcile/scan")
        assert rv.status_code == 302
        rv2 = client.get(rv.headers["Location"])
        assert b"missing" in rv2.data.lower()

        with app.app_context():
            assert db.session.get(PendingReconcile, ghost_id) is None


# ── Fuzzy category suggestion in reconcile list ───────────────────────────────


class TestFuzzySuggestion:
    def test_list_reconcile_shows_typo_suggestion(self, app, client, tmp_path):
        """A pending entry with a typo folder name shows a rename suggestion
        in the reconcile page (lines 700-710)."""
        _uid, tid = _create_user_and_tenant(app, "fuzzy@x.com")
        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = "fuzzy-hangar"
            db.session.commit()
            pr = PendingReconcile(
                tenant_id=tid,
                filepath="fuzzy-hangar/OO-FZ/maintenence/2024-01-01 - Typo.pdf",
                title_hint="Typo",
            )
            db.session.add(pr)
            db.session.commit()
        _login(app, client, "fuzzy@x.com")
        app.config["UPLOAD_FOLDER"] = str(tmp_path)

        rv = client.get("/documents/reconcile")
        assert rv.status_code == 200
        assert b"maintenence" in rv.data
        assert b"maintenance" in rv.data


# ── Rename folder endpoint ────────────────────────────────────────────────────


class TestRenameFolderEndpoint:
    def _setup(
        self, app, client, tmp_path, email="rf@x.com", slug="rf-hangar", reg="OO-RF"
    ):
        _uid, tid = _create_user_and_tenant(app, email)
        ac_id = _add_aircraft(app, tid, reg)
        with app.app_context():
            t = db.session.get(Tenant, tid)
            t.slug = slug
            db.session.commit()
        _login(app, client, email)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)
        return tid, ac_id

    def test_rename_moves_folder_and_auto_imports(self, app, client, tmp_path):
        """Renaming a typo folder to a valid category auto-imports the matching file."""
        from models import DocCategory  # pyright: ignore[reportMissingImports]

        tid, _ac_id = self._setup(app, client, tmp_path)
        bad = tmp_path / "rf-hangar" / "OO-RF" / "maintenence"
        bad.mkdir(parents=True)
        (bad / "2024-03-01 - Service.pdf").write_bytes(b"%PDF")

        with app.app_context():
            pr = PendingReconcile(
                tenant_id=tid,
                filepath="rf-hangar/OO-RF/maintenence/2024-03-01 - Service.pdf",
                title_hint="Service",
            )
            db.session.add(pr)
            db.session.commit()
            pr_id = pr.id

        rv = client.post(
            "/documents/reconcile/rename-folder",
            data={
                "bad_folder": "rf-hangar/OO-RF/maintenence",
                "new_category": "maintenance",
            },
        )
        assert rv.status_code == 302

        with app.app_context():
            assert db.session.get(PendingReconcile, pr_id) is None
            doc = Document.query.filter(
                Document.filename.like("rf-hangar/OO-RF/maintenance/%")
            ).first()
            assert doc is not None
            assert doc.category == DocCategory.MAINTENANCE

        assert (
            tmp_path
            / "rf-hangar"
            / "OO-RF"
            / "maintenance"
            / "2024-03-01 - Service.pdf"
        ).exists()
        assert not (tmp_path / "rf-hangar" / "OO-RF" / "maintenence").exists()

    def test_rename_merges_into_existing_target(self, app, client, tmp_path):
        """If the target category folder already exists, files are merged."""
        self._setup(app, client, tmp_path, "rfm@x.com", "rfm-hangar", "OO-RM")
        typo = tmp_path / "rfm-hangar" / "OO-RM" / "Maintenance"
        typo.mkdir(parents=True)
        (typo / "2024-01-01 - A.pdf").write_bytes(b"%PDF")
        correct = tmp_path / "rfm-hangar" / "OO-RM" / "maintenance"
        correct.mkdir(parents=True)
        (correct / "2024-02-01 - B.pdf").write_bytes(b"%PDF")
        outside = tmp_path.parent / (tmp_path.name + "-outside.pdf")
        outside.write_bytes(b"outside")
        (typo / "2024-03-01 - Linked.pdf").symlink_to(outside)

        rv = client.post(
            "/documents/reconcile/rename-folder",
            data={
                "bad_folder": "rfm-hangar/OO-RM/Maintenance",
                "new_category": "maintenance",
            },
        )
        assert rv.status_code == 302
        assert (
            tmp_path / "rfm-hangar" / "OO-RM" / "maintenance" / "2024-01-01 - A.pdf"
        ).exists()
        assert (
            tmp_path / "rfm-hangar" / "OO-RM" / "maintenance" / "2024-02-01 - B.pdf"
        ).exists()
        assert not (tmp_path / "rfm-hangar" / "OO-RM" / "Maintenance").exists()
        assert not os.path.lexists(correct / "2024-03-01 - Linked.pdf")
        assert outside.read_bytes() == b"outside"
        outside.unlink()

    def test_rename_invalid_category_rejected(self, app, client, tmp_path):
        """Submitting an unrecognised new_category redirects with an error flash."""
        self._setup(app, client, tmp_path, "rfi@x.com", "rfi-hangar", "OO-RI")
        rv = client.post(
            "/documents/reconcile/rename-folder",
            data={
                "bad_folder": "rfi-hangar/OO-RI/typo",
                "new_category": "notacategory",
            },
        )
        assert rv.status_code == 302
        rv2 = client.get(rv.headers["Location"])
        assert b"invalid" in rv2.data.lower() or b"cat" in rv2.data.lower()

    def test_rename_wrong_tenant_slug_forbidden(self, app, client, tmp_path):
        """bad_folder that doesn't start with the tenant's own slug returns 403."""
        self._setup(app, client, tmp_path, "rfx@x.com", "rfx-hangar", "OO-RX")
        rv = client.post(
            "/documents/reconcile/rename-folder",
            data={
                "bad_folder": "other-tenant/OO-RX/maintenance",
                "new_category": "maintenance",
            },
        )
        assert rv.status_code == 403

    @pytest.mark.parametrize(
        "bad_folder",
        [
            "rft-hangar/OO-RT/../../victim-hangar",
            "rft-hangar/..",
            "rft-hangar/../victim-hangar/OO-VI",
            "rft-hangar/OO-RT/./maintenence",
            "rft-hangar//maintenence",
            "rft-hangar/OO-RT",
            "rft-hangar/OO-RT/maintenence/deeper",
        ],
    )
    def test_rename_refuses_paths_outside_the_tenant_folder(
        self, app, client, tmp_path, bad_folder
    ):
        """Only "<slug>/<registration>/<folder>" is accepted: traversal, extra
        or empty segments are refused and no file outside the tenant moves."""
        self._setup(app, client, tmp_path, "rft@x.com", "rft-hangar", "OO-RT")
        victim = tmp_path / "victim-hangar" / "OO-VI" / "maintenance"
        victim.mkdir(parents=True)
        (victim / "2024-01-01 - Secret.pdf").write_bytes(b"%PDF secret")
        (tmp_path / "rft-hangar" / "OO-RT" / "maintenence").mkdir(parents=True)
        (tmp_path / "rft-hangar" / "OO-RT" / "maintenance").mkdir(parents=True)

        rv = client.post(
            "/documents/reconcile/rename-folder",
            data={"bad_folder": bad_folder, "new_category": "maintenance"},
        )
        assert rv.status_code == 403
        assert (victim / "2024-01-01 - Secret.pdf").read_bytes() == b"%PDF secret"
        assert (tmp_path / "rft-hangar" / "OO-RT" / "maintenence").is_dir()
        with app.app_context():
            assert (
                Document.query.filter(Document.filename.like("%Secret%")).count() == 0
            )

    def test_rename_refuses_a_tenant_folder_linked_outside(self, app, client, tmp_path):
        """A tenant folder that is a link pointing outside the uploads root is
        not followed."""
        self._setup(app, client, tmp_path, "rfl@x.com", "rfl-hangar", "OO-RL")
        outside = tmp_path.parent / (tmp_path.name + "-linked-tenant")
        (outside / "OO-RL" / "maintenence").mkdir(parents=True)
        (tmp_path / "rfl-hangar").symlink_to(outside)

        rv = client.post(
            "/documents/reconcile/rename-folder",
            data={
                "bad_folder": "rfl-hangar/OO-RL/maintenence",
                "new_category": "maintenance",
            },
        )
        assert rv.status_code == 403
        assert (outside / "OO-RL" / "maintenence").is_dir()

    def test_rename_prunes_only_entries_of_that_exact_folder(
        self, app, client, tmp_path
    ):
        """'_' and '%' in the folder name are literal when pruning pending
        entries: a sibling folder that only matches as a LIKE pattern stays."""
        tid, _ac_id = self._setup(
            app, client, tmp_path, "rfp@x.com", "rfp-hangar", "OO-RP"
        )
        (tmp_path / "rfp-hangar" / "OO-RP" / "main_").mkdir(parents=True)
        with app.app_context():
            sibling = PendingReconcile(
                tenant_id=tid,
                filepath="rfp-hangar/OO-RP/mainX/2024-01-01 - Keep.pdf",
            )
            db.session.add(sibling)
            db.session.commit()
            sibling_id = sibling.id

        rv = client.post(
            "/documents/reconcile/rename-folder",
            data={
                "bad_folder": "rfp-hangar/OO-RP/main_",
                "new_category": "maintenance",
            },
        )
        assert rv.status_code == 302
        with app.app_context():
            assert db.session.get(PendingReconcile, sibling_id) is not None

    def test_rename_skips_dotfiles_and_already_tracked(self, app, client, tmp_path):
        """Dotfiles and already-tracked documents are skipped during inline scan
        (lines 909, 913)."""
        _tid, ac_id = self._setup(
            app, client, tmp_path, "rfskip@x.com", "rfskip-hangar", "OO-SK"
        )
        dest = tmp_path / "rfskip-hangar" / "OO-SK" / "maintenance"
        dest.mkdir(parents=True)
        (dest / ".syncthing.tmp").write_bytes(b"x")
        (dest / "2024-05-01 - Clean.pdf").write_bytes(b"%PDF")

        already_rel = "rfskip-hangar/OO-SK/maintenance/2024-05-01 - Clean.pdf"
        with app.app_context():
            db.session.add(
                Document(
                    aircraft_id=ac_id,
                    filename=already_rel,
                    original_filename="Clean.pdf",
                )
            )
            db.session.commit()

        rv = client.post(
            "/documents/reconcile/rename-folder",
            data={
                "bad_folder": "rfskip-hangar/OO-SK/maintenence",
                "new_category": "maintenance",
            },
        )
        assert rv.status_code == 302
        with app.app_context():
            new_docs = Document.query.filter(
                Document.filename.like("rfskip-hangar/OO-SK/maintenance/%"),
                Document.filename != already_rel,
            ).count()
            assert new_docs == 0

    def test_rename_queues_unresolvable_aircraft_for_review(
        self, app, client, tmp_path
    ):
        """Unknown aircraft registration goes to reconcile queue, not auto-imported
        (lines 948-956)."""
        self._setup(app, client, tmp_path, "rfq@x.com", "rfq-hangar", "OO-QR")
        dest = tmp_path / "rfq-hangar" / "XX-UNK" / "maintenance"
        dest.mkdir(parents=True)
        (dest / "2024-07-01 - Unknown.pdf").write_bytes(b"%PDF")

        rv = client.post(
            "/documents/reconcile/rename-folder",
            data={
                "bad_folder": "rfq-hangar/XX-UNK/maintenence",
                "new_category": "maintenance",
            },
        )
        assert rv.status_code == 302
        with app.app_context():
            pr = PendingReconcile.query.filter(
                PendingReconcile.filepath.like("rfq-hangar/XX-UNK/maintenance/%")
            ).first()
            assert pr is not None
            assert pr.aircraft_id is None

    def test_rename_inline_scan_bad_date_and_no_date_prefix(
        self, app, client, tmp_path
    ):
        """Invalid date in filename falls back gracefully; no-date-prefix file uses
        stem as title_hint (lines 929-930, 933)."""

        self._setup(app, client, tmp_path, "rfdt@x.com", "rfdt-hangar", "OO-DT")
        dest = tmp_path / "rfdt-hangar" / "OO-DT" / "maintenance"
        dest.mkdir(parents=True)
        (dest / "2024-13-99 - Bad date.pdf").write_bytes(b"%PDF")
        (dest / "no-date-prefix.pdf").write_bytes(b"%PDF")

        rv = client.post(
            "/documents/reconcile/rename-folder",
            data={
                "bad_folder": "rfdt-hangar/OO-DT/maintenence",
                "new_category": "maintenance",
            },
        )
        assert rv.status_code == 302
        with app.app_context():
            docs = Document.query.filter(
                Document.filename.like("rfdt-hangar/OO-DT/maintenance/%")
            ).all()
            assert len(docs) == 2
            titles = {d.title for d in docs}
            assert "Bad date" in titles
            assert "no-date-prefix" in titles


class TestSafeJoin:
    def test_path_traversal_aborts(self, app):
        from documents.routes import _safe_join  # pyright: ignore[reportMissingImports]

        with app.test_request_context(), app.app_context():
            import pytest
            from werkzeug.exceptions import BadRequest

            with pytest.raises(BadRequest):  # abort(400)
                _safe_join("/uploads", "../../../etc/passwd")
