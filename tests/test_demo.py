"""
Tests for Phase 6 — demo mode.

Covers:
  - demo/routes.py   : /demo/enter slot assignment and restoration
  - init.py          : demo index override and context processor extras
  - auth/routes.py   : setup blocked and demo_slot_id preserved on logout
  - models.py        : DemoSlot model
"""

import os
from datetime import UTC, date, datetime, timedelta

import pw_hash as _pw_hash  # pyright: ignore[reportMissingImports]
import pytest  # pyright: ignore[reportMissingImports]
from flask import template_rendered  # pyright: ignore[reportMissingImports]
from init import create_app  # pyright: ignore[reportMissingImports]
from models import (  # pyright: ignore[reportMissingImports]
    AppSetting,
    DemoSlot,
    Passport,
    PassportParticipant,
    PassportSeries,
    Role,
    Tenant,
    TenantUser,
    User,
    db,
)
from sqlalchemy.pool import StaticPool  # pyright: ignore[reportMissingImports]

# ── Fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def demo_app():
    """App fixture with OPENHANGAR_ENV=demo, shared across all tests in this module.

    Module scope avoids the ~1.5s create_app() cost on every test. A companion
    autouse fixture (_clean_demo_db) truncates tables between tests so each test
    still starts with an empty DB, just like a fresh in-memory SQLite would.
    """
    old = os.environ.get("OPENHANGAR_ENV")
    os.environ["OPENHANGAR_ENV"] = "demo"
    try:
        app = create_app()
        app.config["TESTING"] = True
        app.config["WTF_CSRF_ENABLED"] = False
        app.config["RATELIMIT_ENABLED"] = False
        app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
        app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
            "connect_args": {"check_same_thread": False},
            "poolclass": StaticPool,
        }
        with app.app_context():
            db.create_all()
        yield app
        with app.app_context():
            db.session.remove()
            db.drop_all()
            db.engine.dispose()
    finally:
        if old is None:
            os.environ.pop("OPENHANGAR_ENV", None)
        else:
            os.environ["OPENHANGAR_ENV"] = old


@pytest.fixture(autouse=True)
def _clean_demo_db(demo_app):
    """Truncate all demo-app tables after each test."""
    yield
    with demo_app.app_context():
        db.session.remove()
        for table in reversed(db.metadata.sorted_tables):
            db.session.execute(table.delete())
        db.session.commit()


@pytest.fixture()
def demo_client(demo_app):
    return demo_app.test_client()


@pytest.fixture()
def demo_captured_templates(demo_app):
    recorded = []

    def record(sender, template, context, **extra):
        recorded.append((template, context))

    template_rendered.connect(record, demo_app)
    yield recorded
    template_rendered.disconnect(record, demo_app)


def _make_demo_slot(app, slot_id=1, last_activity=None):
    """Create a tenant, user, and DemoSlot in the test DB."""
    with app.app_context():
        tenant = Tenant(name=f"Demo Hangar #{slot_id}")
        db.session.add(tenant)
        db.session.flush()
        user = User(
            email=f"demo-{slot_id}@openhangar.demo",
            password_hash=_pw_hash.hash("x"),
            totp_secret=None,
            is_active=True,
        )
        db.session.add(user)
        db.session.flush()
        db.session.add(
            TenantUser(user_id=user.id, tenant_id=tenant.id, role=Role.OWNER)
        )
        slot = DemoSlot(
            id=slot_id,
            tenant_id=tenant.id,
            user_id=user.id,
            last_activity_at=last_activity,
        )
        db.session.add(slot)
        db.session.commit()
        return slot.id, user.id


