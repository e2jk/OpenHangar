"""
Tests for Phase 11: Read-only Share Links.
"""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pw_hash as _pw_hash  # pyright: ignore[reportMissingImports]
import pytest
from models import (  # pyright: ignore[reportMissingImports]
    Aircraft,
    AircraftPhoto,
    Flight,
    MaintenanceTrigger,
    Role,
    ShareToken,
    Tenant,
    TenantUser,
    TriggerType,
    User,
    db,
)

# ── Helpers ───────────────────────────────────────────────────────────────────


def _setup(app):
    with app.app_context():
        tenant = Tenant(name="Test Hangar")
        db.session.add(tenant)
        db.session.flush()
        user = User(
            email="pilot@share.test",
            password_hash=_pw_hash.hash("pw"),
            is_active=True,
        )
        db.session.add(user)
        db.session.flush()
        db.session.add(
            TenantUser(user_id=user.id, tenant_id=tenant.id, role=Role.ADMIN)
        )
        ac = Aircraft(
            tenant_id=tenant.id, registration="OO-TST", make="Cessna", model="172S"
        )
        db.session.add(ac)
        db.session.commit()
        return user.id, tenant.id, ac.id


def _login(app, client, user_id):
    with client.session_transaction() as sess:
        sess["user_id"] = user_id


def _add_token(
    app, aircraft_id, token="tsttoken", access_level="summary", revoked=False
):
    with app.app_context():
        st = ShareToken(aircraft_id=aircraft_id, token=token, access_level=access_level)
        if revoked:
            st.revoked_at = datetime(2026, 1, 1, tzinfo=UTC)
        db.session.add(st)
        db.session.commit()
        return st.id


def _add_photo(app, aircraft_id, order=1):
    """Create a file in the app's upload dir + a DB row; return photo_id."""
    fname = f"showcase-{order}.jpg"
    photo_dir = Path(app.config["UPLOAD_FOLDER"]) / "showcase-test" / "photos"
    photo_dir.mkdir(parents=True, exist_ok=True)
    (photo_dir / fname).write_bytes(b"\xff\xd8\xff")
    relpath = f"showcase-test/photos/{fname}"
    with app.app_context():
        p = AircraftPhoto(
            aircraft_id=aircraft_id,
            filename=relpath,
            original_filename="photo.jpg",
            sort_order=order,
        )
        db.session.add(p)
        db.session.commit()
        return p.id


# ── Model tests ───────────────────────────────────────────────────────────────


