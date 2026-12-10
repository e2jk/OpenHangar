"""
Tests for the one-click upgrade feature in app/config/routes.py:
  - index() upgrade_active context flag (line 312)
  - trigger_upgrade() POST route (lines 544-568)
  - upgrade_status() GET route (lines 573-601)
"""

import json
import os
import tempfile
from unittest.mock import MagicMock, patch

import pw_hash as _pw_hash  # pyright: ignore[reportMissingImports]
from models import (  # pyright: ignore[reportMissingImports]
    AppSetting,
    Role,
    Tenant,
    TenantUser,
    User,
    db,
)

# ── Helpers ───────────────────────────────────────────────────────────────────


def _setup_admin(app, is_instance_admin=True):
    """Create a tenant ADMIN; instance-admin by default since trigger-upgrade
    and upgrade-status are instance-admin-only (N-27)."""
    with app.app_context():
        tenant = Tenant(name="Test Hangar")
        db.session.add(tenant)
        db.session.flush()
        user = User(
            email="admin@upgrade.test",
            password_hash=_pw_hash.hash("pw"),
            is_active=True,
            is_instance_admin=is_instance_admin,
        )
        db.session.add(user)
        db.session.flush()
        db.session.add(
            TenantUser(user_id=user.id, tenant_id=tenant.id, role=Role.ADMIN)
        )
        db.session.commit()
        return user.id


def _login(client, uid):
    with client.session_transaction() as sess:
        sess["user_id"] = uid


# ── index() upgrade_active flag ───────────────────────────────────────────────


class TestUpgradeActiveFlag:
    def test_upgrade_active_false_when_dir_empty(self, app, client, captured_templates):
        uid = _setup_admin(app)
        _login(client, uid)
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.dict("os.environ", {"OPENHANGAR_UPGRADE_DIR": tmpdir}),
        ):
            resp = client.get("/config/")
        assert resp.status_code == 200
        ctx = captured_templates[-1][1]
        assert ctx["upgrade_active"] is False
        assert ctx["upgrade_dir_enabled"] is True

    def test_upgrade_active_true_when_trigger_exists(
        self, app, client, captured_templates
    ):
        uid = _setup_admin(app)
        _login(client, uid)
        with tempfile.TemporaryDirectory() as tmpdir:
            open(os.path.join(tmpdir, "trigger"), "w").close()
            with patch.dict("os.environ", {"OPENHANGAR_UPGRADE_DIR": tmpdir}):
                resp = client.get("/config/")
        assert resp.status_code == 200
        ctx = captured_templates[-1][1]
        assert ctx["upgrade_active"] is True

    def test_upgrade_active_true_when_running_exists(
        self, app, client, captured_templates
    ):
        uid = _setup_admin(app)
        _login(client, uid)
        with tempfile.TemporaryDirectory() as tmpdir:
            open(os.path.join(tmpdir, "trigger.running"), "w").close()
            with patch.dict("os.environ", {"OPENHANGAR_UPGRADE_DIR": tmpdir}):
                resp = client.get("/config/")
        assert resp.status_code == 200
        ctx = captured_templates[-1][1]
        assert ctx["upgrade_active"] is True


# ── index() auto_upgrade_enabled flag ─────────────────────────────────────────


class TestLauncherNotice:
    """The config page asks for the one-time cron update until the host's
    openhangar-launcher.sh renews its marker in the upgrade folder."""

    def _page(self, app, client, tmpdir):
        uid = _setup_admin(app)
        _login(client, uid)
        with patch.dict("os.environ", {"OPENHANGAR_UPGRADE_DIR": tmpdir}):
            return client.get("/config/").data.decode()

    def test_notice_without_a_launcher(self, app, client):
        with tempfile.TemporaryDirectory() as tmpdir:
            assert "openhangar-launcher.sh" in self._page(app, client, tmpdir)

    def test_no_notice_with_a_recent_launcher(self, app, client):
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "launcher.seen"), "w") as fh:
                fh.write("2026-11-25T12:00:00Z\n")
            assert "openhangar-launcher.sh" not in self._page(app, client, tmpdir)

    def test_notice_when_the_launcher_stopped_running(self, app, client):
        import time

        with tempfile.TemporaryDirectory() as tmpdir:
            marker = os.path.join(tmpdir, "launcher.seen")
            with open(marker, "w") as fh:
                fh.write("old\n")
            old = time.time() - 3600
            os.utime(marker, (old, old))
            assert "openhangar-launcher.sh" in self._page(app, client, tmpdir)