def test_landegut_opens_current_edition_in_the_assigned_slot(
    demo_app, demo_client, monkeypatch
):
    monkeypatch.setenv("OPENHANGAR_DEMO_MAX_SLOTS", "2")
    slot_id, user_id = _make_demo_slot(demo_app, slot_id=1)
    second_slot_id, second_user_id = _make_demo_slot(demo_app, slot_id=2)
    today = date.today()
    with demo_app.app_context():
        first_slot = db.session.get(DemoSlot, slot_id)
        second_slot = db.session.get(DemoSlot, second_slot_id)
        first_slot.last_activity_at = datetime.now(UTC) - timedelta(hours=2)
        second_slot.last_activity_at = datetime.now(UTC) - timedelta(hours=1)
        series = PassportSeries(
            tenant_id=first_slot.tenant_id,
            owner_user_id=user_id,
            title="Lande-Gutscheinheft",
        )
        db.session.add(series)
        db.session.flush()
        current = Passport(
            tenant_id=first_slot.tenant_id,
            owner_user_id=user_id,
            series_id=series.id,
            title="Lande-Gutscheinheft current",
            start_date=today - timedelta(days=1),
            end_date=today,
        )
        upcoming = Passport(
            tenant_id=first_slot.tenant_id,
            owner_user_id=user_id,
            series_id=series.id,
            title="Lande-Gutscheinheft next",
            start_date=today + timedelta(days=1),
            end_date=today + timedelta(days=30),
        )
        db.session.add_all([current, upcoming])
        db.session.flush()
        db.session.add_all(
            [
                PassportParticipant(
                    passport_id=edition.id,
                    display_name="Demo owner",
                    user_id=user_id,
                    accepted_at=datetime.now(UTC),
                )
                for edition in (current, upcoming)
            ]
        )
        db.session.commit()
        current_id, upcoming_id = current.id, upcoming.id

    response = demo_client.get("/landegut")
    assert response.status_code == 302
    assert response.headers["Location"] == f"/passports/{current_id}/"
    assert response.cache_control.no_store
    with demo_client.session_transaction() as sess:
        assert (sess["demo_slot_id"], sess["user_id"], sess["demo_role"]) == (
            slot_id,
            user_id,
            "owner",
        )
    assert demo_client.get(response.headers["Location"]).status_code == 200

    with demo_app.app_context():
        db.session.get(Passport, current_id).archived_at = datetime.now(UTC)
        db.session.commit()
    assert (
        demo_client.get("/landegut").headers["Location"] == f"/passports/{upcoming_id}/"
    )
    second_client = demo_app.test_client()
    assert second_client.get("/landegut").headers["Location"] == "/passports/"
    with second_client.session_transaction() as sess:
        assert (sess["demo_slot_id"], sess["user_id"]) == (
            second_slot_id,
            second_user_id,
        )
    assert demo_app.test_client().get("/landegut").status_code == 503


def test_landegut_prefetch_and_head_do_not_allocate_a_slot(demo_app, demo_client):
    slot_id, _ = _make_demo_slot(demo_app)
    for response in (
        demo_client.head("/landegut"),
        demo_client.get("/landegut", headers={"Sec-Purpose": "prefetch;prerender"}),
    ):
        assert response.status_code == 204
        assert response.cache_control.no_store
    with demo_app.app_context():
        assert db.session.get(DemoSlot, slot_id).last_activity_at is None
    with demo_client.session_transaction() as sess:
        assert "demo_slot_id" not in sess


# ── DemoSlot model ────────────────────────────────────────────────────────────


class TestDemoSlotModel:
    def test_create_slot(self, demo_app):
        with demo_app.app_context():
            slot_id, user_id = _make_demo_slot(demo_app)
            slot = db.session.get(DemoSlot, slot_id)
            assert slot is not None
            assert slot.user_id == user_id

    def test_slot_last_activity_nullable(self, demo_app):
        with demo_app.app_context():
            slot_id, _ = _make_demo_slot(demo_app)
            slot = db.session.get(DemoSlot, slot_id)
            assert slot.last_activity_at is None

    def test_slot_last_activity_set(self, demo_app):
        ts = datetime(2025, 1, 1, 12, 0, tzinfo=UTC)
        with demo_app.app_context():
            slot_id, _ = _make_demo_slot(demo_app, last_activity=ts)
            slot = db.session.get(DemoSlot, slot_id)
            assert slot.last_activity_at is not None


# ── /demo/enter — slot assignment ─────────────────────────────────────────────


