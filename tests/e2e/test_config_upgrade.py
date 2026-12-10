"""A confirmed configuration upgrade survives an unverified proxy response."""

import os
from threading import Event
from types import SimpleNamespace

import pytest
from playwright.sync_api import expect

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        bool(os.environ.get("E2E_BASE_URL")),
        reason="changes the in-process Flask server during an upgrade",
    ),
]


def test_upgrade_confirmation_and_restart(
    logged_in_page, live_server_url, live_app, tmp_path, monkeypatch
):
    page = logged_in_page
    backup_started = Event()
    backup_ready = Event()
    proxy = Event()
    proxy_answered = Event()

    def backup():
        backup_started.set()
        assert backup_ready.wait(15)
        return SimpleNamespace(filename="test-backup.sql")

    wsgi_app = live_app.wsgi_app

    def during_replacement(environ, start_response):
        if proxy.is_set() and environ["PATH_INFO"] == "/config/upgrade-status":
            proxy_answered.set()
            start_response("404 Not Found", [("Content-Type", "text/plain")])
            return [b"Proxy router is restarting"]
        return wsgi_app(environ, start_response)

    monkeypatch.setattr(live_app, "wsgi_app", during_replacement)
    monkeypatch.setattr("config.routes.run_backup", backup)
    monkeypatch.setattr("utils.check_update_available", lambda: True)
    monkeypatch.setenv("OPENHANGAR_UPGRADE_DIR", str(tmp_path))
    monkeypatch.setenv("OPENHANGAR_VERSION", "v99.1.0")
    (tmp_path / "launcher.seen").touch()

    page.goto(f"{live_server_url}/config/")
    # Replacing a form without replacing the shared modal must keep the new
    # handler and the existing Confirm button on the same pending submission.
    page.evaluate("""() => {
        const original = document.querySelector('[data-upgrade-submit]');
        const replacement = original.cloneNode(true);
        original.replaceWith(replacement);
        htmx.process(replacement);
        _ohInit();
    }""")
    page.get_by_role("button", name="Upgrade now").click()
    expect(page.locator("#oh-confirm-modal")).to_be_visible()
    proxy.set()
    try:
        page.locator("#oh-confirm-modal-confirm").click()
        assert backup_started.wait(5)
        expect(
            page.get_by_role("button", name="Creating pre-upgrade backup…")
        ).to_be_disabled()
    finally:
        backup_ready.set()

    expect(page.get_by_text("Upgrade in progress", exact=True)).to_be_visible()
    assert proxy_answered.wait(5)
    assert page.evaluate("""async () => {
        const scope = OhOfflineIdentity.scope();
        try { await OhOfflineIdentity.fetch('/config/upgrade-status'); }
        catch (error) {
            return error.message === 'offline-unverified-response' &&
                scope && OhOfflineIdentity.scope() === scope;
        }
        return false;
    }""")
    expect(page.locator("#build-version")).to_have_text("v99.1.0")
    expect(page.get_by_text("Upgrade in progress", exact=True)).to_be_visible()
    monkeypatch.setenv("OPENHANGAR_VERSION", "v99.2.0")
    (tmp_path / "trigger").unlink()
    proxy.clear()
    expect(page.locator("#build-version")).to_have_text("v99.2.0", timeout=15000)
    expect(page.get_by_role("heading", name="Configuration")).to_be_visible()