class TestAutoUpgradeIndicator:
    def test_disabled_by_default(self, app, client, captured_templates):
        uid = _setup_admin(app)
        _login(client, uid)
        with patch.dict("os.environ", {}, clear=False):
            os.environ.pop("OPENHANGAR_AUTO_UPGRADE", None)
            resp = client.get("/config/")
        assert resp.status_code == 200
        ctx = captured_templates[-1][1]
        assert ctx["auto_upgrade_enabled"] is False
        assert b"Auto-upgrade: on" not in resp.data

    def test_enabled_shows_badge(self, app, client, captured_templates):
        uid = _setup_admin(app)
        _login(client, uid)
        with patch.dict("os.environ", {"OPENHANGAR_AUTO_UPGRADE": "true"}):
            resp = client.get("/config/")
        assert resp.status_code == 200
        ctx = captured_templates[-1][1]
        assert ctx["auto_upgrade_enabled"] is True
        assert b"Auto-upgrade: on" in resp.data

    def test_invalid_value_falls_back_to_disabled(
        self, app, client, captured_templates
    ):
        """index() must still render (not 500) if OPENHANGAR_AUTO_UPGRADE is
        set to something invalid after startup validation already passed —
        e.g. an operator edits the env file without restarting."""
        uid = _setup_admin(app)
        _login(client, uid)
        with patch.dict("os.environ", {"OPENHANGAR_AUTO_UPGRADE": "not-a-bool"}):
            resp = client.get("/config/")
        assert resp.status_code == 200
        ctx = captured_templates[-1][1]
        assert ctx["auto_upgrade_enabled"] is False
        assert b"Auto-upgrade: on" not in resp.data


# ── trigger_upgrade() ─────────────────────────────────────────────────────────


class TestTriggerUpgrade:
    def test_requires_login(self, app, client):
        resp = client.post("/config/trigger-upgrade", follow_redirects=False)
        assert resp.status_code == 302
        assert "/login" in resp.headers["Location"]

    def test_forbidden_for_non_instance_admin(self, app, client):
        """Tenant ADMIN without instance-admin flag cannot trigger a global upgrade (N-27)."""
        uid = _setup_admin(app, is_instance_admin=False)
        _login(client, uid)
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.dict("os.environ", {"OPENHANGAR_UPGRADE_DIR": tmpdir}),
        ):
            resp = client.post("/config/trigger-upgrade")
        assert resp.status_code == 403

    def test_returns_404_when_upgrade_dir_not_set(self, app, client):
        uid = _setup_admin(app)
        _login(client, uid)
        with patch.dict("os.environ", {}, clear=False):
            os.environ.pop("OPENHANGAR_UPGRADE_DIR", None)
            resp = client.post("/config/trigger-upgrade")
        assert resp.status_code == 404

    def test_flashes_warning_when_already_running(self, app, client):
        uid = _setup_admin(app)
        _login(client, uid)
        with tempfile.TemporaryDirectory() as tmpdir:
            open(os.path.join(tmpdir, "trigger.running"), "w").close()
            with patch.dict("os.environ", {"OPENHANGAR_UPGRADE_DIR": tmpdir}):
                resp = client.post("/config/trigger-upgrade")
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/config/")
        with client.session_transaction() as sess:
            flashes = sess.get("_flashes", [])
        assert any("already in progress" in msg for _, msg in flashes)

    def test_flashes_info_when_already_triggered(self, app, client):
        uid = _setup_admin(app)
        _login(client, uid)
        with tempfile.TemporaryDirectory() as tmpdir:
            open(os.path.join(tmpdir, "trigger"), "w").close()
            with patch.dict("os.environ", {"OPENHANGAR_UPGRADE_DIR": tmpdir}):
                resp = client.post("/config/trigger-upgrade")
        assert resp.status_code == 302
        with client.session_transaction() as sess:
            flashes = sess.get("_flashes", [])
        assert any("already triggered" in msg for _, msg in flashes)

    def test_creates_trigger_file_on_happy_path(self, app, client):
        uid = _setup_admin(app)
        _login(client, uid)
        fake_record = MagicMock(filename="openhangar_backup_fake.zip.enc")
        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                patch.dict("os.environ", {"OPENHANGAR_UPGRADE_DIR": tmpdir}),
                patch("config.routes.run_backup", return_value=fake_record),
            ):
                resp = client.post("/config/trigger-upgrade")
            trigger_path = os.path.join(tmpdir, "trigger")
            assert resp.status_code == 302
            assert os.path.exists(trigger_path)
            with open(trigger_path) as fh:
                data = json.load(fh)
        assert data["triggered_by"] == "admin@upgrade.test"
        assert "triggered_at" in data

    def test_flashes_success_on_happy_path(self, app, client):
        uid = _setup_admin(app)
        _login(client, uid)
        fake_record = MagicMock(filename="openhangar_backup_fake.zip.enc")
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.dict("os.environ", {"OPENHANGAR_UPGRADE_DIR": tmpdir}),
            patch("config.routes.run_backup", return_value=fake_record),
        ):
            client.post("/config/trigger-upgrade")
        with client.session_transaction() as sess:
            flashes = sess.get("_flashes", [])
        assert any("restart shortly" in msg for _, msg in flashes)
        assert any("Backup created" in msg for _, msg in flashes)

    def test_calls_run_backup_before_writing_trigger_file(self, app, client):
        uid = _setup_admin(app)
        _login(client, uid)
        fake_record = MagicMock(filename="openhangar_backup_fake.zip.enc")
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.dict("os.environ", {"OPENHANGAR_UPGRADE_DIR": tmpdir}),
            patch("config.routes.run_backup", return_value=fake_record) as mock_backup,
        ):
            client.post("/config/trigger-upgrade")
        assert mock_backup.called

    def test_backup_failure_blocks_upgrade_and_flashes(self, app, client):
        uid = _setup_admin(app)
        _login(client, uid)
        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                patch.dict("os.environ", {"OPENHANGAR_UPGRADE_DIR": tmpdir}),
                patch(
                    "config.routes.run_backup",
                    side_effect=RuntimeError("disk full"),
                ),
            ):
                resp = client.post("/config/trigger-upgrade")
            trigger_path = os.path.join(tmpdir, "trigger")
            assert resp.status_code == 302
            assert not os.path.exists(trigger_path)
        with client.session_transaction() as sess:
            flashes = sess.get("_flashes", [])
        assert any(
            "backup failed" in msg.lower() and "not triggered" in msg.lower()
            for _, msg in flashes
        )