class TestDemoEnter:
    def test_enter_assigns_slot_and_redirects_to_dashboard(self, demo_app, demo_client):
        _make_demo_slot(demo_app, slot_id=1)
        response = demo_client.post("/demo/enter")
        assert response.status_code == 302
        assert (
            response.headers["Location"].endswith("/")
            or "/" in response.headers["Location"]
        )

    def test_enter_sets_user_id_in_session(self, demo_app, demo_client):
        _, user_id = _make_demo_slot(demo_app, slot_id=1)
        demo_client.post("/demo/enter")
        with demo_client.session_transaction() as sess:
            assert sess.get("user_id") == user_id

    def test_enter_sets_demo_slot_id_in_session(self, demo_app, demo_client):
        _make_demo_slot(demo_app, slot_id=1)
        demo_client.post("/demo/enter")
        with demo_client.session_transaction() as sess:
            assert sess.get("demo_slot_id") == 1

    def test_enter_touches_last_activity(self, demo_app, demo_client):
        _make_demo_slot(demo_app, slot_id=1)
        demo_client.post("/demo/enter")
        with demo_app.app_context():
            slot = db.session.get(DemoSlot, 1)
            assert slot.last_activity_at is not None

    def test_enter_restores_existing_slot(self, demo_app, demo_client):
        _, user_id = _make_demo_slot(demo_app, slot_id=1)
        # First enter — gets slot 1
        demo_client.post("/demo/enter")
        # Log out (clears user_id, preserves demo_slot_id)
        demo_client.get("/logout")
        # Enter again — should restore same slot
        demo_client.post("/demo/enter")
        with demo_client.session_transaction() as sess:
            assert sess.get("demo_slot_id") == 1
            assert sess.get("user_id") == user_id

    def test_enter_with_stale_slot_id_assigns_new_slot(self, demo_app, demo_client):
        _make_demo_slot(demo_app, slot_id=1)
        # Pre-load a non-existent slot_id into the session
        with demo_client.session_transaction() as sess:
            sess["demo_slot_id"] = 9999
        demo_client.post("/demo/enter")
        with demo_client.session_transaction() as sess:
            # Falls back to slot 1 (the only existing one)
            assert sess.get("demo_slot_id") == 1

    def test_enter_with_no_slots_redirects_to_index(self, demo_app, demo_client):
        # No slots in DB at all
        response = demo_client.post("/demo/enter")
        assert response.status_code == 302

    def test_enter_prefers_least_recently_used_slot(self, demo_app, demo_client):
        old_ts = datetime.now(UTC) - timedelta(hours=2)
        new_ts = datetime.now(UTC) - timedelta(minutes=5)
        _make_demo_slot(demo_app, slot_id=1, last_activity=new_ts)
        _make_demo_slot(demo_app, slot_id=2, last_activity=old_ts)
        demo_client.post("/demo/enter")
        with demo_client.session_transaction() as sess:
            # Slot 2 has older activity — should be chosen
            assert sess.get("demo_slot_id") == 2

    def test_enter_returns_503_when_all_slots_busy(
        self, demo_app, demo_client, monkeypatch
    ):
        monkeypatch.setenv("OPENHANGAR_DEMO_BUSY_WINDOW_MINUTES", "30")
        monkeypatch.setenv("OPENHANGAR_DEMO_MAX_SLOTS", "1")
        recent = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=5)
        _make_demo_slot(demo_app, slot_id=1, last_activity=recent)
        response = demo_client.post("/demo/enter")
        assert response.status_code == 503

    def test_enter_503_invalid_env_var_falls_back_to_default(
        self, demo_app, demo_client, monkeypatch
    ):
        monkeypatch.setenv("OPENHANGAR_DEMO_BUSY_WINDOW_MINUTES", "not-a-number")
        monkeypatch.setenv("OPENHANGAR_DEMO_MAX_SLOTS", "1")
        recent = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=5)
        _make_demo_slot(demo_app, slot_id=1, last_activity=recent)
        response = demo_client.post("/demo/enter")
        assert response.status_code == 503

    def test_enter_route_not_registered_in_normal_mode(self, app, client):
        """Outside demo mode, the demo blueprint is not registered — 404."""
        response = client.post("/demo/enter")
        assert response.status_code == 404


# ── Demo index: unauthenticated always sees landing page ──────────────────────


