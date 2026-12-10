"""After an upgrade, a tab opened before it loads its next page in full
instead of swapping only the body (assets_version.js), so the new styles
and scripts apply. Simulated by changing the in-process app's version."""

import os

import pytest
from playwright.sync_api import expect

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        bool(os.environ.get("E2E_BASE_URL")),
        reason="changes the version of the in-process Flask server",
    ),
]


@pytest.fixture
def assets_version(live_app):
    old = live_app.config["OH_ASSETS_VERSION"]
    yield live_app.config
    live_app.config["OH_ASSETS_VERSION"] = old


def _mark(page):
    page.evaluate("window.__sameDocument = true")


def _same_document(page):
    return page.evaluate("window.__sameDocument === true")


def test_a_boosted_click_stays_a_swap_while_the_version_is_the_same(
    logged_in_page, live_server_url, assets_version
):
    logged_in_page.goto(f"{live_server_url}/maintenance")
    _mark(logged_in_page)
    logged_in_page.locator('a.nav-link[href^="/config/"]').first.click()
    expect(logged_in_page).to_have_url(f"{live_server_url}/config/")
    assert _same_document(logged_in_page)


def test_after_an_upgrade_the_next_page_loads_in_full(
    logged_in_page, live_server_url, assets_version
):
    logged_in_page.goto(f"{live_server_url}/maintenance")
    _mark(logged_in_page)
    assets_version["OH_ASSETS_VERSION"] = "upgraded"
    logged_in_page.locator('a.nav-link[href^="/config/"]').first.click()
    expect(logged_in_page.locator('meta[name="oh-assets"]')).to_have_attribute(
        "content", "upgraded"
    )
    expect(logged_in_page).to_have_url(f"{live_server_url}/config/")
    assert not _same_document(logged_in_page)