class TestShareTokenModel:
    def test_is_active_true_when_not_revoked(self, app):
        with app.app_context():
            st = ShareToken(aircraft_id=1, token="abc12345", access_level="summary")
            assert st.is_active is True

    def test_is_active_false_when_revoked(self, app):
        with app.app_context():
            st = ShareToken(
                aircraft_id=1,
                token="abc12345",
                access_level="summary",
                revoked_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
            assert st.is_active is False

    def test_default_access_level(self, app):
        _uid, _tid, acid = _setup(app)
        with app.app_context():
            st = ShareToken(aircraft_id=acid, token="tok12345")
            db.session.add(st)
            db.session.commit()
            assert st.access_level == "summary"

    def test_persists_all_fields(self, app):
        _uid, _tid, acid = _setup(app)
        with app.app_context():
            st = ShareToken(aircraft_id=acid, token="pers1234", access_level="full")
            db.session.add(st)
            db.session.commit()
            fetched = db.session.get(ShareToken, st.id)
            assert fetched.token_digest == ShareToken.digest("pers1234")
            assert fetched.access_level == "full"
            assert fetched.revoked_at is None
            assert fetched.created_at is not None

    def test_cascade_delete_with_aircraft(self, app):
        _uid, _tid, acid = _setup(app)
        _add_token(app, acid, "del12345")
        with app.app_context():
            ac = db.session.get(Aircraft, acid)
            db.session.delete(ac)
            db.session.commit()
            assert (
                ShareToken.query.filter_by(
                    token_digest=ShareToken.digest("del12345")
                ).first()
                is None
            )


# ── _generate_token ───────────────────────────────────────────────────────────


class TestGenerateToken:
    def test_token_is_16_chars(self, app):
        from share.routes import (
            _generate_token,  # pyright: ignore[reportMissingImports]
        )

        _setup(app)
        with app.app_context():
            token = _generate_token()
            assert len(token) == 16

    def test_tokens_are_unique(self, app):
        from share.routes import (
            _generate_token,  # pyright: ignore[reportMissingImports]
        )

        _setup(app)
        with app.app_context():
            tokens = {_generate_token() for _ in range(20)}
            assert len(tokens) == 20


# ── create_token view ─────────────────────────────────────────────────────────


class TestCreateToken:
    def test_redirect_if_not_logged_in(self, client, app):
        _uid, _tid, acid = _setup(app)
        resp = client.post(f"/aircraft/{acid}/share/create")
        assert resp.status_code == 302
        assert "/login" in resp.headers["Location"]

    def test_creates_summary_token(self, app, client):
        uid, _tid, acid = _setup(app)
        _login(app, client, uid)
        resp = client.post(
            f"/aircraft/{acid}/share/create", data={"access_level": "summary"}
        )
        assert resp.status_code == 200
        assert resp.headers["Cache-Control"] == "no-store, private"
        raw = re.search(r'/share/OO-TST/([\w-]{16})"', resp.text)[1]
        with app.app_context():
            st = ShareToken.query.filter_by(aircraft_id=acid).one()
            assert st.access_level == "summary"
            assert st.token_digest == ShareToken.digest(raw)
        assert client.get(f"/share/{raw}").status_code == 200
        assert raw not in client.get(f"/aircraft/{acid}").text

    def test_expiry_is_optional_and_excludes_expired_links(self, app, client):
        uid, _tid, acid = _setup(app)
        _login(app, client, uid)
        today = datetime.now(UTC).date()
        invalid = client.post(
            f"/aircraft/{acid}/share/create", data={"expires_on": "bad"}
        )
        past = client.post(
            f"/aircraft/{acid}/share/create",
            data={"expires_on": (today - timedelta(days=1)).isoformat()},
        )
        assert invalid.status_code == past.status_code == 302
        with app.app_context():
            assert ShareToken.query.count() == 0

        response = client.post(
            f"/aircraft/{acid}/share/create",
            data={"expires_on": today.isoformat(), "access_level": "full"},
        )
        raw = re.search(r'/share/OO-TST/([\w-]{16})"', response.text)[1]
        with app.app_context():
            share = ShareToken.query.one()
            assert share.expires_at.date() == today
            assert share.is_active
            token_id = share.id
            share.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            assert not share.is_active
            db.session.commit()
        assert client.get(f"/share/{raw}").status_code == 404
        assert client.get(f"/share/{raw}/documents/1").status_code == 404
        assert (
            client.post(
                f"/aircraft/{acid}/share/{token_id}/qr", data={"key": raw}
            ).status_code
            == 404
        )
        assert "Expired or revoked links" in client.get(f"/aircraft/{acid}").text

    def test_creates_full_token(self, app, client):
        uid, _tid, acid = _setup(app)
        _login(app, client, uid)
        client.post(f"/aircraft/{acid}/share/create", data={"access_level": "full"})
        with app.app_context():
            st = ShareToken.query.filter_by(aircraft_id=acid).first()
            assert st.access_level == "full"

    def test_creates_showcase_token(self, app, client):
        uid, _tid, acid = _setup(app)
        _login(app, client, uid)
        client.post(f"/aircraft/{acid}/share/create", data={"access_level": "showcase"})
        with app.app_context():
            st = ShareToken.query.filter_by(aircraft_id=acid).first()
            assert st.access_level == "showcase"

    def test_invalid_access_level_defaults_to_summary(self, app, client):
        uid, _tid, acid = _setup(app)
        _login(app, client, uid)
        client.post(f"/aircraft/{acid}/share/create", data={"access_level": "admin"})
        with app.app_context():
            st = ShareToken.query.filter_by(aircraft_id=acid).first()
            assert st.access_level == "summary"

    def test_404_for_other_tenants_aircraft(self, app, client):
        uid, _tid, _acid = _setup(app)
        _login(app, client, uid)
        with app.app_context():
            other_tenant = Tenant(name="Other")
            db.session.add(other_tenant)
            db.session.flush()
            other_ac = Aircraft(
                tenant_id=other_tenant.id, registration="OO-OTH", make="X", model="Y"
            )
            db.session.add(other_ac)
            db.session.commit()
            other_acid = other_ac.id
        resp = client.post(
            f"/aircraft/{other_acid}/share/create", data={"access_level": "summary"}
        )
        assert resp.status_code == 404

    def test_403_when_user_has_no_tenant(self, app, client):
        _uid, _tid, acid = _setup(app)
        # Create a user with no TenantUser association
        with app.app_context():
            orphan = User(
                email="orphan@share.test",
                password_hash=_pw_hash.hash("pw"),
                is_active=True,
            )
            db.session.add(orphan)
            db.session.commit()
            orphan_id = orphan.id
        _login(app, client, orphan_id)
        resp = client.post(
            f"/aircraft/{acid}/share/create", data={"access_level": "summary"}
        )
        assert resp.status_code == 302


# ── revoke_token view ─────────────────────────────────────────────────────────


class TestRevokeToken:
    def test_revoke_sets_revoked_at(self, app, client):
        uid, _tid, acid = _setup(app)
        _login(app, client, uid)
        token_id = _add_token(app, acid, "rev12345")
        resp = client.post(f"/aircraft/{acid}/share/{token_id}/revoke")
        assert resp.status_code == 302
        with app.app_context():
            st = db.session.get(ShareToken, token_id)
            assert st.revoked_at is not None
            assert not st.is_active

    def test_404_for_wrong_aircraft(self, app, client):
        uid, tid, acid = _setup(app)
        _login(app, client, uid)
        with app.app_context():
            other_ac = Aircraft(
                tenant_id=tid, registration="OO-OT2", make="X", model="Y"
            )
            db.session.add(other_ac)
            db.session.commit()
            other_acid = other_ac.id
        token_id = _add_token(app, other_acid, "oth12345")
        resp = client.post(f"/aircraft/{acid}/share/{token_id}/revoke")
        assert resp.status_code == 404

    def test_redirect_if_not_logged_in(self, app, client):
        _uid, _tid, acid = _setup(app)
        token_id = _add_token(app, acid, "nli12345")
        resp = client.post(f"/aircraft/{acid}/share/{token_id}/revoke")
        assert resp.status_code == 302
        assert "/login" in resp.headers["Location"]


# ── public_view ───────────────────────────────────────────────────────────────


class TestPublicView:
    def test_404_for_unknown_token(self, client):
        resp = client.get("/share/zzzzzzzz")
        assert resp.status_code == 404

    def test_404_for_revoked_token(self, app, client):
        _uid, _tid, acid = _setup(app)
        _add_token(app, acid, "rvk12345", revoked=True)
        resp = client.get("/share/rvk12345")
        assert resp.status_code == 404

    def test_404_for_showcase_token(self, app, client):
        """A showcase-tier token must not unlock the operational public_view
        page — the tiers are kept from leaking into each other."""
        _uid, _tid, acid = _setup(app)
        _add_token(app, acid, "shw12345", access_level="showcase")
        resp = client.get("/share/shw12345")
        assert resp.status_code == 404

    def test_200_for_valid_token(self, app, client):
        _uid, _tid, acid = _setup(app)
        _add_token(app, acid, "ok123456")
        resp = client.get("/share/ok123456")
        assert resp.status_code == 200
        assert b"OO-TST" in resp.data

    def test_200_with_registration_prefix(self, app, client):
        """The registration in /share/<registration>/<token> is cosmetic only —
        the token alone still resolves the same aircraft."""
        _uid, _tid, acid = _setup(app)
        _add_token(app, acid, "reg123456")
        resp = client.get("/share/OO-TST/reg123456")
        assert resp.status_code == 200
        assert b"OO-TST" in resp.data

    def test_mismatched_registration_prefix_still_resolves(self, app, client):
        """The registration segment isn't validated — only the token is —
        so a stale registration (e.g. after a re-registration) doesn't 404."""
        _uid, _tid, acid = _setup(app)
        _add_token(app, acid, "stale1234")
        resp = client.get("/share/WRONG-REG/stale1234")
        assert resp.status_code == 200
        assert b"OO-TST" in resp.data

    def test_noindex_header_set(self, app, client):
        _uid, _tid, acid = _setup(app)
        _add_token(app, acid, "hdr12345")
        resp = client.get("/share/hdr12345")
        assert "noindex" in resp.headers.get("X-Robots-Tag", "")
        assert "nofollow" in resp.headers.get("X-Robots-Tag", "")

    def test_noindex_meta_tag_in_html(self, app, client):
        _uid, _tid, acid = _setup(app)
        _add_token(app, acid, "met12345")
        resp = client.get("/share/met12345")
        assert b'content="noindex, nofollow"' in resp.data

    def test_summary_hides_hobbs(self, app, client):
        _uid, _tid, acid = _setup(app)
        with app.app_context():
            db.session.add(
                Flight(
                    aircraft_id=acid,
                    date=datetime(2026, 1, 1).date(),
                    departure_icao="EBOS",
                    arrival_icao="EBBR",
                    flight_time_counter_start=4320.0,
                    flight_time_counter_end=4321.5,
                )
            )
            db.session.commit()
        _add_token(app, acid, "sum12345", access_level="summary")
        resp = client.get("/share/sum12345")
        # A distinctive counter value: a short one such as "101" can also
        # occur in the page's random per-request nonce.
        assert b"4321" not in resp.data  # hobbs value not shown in summary

    def test_full_shows_hobbs(self, app, client):
        _uid, _tid, acid = _setup(app)
        with app.app_context():
            db.session.add(
                Flight(
                    aircraft_id=acid,
                    date=datetime(2026, 1, 1).date(),
                    departure_icao="EBOS",
                    arrival_icao="EBBR",
                    flight_time_counter_start=100.0,
                    flight_time_counter_end=101.5,
                )
            )
            db.session.commit()
        _add_token(app, acid, "ful12345", access_level="full")
        resp = client.get("/share/ful12345")
        assert b"101.5" in resp.data

    def test_full_lists_documents_but_not_expense_receipts(self, app, client):
        from models import Document, Expense

        _uid, _tid, acid = _setup(app)
        with app.app_context():
            expense = Expense(
                aircraft_id=acid, date=datetime(2026, 1, 1).date(), amount=99
            )
            db.session.add(expense)
            db.session.flush()
            for title, expense_id in (("POH scan", None), ("Fuel invoice", expense.id)):
                db.session.add(
                    Document(
                        aircraft_id=acid,
                        filename=f"{title}.pdf",
                        original_filename=f"{title}.pdf",
                        mime_type="application/pdf",
                        title=title,
                        expense_id=expense_id,
                    )
                )
            db.session.commit()
        _add_token(app, acid, "doc12345", access_level="full")
        resp = client.get("/share/doc12345")
        assert b"POH scan" in resp.data
        assert b"Fuel invoice" not in resp.data

    def test_full_shows_recent_flights(self, app, client):
        _uid, _tid, acid = _setup(app)
        with app.app_context():
            db.session.add(
                Flight(
                    aircraft_id=acid,
                    date=datetime(2026, 3, 1).date(),
                    departure_icao="EBOS",
                    arrival_icao="ELLX",
                    flight_time_counter_start=200.0,
                    flight_time_counter_end=201.2,
                )
            )
            db.session.commit()
        _add_token(app, acid, "flt12345", access_level="full")
        resp = client.get("/share/flt12345")
        assert b"EBOS" in resp.data
        assert b"ELLX" in resp.data

    def test_summary_hides_recent_flights(self, app, client):
        _uid, _tid, acid = _setup(app)
        with app.app_context():
            db.session.add(
                Flight(
                    aircraft_id=acid,
                    date=datetime(2026, 3, 1).date(),
                    departure_icao="EBOS",
                    arrival_icao="ELLX",
                    flight_time_counter_start=200.0,
                    flight_time_counter_end=201.2,
                )
            )
            db.session.commit()
        _add_token(app, acid, "nfl12345", access_level="summary")
        resp = client.get("/share/nfl12345")
        assert b"ELLX" not in resp.data

    def test_maintenance_items_shown(self, app, client):
        _uid, _tid, acid = _setup(app)
        with app.app_context():
            db.session.add(
                MaintenanceTrigger(
                    aircraft_id=acid,
                    name="Annual inspection",
                    trigger_type=TriggerType.CALENDAR,
                    due_date=datetime(2027, 1, 1).date(),
                    interval_days=365,
                )
            )
            db.session.commit()
        _add_token(app, acid, "mnt12345")
        resp = client.get("/share/mnt12345")
        assert b"Annual inspection" in resp.data

    def test_full_shows_due_date_in_maintenance(self, app, client):
        _uid, _tid, acid = _setup(app)
        with app.app_context():
            db.session.add(
                MaintenanceTrigger(
                    aircraft_id=acid,
                    name="ARC",
                    trigger_type=TriggerType.CALENDAR,
                    due_date=datetime(2027, 6, 15).date(),
                    interval_days=365,
                )
            )
            db.session.commit()
        _add_token(app, acid, "ddt12345", access_level="full")
        resp = client.get("/share/ddt12345")
        assert b"2027-06-15" in resp.data

    def test_summary_hides_due_date(self, app, client):
        _uid, _tid, acid = _setup(app)
        with app.app_context():
            db.session.add(
                MaintenanceTrigger(
                    aircraft_id=acid,
                    name="ARC",
                    trigger_type=TriggerType.CALENDAR,
                    due_date=datetime(2027, 6, 15).date(),
                    interval_days=365,
                )
            )
            db.session.commit()
        _add_token(app, acid, "ndd12345", access_level="summary")
        resp = client.get("/share/ndd12345")
        assert b"2027-06-15" not in resp.data

    def test_no_login_required(self, app, client):
        _uid, _tid, acid = _setup(app)
        _add_token(app, acid, "pub12345")
        # Deliberately do NOT call _login()
        resp = client.get("/share/pub12345")
        assert resp.status_code == 200


# ── token_qr view ─────────────────────────────────────────────────────────────


class TestTokenQr:
    def test_redirect_if_not_logged_in(self, app, client):
        _uid, _tid, acid = _setup(app)
        token_id = _add_token(app, acid, "qrn12345")
        resp = client.post(
            f"/aircraft/{acid}/share/{token_id}/qr", data={"key": "qrn12345"}
        )
        assert resp.status_code == 302
        assert "/login" in resp.headers["Location"]

    def test_returns_png(self, app, client):
        uid, _tid, acid = _setup(app)
        _login(app, client, uid)
        token_id = _add_token(app, acid, "qrp12345")
        resp = client.post(
            f"/aircraft/{acid}/share/{token_id}/qr", data={"key": "qrp12345"}
        )
        assert resp.status_code == 200
        assert resp.content_type == "image/png"
        assert resp.data[:8] == b"\x89PNG\r\n\x1a\n"  # PNG magic bytes

    def test_qr_requires_the_original_link(self, app, client):
        uid, _tid, acid = _setup(app)
        _login(app, client, uid)
        token_id = _add_token(app, acid)
        url = f"/aircraft/{acid}/share/{token_id}/qr"
        assert client.post(url).status_code == 404
        assert client.post(url, data={"key": "wrong"}).status_code == 404

    def test_embeds_url_with_registration_prefix(self, app, client):
        """The QR code's payload URL includes the aircraft registration, so
        scanning it (or reading the URL before scanning) tells an owner at a
        glance which aircraft the link is for."""
        from unittest.mock import patch

        uid, _tid, acid = _setup(app)
        _login(app, client, uid)
        token_id = _add_token(app, acid, "qrreg1234")
        with patch("qrcode.QRCode.add_data") as mock_add_data:
            resp = client.post(
                f"/aircraft/{acid}/share/{token_id}/qr", data={"key": "qrreg1234"}
            )
        assert resp.status_code == 200
        embedded_url = mock_add_data.call_args[0][0]
        assert "/share/OO-TST/qrreg1234" in embedded_url

    def test_embeds_sanitized_registration_with_slash(self, app, client):
        """A registration containing '/' must not turn into an extra URL
        path segment — sanitized the same way upload filenames already are."""
        from unittest.mock import patch

        uid, _tid, acid = _setup(app)
        with app.app_context():
            ac = db.session.get(Aircraft, acid)
            ac.registration = "OO/GRN"
            db.session.commit()
        _login(app, client, uid)
        token_id = _add_token(app, acid, "qrslash12")
        with patch("qrcode.QRCode.add_data") as mock_add_data:
            resp = client.post(
                f"/aircraft/{acid}/share/{token_id}/qr", data={"key": "qrslash12"}
            )
        assert resp.status_code == 200
        embedded_url = mock_add_data.call_args[0][0]
        assert "/share/OO-GRN/qrslash12" in embedded_url

    def test_404_for_revoked_token(self, app, client):
        uid, _tid, acid = _setup(app)
        _login(app, client, uid)
        token_id = _add_token(app, acid, "qrr12345", revoked=True)
        resp = client.post(
            f"/aircraft/{acid}/share/{token_id}/qr", data={"key": "qrr12345"}
        )
        assert resp.status_code == 404

    def test_404_for_wrong_aircraft(self, app, client):
        uid, tid, acid = _setup(app)
        _login(app, client, uid)
        with app.app_context():
            other_ac = Aircraft(
                tenant_id=tid, registration="OO-QR2", make="X", model="Y"
            )
            db.session.add(other_ac)
            db.session.commit()
            other_acid = other_ac.id
        token_id = _add_token(app, other_acid, "qrw12345")
        resp = client.post(
            f"/aircraft/{acid}/share/{token_id}/qr", data={"key": "qrw12345"}
        )
        assert resp.status_code == 404

    def test_content_disposition_filename(self, app, client):
        uid, _tid, acid = _setup(app)
        _login(app, client, uid)
        token_id = _add_token(app, acid, "qrfn1234")
        resp = client.post(
            f"/aircraft/{acid}/share/{token_id}/qr", data={"key": "qrfn1234"}
        )
        assert b"qrfn1234" in resp.headers["Content-Disposition"].encode()

    def test_embeds_showcase_url_for_showcase_token(self, app, client):
        from unittest.mock import patch

        uid, _tid, acid = _setup(app)
        _login(app, client, uid)
        token_id = _add_token(app, acid, "qrshow123", access_level="showcase")
        with patch("qrcode.QRCode.add_data") as mock_add_data:
            resp = client.post(
                f"/aircraft/{acid}/share/{token_id}/qr", data={"key": "qrshow123"}
            )
        assert resp.status_code == 200
        embedded_url = mock_add_data.call_args[0][0]
        assert "/showcase/OO-TST/qrshow123" in embedded_url


# ── Public showcase view ("brag page") ──────────────────────────────────────


class TestShowcaseView:
    def test_404_for_unknown_token(self, client):
        resp = client.get("/showcase/zzzzzzzz")
        assert resp.status_code == 404

    def test_404_for_revoked_token(self, app, client):
        _uid, _tid, acid = _setup(app)
        _add_token(app, acid, "rvk_show1", access_level="showcase", revoked=True)
        resp = client.get("/showcase/rvk_show1")
        assert resp.status_code == 404

    def test_404_for_summary_or_full_token(self, app, client):
        """A summary/full token must not unlock the showcase page either —
        the tiers are kept from leaking into each other in both directions."""
        _uid, _tid, acid = _setup(app)
        _add_token(app, acid, "sum_show1", access_level="summary")
        _add_token(app, acid, "full_show1", access_level="full")
        assert client.get("/showcase/sum_show1").status_code == 404
        assert client.get("/showcase/full_show1").status_code == 404

    def test_200_for_valid_showcase_token(self, app, client):
        _uid, _tid, acid = _setup(app)
        _add_token(app, acid, "ok_show1", access_level="showcase")
        resp = client.get("/showcase/ok_show1")
        assert resp.status_code == 200
        assert b"OO-TST" in resp.data

    def test_200_with_registration_prefix(self, app, client):
        _uid, _tid, acid = _setup(app)
        _add_token(app, acid, "reg_show1", access_level="showcase")
        resp = client.get("/showcase/OO-TST/reg_show1")
        assert resp.status_code == 200
        assert b"OO-TST" in resp.data

    def test_noindex_header_set(self, app, client):
        _uid, _tid, acid = _setup(app)
        _add_token(app, acid, "hdr_show1", access_level="showcase")
        resp = client.get("/showcase/hdr_show1")
        assert "noindex" in resp.headers.get("X-Robots-Tag", "")
        assert "nofollow" in resp.headers.get("X-Robots-Tag", "")

    def test_shows_blurb_when_set(self, app, client):
        _uid, _tid, acid = _setup(app)
        with app.app_context():
            ac = db.session.get(Aircraft, acid)
            ac.showcase_blurb = "Bought her in 2019, best decision ever."
            db.session.commit()
        _add_token(app, acid, "blurb_show1", access_level="showcase")
        resp = client.get("/showcase/blurb_show1")
        assert b"Bought her in 2019, best decision ever." in resp.data

    def test_falls_back_to_make_model_when_no_blurb(self, app, client):
        _uid, _tid, acid = _setup(app)
        _add_token(app, acid, "noblurb_show1", access_level="showcase")
        resp = client.get("/showcase/noblurb_show1")
        assert b"Cessna" in resp.data
        assert b"172S" in resp.data

    def test_shows_photo_carousel_when_photos_exist(self, app, client):
        _uid, _tid, acid = _setup(app)
        _add_photo(app, acid, order=1)
        _add_photo(app, acid, order=2)
        _add_token(app, acid, "photo_show1", access_level="showcase")
        resp = client.get("/showcase/photo_show1")
        assert b"showcaseCarousel" in resp.data
        assert resp.data.count(b"carousel-item") == 2

    def test_no_carousel_when_no_photos(self, app, client):
        _uid, _tid, acid = _setup(app)
        _add_token(app, acid, "nophoto_show1", access_level="showcase")
        resp = client.get("/showcase/nophoto_show1")
        assert b"showcaseCarousel" not in resp.data

    def test_never_shows_operational_data(self, app, client):
        """The showcase page must never leak flight/maintenance/cost data —
        confirmed by seeding a maintenance trigger with a distinctive name
        and asserting it never appears."""
        _uid, _tid, acid = _setup(app)
        with app.app_context():
            db.session.add(
                MaintenanceTrigger(
                    aircraft_id=acid,
                    name="Super Secret Annual Inspection",
                    trigger_type=TriggerType.CALENDAR,
                )
            )
            db.session.commit()
        _add_token(app, acid, "noleak_show1", access_level="showcase")
        resp = client.get("/showcase/noleak_show1")
        assert b"Super Secret Annual Inspection" not in resp.data


# ── Public showcase photo serving ───────────────────────────────────────────


class TestShowcasePhoto:
    def test_serves_photo_for_valid_token(self, app, client):
        _uid, _tid, acid = _setup(app)
        photo_id = _add_photo(app, acid)
        _add_token(app, acid, "servephoto1", access_level="showcase")
        resp = client.get(f"/showcase/servephoto1/photos/{photo_id}/img")
        assert resp.status_code == 200
        assert resp.data == b"\xff\xd8\xff"

    def test_404_for_unknown_token(self, app, client):
        _uid, _tid, acid = _setup(app)
        photo_id = _add_photo(app, acid)
        resp = client.get(f"/showcase/zzzzzzzz/photos/{photo_id}/img")
        assert resp.status_code == 404

    def test_404_for_revoked_token(self, app, client):
        _uid, _tid, acid = _setup(app)
        photo_id = _add_photo(app, acid)
        _add_token(app, acid, "revphoto1", access_level="showcase", revoked=True)
        resp = client.get(f"/showcase/revphoto1/photos/{photo_id}/img")
        assert resp.status_code == 404

    def test_404_for_non_showcase_token(self, app, client):
        _uid, _tid, acid = _setup(app)
        photo_id = _add_photo(app, acid)
        _add_token(app, acid, "sumphoto1", access_level="summary")
        resp = client.get(f"/showcase/sumphoto1/photos/{photo_id}/img")
        assert resp.status_code == 404

    def test_404_for_photo_on_different_aircraft(self, app, client):
        _uid, tid, acid = _setup(app)
        with app.app_context():
            other_ac = Aircraft(
                tenant_id=tid, registration="OO-OTH2", make="X", model="Y"
            )
            db.session.add(other_ac)
            db.session.commit()
            other_acid = other_ac.id
        other_photo_id = _add_photo(app, other_acid)
        _add_token(app, acid, "wrongac1", access_level="showcase")
        resp = client.get(f"/showcase/wrongac1/photos/{other_photo_id}/img")
        assert resp.status_code == 404

    def test_404_for_unknown_photo_id(self, app, client):
        _uid, _tid, acid = _setup(app)
        _add_token(app, acid, "nophotoid1", access_level="showcase")
        resp = client.get("/showcase/nophotoid1/photos/999999/img")
        assert resp.status_code == 404


class TestShareCacheAuthorization:
    @pytest.mark.parametrize(
        "level,path",
        [("summary", "/share"), ("full", "/share"), ("showcase", "/showcase")],
    )
    def test_bearer_html_is_private_and_not_stored(self, app, client, level, path):
        _uid, _tid, acid = _setup(app)
        _add_token(app, acid, "htmlcache", access_level=level)
        for prefix in (path, path + "/OO-TST"):
            response = client.get(prefix + "/htmlcache")
            assert response.status_code == 200
            assert response.headers["Cache-Control"] == "no-store, private"

    def test_showcase_photo_conditional_requests_recheck_token(self, app, client):
        _uid, _tid, acid = _setup(app)
        photo_id = _add_photo(app, acid)
        token_id = _add_token(app, acid, "cachephoto", access_level="showcase")
        url = f"/showcase/cachephoto/photos/{photo_id}/img"
        first = client.get(url)
        assert first.status_code == 200
        assert first.headers["Cache-Control"] == "no-store, private"
        assert "Expires" not in first.headers
        etag = first.headers["ETag"]
        modified = first.headers["Last-Modified"]
        valid = client.get(url, headers={"If-None-Match": etag})
        assert valid.status_code == 304
        assert valid.headers["Cache-Control"] == "no-store, private"
        with app.app_context():
            db.session.get(ShareToken, token_id).revoked_at = datetime.now(UTC)
            db.session.commit()
        for headers in ({}, {"If-None-Match": etag}, {"If-Modified-Since": modified}):
            response = client.get(url, headers=headers)
            assert response.status_code == 404
            assert response.headers["Cache-Control"] == "no-store, private"
            assert "ETag" not in response.headers

    @pytest.mark.parametrize("path", ["/share/missing", "/showcase/missing"])
    def test_rejected_bearer_html_is_not_stored(self, client, path):
        response = client.get(path)
        assert response.status_code == 404
        assert response.headers["Cache-Control"] == "no-store, private"


def test_links_close_when_the_aircraft_is_archived_or_the_hangar_deactivated(
    app, client
):
    _uid, tid, acid = _setup(app)
    _add_token(app, acid, "arch1234")
    _add_token(app, acid, "show1234", access_level="showcase")
    assert client.get("/share/arch1234").status_code == 200
    assert client.get("/showcase/show1234").status_code == 200
    with app.app_context():
        db.session.get(Aircraft, acid).archived_at = datetime(2026, 1, 1, tzinfo=UTC)
        db.session.commit()
    assert client.get("/share/arch1234").status_code == 404
    assert client.get("/showcase/show1234").status_code == 404
    with app.app_context():
        db.session.get(Aircraft, acid).archived_at = None
        db.session.get(Tenant, tid).is_active = False
        db.session.commit()
    assert client.get("/share/arch1234").status_code == 404


def test_full_links_open_their_listed_documents_without_signing_in(app, client):
    import os

    from models import Document

    _uid, _tid, acid = _setup(app)
    _add_token(app, acid, "full1234", access_level="full")
    _add_token(app, acid, "summ1234", access_level="summary")
    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
    ids = {}
    with app.app_context():
        for name, sensitive in (("manual.pdf", False), ("secret.pdf", True)):
            with open(os.path.join(app.config["UPLOAD_FOLDER"], name), "wb") as f:
                f.write(b"%PDF-1.4 " + name.encode())
            doc = Document(
                aircraft_id=acid,
                filename=name,
                original_filename=name,
                is_sensitive=sensitive,
            )
            db.session.add(doc)
            db.session.flush()
            ids[name] = doc.id
        db.session.commit()
    page = client.get("/share/full1234")
    assert f"/share/full1234/documents/{ids['manual.pdf']}".encode() in page.data
    assert b"/uploads/" not in page.data
    resp = client.get(f"/share/full1234/documents/{ids['manual.pdf']}")
    assert resp.status_code == 200 and resp.data.startswith(b"%PDF")
    assert (
        client.get(f"/share/full1234/documents/{ids['secret.pdf']}").status_code == 404
    )
    assert (
        client.get(f"/share/summ1234/documents/{ids['manual.pdf']}").status_code == 404
    )
    assert (
        client.get(f"/share/zzzz9999/documents/{ids['manual.pdf']}").status_code == 404
    )