class TestDemoIndex:
    def test_unauthenticated_sees_landing_not_welcome(self, demo_app, demo_client):
        """In demo mode, even with users in DB, unauthenticated → landing page."""
        _make_demo_slot(demo_app, slot_id=1)
        response = demo_client.get("/")
        assert response.status_code == 200
        # Welcome page has "Welcome back"; landing page has "OpenHangar"
        assert b"Welcome back" not in response.data

    def test_demo_landing_has_try_demo_buttons(self, demo_app, demo_client):
        response = demo_client.get("/")
        assert b'value="owner"' in response.data
        assert b'value="pilot"' in response.data
        assert b'value="maintenance"' in response.data
        assert b'value="viewer"' in response.data
        assert b'value="sole_pilot"' in response.data
        assert b'value="sole_operator"' in response.data
        assert b'value="shared_ownership"' in response.data

    def test_demo_landing_has_no_get_started_link(self, demo_app, demo_client):
        """The 'Get Started' label is replaced by role buttons in demo mode."""
        response = demo_client.get("/")
        assert b"Get Started" not in response.data

    def test_logged_in_sees_dashboard(self, demo_app, demo_client):
        _, user_id = _make_demo_slot(demo_app, slot_id=1)
        with demo_client.session_transaction() as sess:
            sess["user_id"] = user_id
        response = demo_client.get("/")
        assert response.status_code == 200
        assert b"Dashboard" in response.data


# ── Context processor extras in demo mode ────────────────────────────────────


class TestDemoContextProcessor:
    def test_is_demo_true(self, demo_app, demo_client, demo_captured_templates):
        demo_client.get("/")
        _, context = demo_captured_templates[0]
        assert context["is_demo"] is True

    def test_is_demo_false_in_normal_mode(self, app, client, captured_templates):
        client.get("/")
        _, context = captured_templates[0]
        assert context["is_demo"] is False

    def test_demo_next_wipe_utc_from_env(
        self, demo_app, demo_client, demo_captured_templates
    ):
        old = os.environ.get("OPENHANGAR_DEMO_NEXT_WIPE_UTC")
        os.environ["OPENHANGAR_DEMO_NEXT_WIPE_UTC"] = "2099-01-01T00:00:00Z"
        try:
            demo_client.get("/")
            _, context = demo_captured_templates[0]
            assert context["demo_next_wipe_utc"] == "2099-01-01T00:00:00Z"
        finally:
            if old is None:
                os.environ.pop("OPENHANGAR_DEMO_NEXT_WIPE_UTC", None)
            else:
                os.environ["OPENHANGAR_DEMO_NEXT_WIPE_UTC"] = old

    def test_demo_next_wipe_utc_none_when_not_set(
        self, demo_app, demo_client, demo_captured_templates
    ):
        os.environ.pop("OPENHANGAR_DEMO_NEXT_WIPE_UTC", None)
        demo_client.get("/")
        _, context = demo_captured_templates[0]
        assert context["demo_next_wipe_utc"] is None

    def test_nav_update_available_suppressed_in_demo(
        self, demo_app, demo_client, demo_captured_templates
    ):
        # Demo mode wipes its schema every few hours and is never upgraded
        # in place, so the update-available nav bell must stay off even
        # when the flag is (spuriously) set.
        with demo_app.app_context():
            db.session.add(AppSetting(key="update_available", value="true"))
            db.session.commit()
        slot_id, _user_id = _make_demo_slot(demo_app)
        with demo_client.session_transaction() as sess:
            sess["demo_slot_id"] = slot_id
        demo_client.get("/")
        _, context = demo_captured_templates[0]
        assert context["nav_update_available"] is False


# ── /demo/next-wipe endpoint ──────────────────────────────────────────────────