# ── upgrade_status() ──────────────────────────────────────────────────────────


class TestUpgradeStatus:
    def test_requires_login(self, app, client):
        resp = client.get("/config/upgrade-status", follow_redirects=False)
        assert resp.status_code == 302
        assert "/login" in resp.headers["Location"]

    def test_forbidden_for_non_instance_admin(self, app, client):
        """Tenant ADMIN without instance-admin flag cannot poll upgrade status (N-27)."""
        uid = _setup_admin(app, is_instance_admin=False)
        _login(client, uid)
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.dict("os.environ", {"OPENHANGAR_UPGRADE_DIR": tmpdir}),
        ):
            resp = client.get("/config/upgrade-status")
        assert resp.status_code == 403

    def test_returns_404_when_upgrade_dir_not_set(self, app, client):
        uid = _setup_admin(app)
        _login(client, uid)
        with patch.dict("os.environ", {}, clear=False):
            os.environ.pop("OPENHANGAR_UPGRADE_DIR", None)
            resp = client.get("/config/upgrade-status")
        assert resp.status_code == 404

    def test_done_returns_status_and_removes_file(self, app, client):
        uid = _setup_admin(app)
        _login(client, uid)
        with tempfile.TemporaryDirectory() as tmpdir:
            done_path = os.path.join(tmpdir, "trigger.done")
            open(done_path, "w").close()
            with patch.dict("os.environ", {"OPENHANGAR_UPGRADE_DIR": tmpdir}):
                resp = client.get("/config/upgrade-status")
            assert resp.status_code == 200
            assert resp.get_json() == {"status": "done", "version": "development"}
            assert not os.path.exists(done_path)

    def test_failed_returns_status_message_and_removes_file(self, app, client):
        uid = _setup_admin(app)
        _login(client, uid)
        with tempfile.TemporaryDirectory() as tmpdir:
            failed_path = os.path.join(tmpdir, "trigger.failed")
            with open(failed_path, "w") as fh:
                fh.write("docker pull failed")
            with patch.dict("os.environ", {"OPENHANGAR_UPGRADE_DIR": tmpdir}):
                resp = client.get("/config/upgrade-status")
            assert resp.status_code == 200
            data = resp.get_json()
            assert data["status"] == "failed"
            assert data["message"] == "docker pull failed"
            assert data["version"] == "development"
            assert not os.path.exists(failed_path)

    def test_running_returns_in_progress(self, app, client):
        uid = _setup_admin(app)
        _login(client, uid)
        with tempfile.TemporaryDirectory() as tmpdir:
            open(os.path.join(tmpdir, "trigger.running"), "w").close()
            with patch.dict("os.environ", {"OPENHANGAR_UPGRADE_DIR": tmpdir}):
                resp = client.get("/config/upgrade-status")
        assert resp.status_code == 200
        assert resp.get_json() == {"status": "in-progress", "version": "development"}

    def test_trigger_returns_triggered(self, app, client):
        uid = _setup_admin(app)
        _login(client, uid)
        with tempfile.TemporaryDirectory() as tmpdir:
            open(os.path.join(tmpdir, "trigger"), "w").close()
            with patch.dict("os.environ", {"OPENHANGAR_UPGRADE_DIR": tmpdir}):
                resp = client.get("/config/upgrade-status")
        assert resp.status_code == 200
        assert resp.get_json() == {"status": "triggered", "version": "development"}

    def test_idle_reports_current_openhangar_version(self, app, client):
        """The client relies on this field to detect the new container is
        already answering, independent of which trigger.* file this
        particular poll happened to observe."""
        uid = _setup_admin(app)
        _login(client, uid)
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.dict(
                "os.environ",
                {"OPENHANGAR_UPGRADE_DIR": tmpdir, "OPENHANGAR_VERSION": "1.2.3"},
            ),
        ):
            resp = client.get("/config/upgrade-status")
        assert resp.status_code == 200
        assert resp.get_json() == {"status": "idle", "version": "1.2.3"}

    def test_no_files_returns_idle(self, app, client):
        uid = _setup_admin(app)
        _login(client, uid)
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.dict("os.environ", {"OPENHANGAR_UPGRADE_DIR": tmpdir}),
        ):
            resp = client.get("/config/upgrade-status")
        assert resp.status_code == 200
        assert resp.get_json() == {"status": "idle", "version": "development"}

    def test_done_oserror_on_remove_still_returns_done(self, app, client):
        uid = _setup_admin(app)
        _login(client, uid)
        with tempfile.TemporaryDirectory() as tmpdir:
            done_path = os.path.join(tmpdir, "trigger.done")
            open(done_path, "w").close()
            with (
                patch.dict("os.environ", {"OPENHANGAR_UPGRADE_DIR": tmpdir}),
                patch("os.remove", side_effect=OSError("permission denied")),
            ):
                resp = client.get("/config/upgrade-status")
        assert resp.status_code == 200
        assert resp.get_json() == {"status": "done", "version": "development"}

    def test_failed_oserror_on_read_returns_empty_message(self, app, client):
        uid = _setup_admin(app)
        _login(client, uid)
        with tempfile.TemporaryDirectory() as tmpdir:
            failed_path = os.path.join(tmpdir, "trigger.failed")
            open(failed_path, "w").close()
            with (
                patch.dict("os.environ", {"OPENHANGAR_UPGRADE_DIR": tmpdir}),
                patch("builtins.open", side_effect=OSError("permission denied")),
            ):
                resp = client.get("/config/upgrade-status")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["status"] == "failed"
        assert data["message"] == ""


