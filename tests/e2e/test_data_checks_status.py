"""Data checks page: while a check runs in the background, the page asks
whether it is done (data_checks_status.js). Done within about a second, the
page reloads itself; done later, the banner says so instead."""

import os

import pytest
from playwright.sync_api import expect
from services import data_check_runner  # pyright: ignore[reportMissingImports]

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        bool(os.environ.get("E2E_BASE_URL")),
        reason="the job status fixture patches the in-process Flask server",
    ),
]


@pytest.fixture
def job(monkeypatch):
    """What the data-check status says, set by the test."""
    state = {"status": "running"}
    monkeypatch.setattr(data_check_runner, "status", lambda _tid: state["status"])
    # No real job: the page would otherwise start one and wait for it.
    monkeypatch.setattr(data_check_runner, "start", lambda *_a, **_k: True)
    return state


def _open(page, live_server_url):
    page.goto(f"{live_server_url}/config/data-checks")
    expect(page.locator("#data-checks-running")).to_be_visible()
    page.evaluate("window.__beforeReload = true")


def test_a_check_done_at_once_reloads_the_page(logged_in_page, live_server_url, job):
    _open(logged_in_page, live_server_url)
    job["status"] = "completed"
    # Reloaded: the banner is gone and so is what this page load set.
    expect(logged_in_page.locator("#data-checks-running")).to_have_count(0)
    assert logged_in_page.evaluate("window.__beforeReload === undefined")


def test_a_longer_check_says_it_is_done_without_reloading(
    logged_in_page, live_server_url, job
):
    _open(logged_in_page, live_server_url)
    logged_in_page.wait_for_timeout(2000)  # past the quick-reload window
    job["status"] = "completed"
    banner = logged_in_page.locator("#data-checks-running")
    expect(banner).to_contain_text("Data checks are done.", timeout=8000)
    expect(banner.locator("a")).to_have_text("Show the new results")
    assert logged_in_page.evaluate("window.__beforeReload === true")