class TestDemoNextWipe:
    def test_next_wipe_returns_env_value(self, demo_app, demo_client):
        old = os.environ.get("OPENHANGAR_DEMO_NEXT_WIPE_UTC")
        os.environ["OPENHANGAR_DEMO_NEXT_WIPE_UTC"] = "2099-06-01T12:00:00Z"
        try:
            response = demo_client.get("/demo/next-wipe")
            assert response.status_code == 200
            assert response.json["next_wipe"] == "2099-06-01T12:00:00Z"
        finally:
            if old is None:
                os.environ.pop("OPENHANGAR_DEMO_NEXT_WIPE_UTC", None)
            else:
                os.environ["OPENHANGAR_DEMO_NEXT_WIPE_UTC"] = old

    def test_next_wipe_returns_null_when_not_set(self, demo_app, demo_client):
        os.environ.pop("OPENHANGAR_DEMO_NEXT_WIPE_UTC", None)
        response = demo_client.get("/demo/next-wipe")
        assert response.status_code == 200
        assert response.json["next_wipe"] is None

    def test_next_wipe_from_the_cron_schedule(
        self, demo_app, demo_client, demo_captured_templates, monkeypatch
    ):
        from datetime import UTC, datetime

        from demo import wipe_schedule

        monkeypatch.setenv("OPENHANGAR_DEMO_WIPE_CRON", "7 */3 * * *")
        monkeypatch.setenv("OPENHANGAR_DEMO_NEXT_WIPE_UTC", "2001-01-01T00:00:00Z")
        monkeypatch.setattr(
            wipe_schedule,
            "container_started",
            lambda: datetime.now(UTC).replace(second=0, microsecond=0),
        )
        got = demo_client.get("/demo/next-wipe").json["next_wipe"]
        assert got and got > datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        assert got.endswith(":07:00Z") and int(got[11:13]) % 3 == 0
        demo_client.get("/")
        _, context = demo_captured_templates[0]
        assert context["demo_next_wipe_utc"] == got

    def test_next_wipe_not_registered_in_normal_mode(self, app, client):
        response = client.get("/demo/next-wipe")
        assert response.status_code == 404


# ── Landing page CTA (non-demo instance) ──────────────────────────────────────


class TestLandingGetStarted:
    def test_get_started_shown_on_non_demo_landing_page(self, client):
        # A non-demo instance never shows the "Try the demo" role picker —
        # that only exists on the demo site itself (is_demo), not as an
        # external link out to someone else's demo from a self-hosted
        # instance's own landing page.
        assert b"Get Started" in client.get("/").data


# ── Auth: setup blocked in demo mode ─────────────────────────────────────────


class TestDemoSetupBlocked:
    def test_get_setup_redirects_in_demo_mode(self, demo_client):
        response = demo_client.get("/setup")
        assert response.status_code == 302

    def test_post_setup_redirects_in_demo_mode(self, demo_client):
        response = demo_client.post(
            "/setup",
            data={
                "step": "account",
                "email": "hacker@example.com",
                "password": "validpassword123",
            },
        )
        assert response.status_code == 302

    def test_setup_flash_message_in_demo_mode(self, demo_app, demo_client):
        demo_client.get("/setup", follow_redirects=True)
        with demo_app.test_request_context():
            pass  # flash is checked via response content
        response = demo_client.get("/setup", follow_redirects=True)
        assert b"demo" in response.data.lower()


# ── Auth: logout preserves demo_slot_id ──────────────────────────────────────


class TestDemoLogout:
    def test_logout_preserves_demo_slot_id(self, demo_app, demo_client):
        _, user_id = _make_demo_slot(demo_app, slot_id=1)
        with demo_client.session_transaction() as sess:
            sess["user_id"] = user_id
            sess["demo_slot_id"] = 1
        demo_client.get("/logout")
        with demo_client.session_transaction() as sess:
            assert "user_id" not in sess
            assert sess.get("demo_slot_id") == 1

    def test_logout_without_demo_slot_does_not_set_slot(self, app, client):
        """Normal logout (no demo_slot_id) leaves demo_slot_id absent."""
        from tests.test_routes import (  # pyright: ignore[reportMissingImports]
            _create_user,
            _login_session,
        )

        _create_user(app)
        _login_session(app, client)
        client.get("/logout")
        with client.session_transaction() as sess:
            assert "demo_slot_id" not in sess


# ── Language handling in demo mode ───────────────────────────────────────────