# ── _record_last_upgrade / last_upgrade_at persistence ─────────────────────────


class TestRecordLastUpgrade:
    def test_returns_false_and_does_nothing_when_no_done_file(self, app):
        from config.routes import _record_last_upgrade

        with tempfile.TemporaryDirectory() as tmpdir, app.app_context():
            assert _record_last_upgrade(tmpdir) is False
            assert db.session.get(AppSetting, "last_upgrade_at") is None

    def test_persists_timestamp_from_done_file_and_removes_it(self, app):
        from config.routes import _record_last_upgrade

        with tempfile.TemporaryDirectory() as tmpdir:
            done_path = os.path.join(tmpdir, "trigger.done")
            with open(done_path, "w") as fh:
                fh.write("ok 2026-09-10T04:37:12Z")
            with app.app_context():
                assert _record_last_upgrade(tmpdir) is True
                setting = db.session.get(AppSetting, "last_upgrade_at")
                assert setting is not None
                assert setting.value == "2026-09-10T04:37:12Z"
            assert not os.path.exists(done_path)

    def test_falls_back_to_now_when_content_unparseable(self, app):
        """A blank/malformed marker (e.g. a stale one from an older
        upgrade.sh) still gets recorded rather than left silently unset."""
        from config.routes import _record_last_upgrade

        with tempfile.TemporaryDirectory() as tmpdir:
            open(os.path.join(tmpdir, "trigger.done"), "w").close()
            with app.app_context():
                assert _record_last_upgrade(tmpdir) is True
                setting = db.session.get(AppSetting, "last_upgrade_at")
                assert setting is not None
                assert setting.value  # some ISO timestamp, not empty/None