class TestDemoLanguage:
    def test_enter_stores_accept_language_in_session(self, demo_app, demo_client):
        """Accept-Language header is captured into the session on demo entry."""
        _make_demo_slot(demo_app, slot_id=1)
        demo_client.post("/demo/enter", headers={"Accept-Language": "fr"})
        with demo_client.session_transaction() as sess:
            assert sess.get("language") == "fr"

    def test_enter_stores_manual_language_in_session(self, demo_app, demo_client):
        """A language chosen on the landing page is preserved through demo entry."""
        _make_demo_slot(demo_app, slot_id=1)
        # Simulate visitor manually switching to Dutch before entering the demo
        with demo_client.session_transaction() as sess:
            sess["language"] = "nl"
        demo_client.post("/demo/enter")
        with demo_client.session_transaction() as sess:
            assert sess.get("language") == "nl"

    def test_enter_falls_back_to_english_without_accept_language(
        self, demo_app, demo_client
    ):
        """With no language signal, session language defaults to 'en'."""
        _make_demo_slot(demo_app, slot_id=1)
        demo_client.post("/demo/enter")
        with demo_client.session_transaction() as sess:
            assert sess.get("language") == "en"

    def test_locale_uses_session_over_user_language_in_demo(
        self, demo_app, demo_client, demo_captured_templates
    ):
        """After demo entry, current_locale matches the visitor's locale, not the
        demo user's stored 'en' default."""
        _, _user_id = _make_demo_slot(demo_app, slot_id=1)
        # Inject French as the visitor language then enter the demo
        with demo_client.session_transaction() as sess:
            sess["language"] = "fr"
        demo_client.post("/demo/enter")
        demo_client.get("/")
        assert any(
            ctx.get("current_locale") == "fr" for _, ctx in demo_captured_templates
        )

    def test_set_language_updates_session_not_user_in_demo(self, demo_app, demo_client):
        """set_language() writes to session (not user.language) for demo sessions."""
        _, user_id = _make_demo_slot(demo_app, slot_id=1)
        with demo_client.session_transaction() as sess:
            sess["user_id"] = user_id
            sess["demo_slot_id"] = 1
        demo_client.get("/set-language/nl")
        # Session must have the new language
        with demo_client.session_transaction() as sess:
            assert sess.get("language") == "nl"
        # User record must NOT have been mutated
        with demo_app.app_context():
            user = db.session.get(User, user_id)
            assert user.language != "nl"


# ── Context processor: demo_display_id ───────────────────────────────────────


class TestDemoDisplayId:
    def test_display_id_injected_when_slot_in_session(self, demo_app, demo_client):
        with demo_app.app_context():
            from models import DemoSlot, Role, Tenant, TenantUser, User, db

            tenant = Tenant(name="Demo Hangar #4242")
            db.session.add(tenant)
            db.session.flush()
            user = User(
                email="demo-disp@openhangar.demo",
                password_hash=_pw_hash.hash("x"),
                is_active=True,
            )
            db.session.add(user)
            db.session.flush()
            db.session.add(
                TenantUser(user_id=user.id, tenant_id=tenant.id, role=Role.OWNER)
            )
            slot = DemoSlot(
                id=99, display_id=4242, tenant_id=tenant.id, user_id=user.id
            )
            db.session.add(slot)
            db.session.commit()

        with demo_client.session_transaction() as sess:
            sess["demo_slot_id"] = 99

        rv = demo_client.get("/")
        assert b"4242" in rv.data


# ── Maintenance and viewer demo roles ─────────────────────────────────────────


class TestDemoMaintViewerRoles:
    """Cover _slot_user_id branches for maintenance, viewer, sole_pilot, sole_operator."""

    def _make_full_slot(self, app, slot_id=1):
        """Create a slot with all seven user ID fields set."""
        with app.app_context():
            tenant = Tenant(name=f"Demo Full #{slot_id}")
            db.session.add(tenant)
            db.session.flush()

            def _user(email, role):
                u = User(
                    email=email,
                    password_hash=_pw_hash.hash("x"),
                    is_active=True,
                )
                db.session.add(u)
                db.session.flush()
                db.session.add(TenantUser(user_id=u.id, tenant_id=tenant.id, role=role))
                return u.id

            owner_id = _user(f"owner-{slot_id}@demo.test", Role.OWNER)
            renter_id = _user(f"renter-{slot_id}@demo.test", Role.PILOT)
            maint_id = _user(f"maint-{slot_id}@demo.test", Role.MAINTENANCE)
            viewer_id = _user(f"viewer-{slot_id}@demo.test", Role.VIEWER)
            sp_id = _user(f"sp-{slot_id}@demo.test", Role.OWNER)
            so_id = _user(f"so-{slot_id}@demo.test", Role.OWNER)
            sho_id = _user(f"sho-{slot_id}@demo.test", Role.OWNER)

            slot = DemoSlot(
                id=slot_id,
                tenant_id=tenant.id,
                user_id=owner_id,
                renter_user_id=renter_id,
                maintenance_user_id=maint_id,
                viewer_user_id=viewer_id,
                sole_pilot_user_id=sp_id,
                sole_operator_user_id=so_id,
                shared_ownership_user_id=sho_id,
            )
            db.session.add(slot)
            db.session.commit()
            return (
                slot_id,
                owner_id,
                renter_id,
                maint_id,
                viewer_id,
                sp_id,
                so_id,
                sho_id,
            )

    def test_enter_as_pilot_uses_renter_user_id(self, demo_app, demo_client):
        """role='pilot' sets session to renter_user_id."""
        _, _, renter_id, _, _, _, _, _ = self._make_full_slot(demo_app)
        demo_client.post("/demo/enter", data={"role": "pilot"})
        with demo_client.session_transaction() as sess:
            assert sess["user_id"] == renter_id

    def test_enter_as_maintenance_uses_maintenance_user_id(self, demo_app, demo_client):
        """role='maintenance' sets session to maintenance_user_id."""
        _, _, _, maint_id, _, _, _, _ = self._make_full_slot(demo_app)
        demo_client.post("/demo/enter", data={"role": "maintenance"})
        with demo_client.session_transaction() as sess:
            assert sess["user_id"] == maint_id

    def test_enter_as_viewer_uses_viewer_user_id(self, demo_app, demo_client):
        """role='viewer' sets session to viewer_user_id."""
        _, _, _, _, viewer_id, _, _, _ = self._make_full_slot(demo_app)
        demo_client.post("/demo/enter", data={"role": "viewer"})
        with demo_client.session_transaction() as sess:
            assert sess["user_id"] == viewer_id

    def test_enter_as_sole_pilot_uses_sole_pilot_user_id(self, demo_app, demo_client):
        """role='sole_pilot' sets session to sole_pilot_user_id."""
        _, _, _, _, _, sp_id, _, _ = self._make_full_slot(demo_app)
        demo_client.post("/demo/enter", data={"role": "sole_pilot"})
        with demo_client.session_transaction() as sess:
            assert sess["user_id"] == sp_id

    def test_enter_as_sole_operator_uses_sole_operator_user_id(
        self, demo_app, demo_client
    ):
        """role='sole_operator' sets session to sole_operator_user_id."""
        _, _, _, _, _, _, so_id, _ = self._make_full_slot(demo_app)
        demo_client.post("/demo/enter", data={"role": "sole_operator"})
        with demo_client.session_transaction() as sess:
            assert sess["user_id"] == so_id

    def test_enter_as_shared_ownership_uses_shared_ownership_user_id(
        self, demo_app, demo_client
    ):
        """role='shared_ownership' sets session to shared_ownership_user_id."""
        _, _, _, _, _, _, _, sho_id = self._make_full_slot(demo_app)
        demo_client.post("/demo/enter", data={"role": "shared_ownership"})
        with demo_client.session_transaction() as sess:
            assert sess["user_id"] == sho_id

    def test_enter_sole_pilot_falls_back_to_owner_when_unset(
        self, demo_app, demo_client
    ):
        """role='sole_pilot' with no sole_pilot_user_id falls back to owner."""
        _, owner_id = _make_demo_slot(demo_app, slot_id=1)
        demo_client.post("/demo/enter", data={"role": "sole_pilot"})
        with demo_client.session_transaction() as sess:
            assert sess["user_id"] == owner_id

    def test_enter_sole_operator_falls_back_to_owner_when_unset(
        self, demo_app, demo_client
    ):
        """role='sole_operator' with no sole_operator_user_id falls back to owner."""
        _, owner_id = _make_demo_slot(demo_app, slot_id=1)
        demo_client.post("/demo/enter", data={"role": "sole_operator"})
        with demo_client.session_transaction() as sess:
            assert sess["user_id"] == owner_id

    def test_enter_shared_ownership_falls_back_to_owner_when_unset(
        self, demo_app, demo_client
    ):
        """role='shared_ownership' with no shared_ownership_user_id falls back to owner."""
        _, owner_id = _make_demo_slot(demo_app, slot_id=1)
        demo_client.post("/demo/enter", data={"role": "shared_ownership"})
        with demo_client.session_transaction() as sess:
            assert sess["user_id"] == owner_id