class TestUpgradeStatusRecordsLastUpgrade:
    def test_done_status_persists_last_upgrade_at(self, app, client):
        uid = _setup_admin(app)
        _login(client, uid)
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "trigger.done"), "w") as fh:
                fh.write("ok 2026-09-10T04:37:12Z")
            with patch.dict("os.environ", {"OPENHANGAR_UPGRADE_DIR": tmpdir}):
                resp = client.get("/config/upgrade-status")
            assert resp.status_code == 200
            assert resp.get_json()["status"] == "done"
        with app.app_context():
            setting = db.session.get(AppSetting, "last_upgrade_at")
            assert setting is not None
            assert setting.value == "2026-09-10T04:37:12Z"


class TestConfigPageRecordsLastUpgrade:
    """The unattended auto-upgrade case: nobody's browser was polling
    /upgrade-status when the upgrade finished, so /config's own page load
    must be the one that eventually picks up the trigger.done marker."""

    def test_visiting_config_consumes_done_marker(self, app, client):
        uid = _setup_admin(app)
        _login(client, uid)
        with tempfile.TemporaryDirectory() as tmpdir:
            done_path = os.path.join(tmpdir, "trigger.done")
            with open(done_path, "w") as fh:
                fh.write("ok 2026-09-10T04:37:12Z")
            with patch.dict("os.environ", {"OPENHANGAR_UPGRADE_DIR": tmpdir}):
                resp = client.get("/config/")
            assert resp.status_code == 200
            assert not os.path.exists(done_path)
        with app.app_context():
            setting = db.session.get(AppSetting, "last_upgrade_at")
            assert setting is not None
            assert setting.value == "2026-09-10T04:37:12Z"

    def test_last_upgrade_at_in_context_after_recorded(
        self, app, client, captured_templates
    ):
        with app.app_context():
            db.session.add(
                AppSetting(key="last_upgrade_at", value="2026-09-09T00:00:00Z")
            )
            db.session.commit()
        uid = _setup_admin(app)
        _login(client, uid)
        resp = client.get("/config/")
        assert resp.status_code == 200
        ctx = captured_templates[-1][1]
        assert ctx["last_upgrade_at"] == "2026-09-09T00:00:00Z"
        assert b"2026-09-09T00:00:00Z" in resp.data

    def test_last_upgrade_at_none_when_never_recorded(
        self, app, client, captured_templates
    ):
        uid = _setup_admin(app)
        _login(client, uid)
        resp = client.get("/config/")
        assert resp.status_code == 200
        ctx = captured_templates[-1][1]
        assert ctx["last_upgrade_at"] is None


def test_database_superuser_warning_is_instance_admin_only(app, client):
    instance_admin = _setup_admin(app)
    with app.app_context():
        tenant_admin = User(
            email="tenant-admin@upgrade.test",
            password_hash=_pw_hash.hash("test"),
            is_active=True,
        )
        tenant_id = TenantUser.query.filter_by(user_id=instance_admin).one().tenant_id
        db.session.add(tenant_admin)
        db.session.flush()
        db.session.add(
            TenantUser(user_id=tenant_admin.id, tenant_id=tenant_id, role=Role.ADMIN)
        )
        db.session.commit()
        tenant_admin_id = tenant_admin.id
        original_execute = db.session.execute

        def execute(statement, *args, **kwargs):
            if (
                str(statement)
                == "SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
            ):
                return MagicMock(**{"scalar_one.return_value": True})
            return original_execute(statement, *args, **kwargs)

        with (
            patch.object(db.engine.dialect, "name", "postgresql"),
            patch.object(db.session, "execute", side_effect=execute),
        ):
            _login(client, instance_admin)
            assert b"Move to a limited database login" in client.get("/config/").data
            _login(client, tenant_admin_id)
            assert (
                b"Move to a limited database login" not in client.get("/config/").data
            )