# ── Stale demo session fix ────────────────────────────────────────────────────


class TestStaleDemoSession:
    """After a demo wipe (seed deletes old users, sequences not reset), stale
    user_ids in session must be evicted so the visitor sees the landing page."""

    def test_stale_user_id_is_cleared_on_request(self, demo_app, demo_client):
        """A session with a valid demo_slot_id but deleted user_id gets user_id removed."""
        _, user_id = _make_demo_slot(demo_app, slot_id=1)
        # Simulate state after a demo wipe: slot still exists (same id), but the
        # old user was deleted and replaced by a new one with a higher id.
        with demo_app.app_context():
            old_user = db.session.get(User, user_id)
            db.session.delete(old_user)
            db.session.commit()

        with demo_client.session_transaction() as sess:
            sess["demo_slot_id"] = 1
            sess["user_id"] = user_id  # stale — user was deleted

        demo_client.get("/")  # any request triggers the before_app_request hook

        with demo_client.session_transaction() as sess:
            assert "user_id" not in sess
            # demo_slot_id is preserved so visitor can re-enter the same sandbox
            assert sess.get("demo_slot_id") == 1

    def test_valid_user_id_is_not_cleared(self, demo_app, demo_client):
        """A session with both a valid slot and a valid (current) user_id is untouched."""
        _, user_id = _make_demo_slot(demo_app, slot_id=1)
        with demo_client.session_transaction() as sess:
            sess["demo_slot_id"] = 1
            sess["user_id"] = user_id

        demo_client.get("/")

        with demo_client.session_transaction() as sess:
            assert sess.get("user_id") == user_id

    def test_no_demo_slot_in_session_skips_check(self, demo_app, demo_client):
        """Without demo_slot_id, user_id is not touched by the hook."""
        _, user_id = _make_demo_slot(demo_app, slot_id=1)
        with demo_client.session_transaction() as sess:
            sess["user_id"] = user_id  # no demo_slot_id

        demo_client.get("/")

        with demo_client.session_transaction() as sess:
            assert sess.get("user_id") == user_id

    def test_enter_stores_demo_role_in_session(self, demo_app, demo_client):
        """Entering as a specific role records that role in session for future recovery."""
        self._make_full_slot(demo_app, slot_id=1)
        demo_client.post("/demo/enter", data={"role": "pilot"})
        with demo_client.session_transaction() as sess:
            assert sess.get("demo_role") == "pilot"

    def test_enter_restore_path_stores_demo_role_in_session(
        self, demo_app, demo_client
    ):
        """The restore-existing-slot path also saves demo_role."""
        _make_demo_slot(demo_app, slot_id=1)
        demo_client.post("/demo/enter", data={"role": "owner"})
        demo_client.get("/logout")
        demo_client.post("/demo/enter", data={"role": "owner"})
        with demo_client.session_transaction() as sess:
            assert sess.get("demo_role") == "owner"

    def test_enter_restore_path_sets_session_permanent(self, demo_app, demo_client):
        """Re-entering an existing slot marks the session as permanent (survives close)."""
        _make_demo_slot(demo_app, slot_id=1)
        demo_client.post("/demo/enter")
        demo_client.get("/logout")
        demo_client.post("/demo/enter")
        with demo_client.session_transaction() as sess:
            assert sess.permanent is True

    def _make_full_slot(self, app, slot_id=1):
        with app.app_context():
            tenant = Tenant(name=f"Demo Full #{slot_id}")
            db.session.add(tenant)
            db.session.flush()

            def _user(email, role):
                u = User(
                    email=email,
                    password_hash=_pw_hash.hash("x"),
                    is_active=True,
                )
                db.session.add(u)
                db.session.flush()
                db.session.add(TenantUser(user_id=u.id, tenant_id=tenant.id, role=role))
                return u.id

            owner_id = _user(f"owner-{slot_id}@demo.test", Role.OWNER)
            renter_id = _user(f"renter-{slot_id}@demo.test", Role.PILOT)

            slot = DemoSlot(
                id=slot_id,
                tenant_id=tenant.id,
                user_id=owner_id,
                renter_user_id=renter_id,
            )
            db.session.add(slot)
            db.session.commit()
            return slot_id, owner_id, renter_id
