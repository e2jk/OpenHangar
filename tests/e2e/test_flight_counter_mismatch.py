"""Counters and clock times that disagree on the flight form (#866): Save is
held back until "save anyway" is ticked, instead of being blocked."""

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.e2e


def test_mismatch_asks_for_confirmation_instead_of_blocking(
    logged_in_page, live_server_url, seed
):
    page = logged_in_page
    page.goto(f"{live_server_url}/flights/new?aircraft_id={seed['ac_flt']}")
    if page.locator("#engine_time_counter_start").count() == 0:
        pytest.skip("this aircraft's form has no engine counters")

    submit = page.locator("#flight-form-submit")
    group = page.locator("#confirm-mismatch-group")
    confirm = page.locator("#confirm_mismatch")
    expect(group).to_be_hidden()

    # 1.8 h on the engine counters against 1.0 h of clock time.
    page.locator("#engine_time_counter_start").fill("500.0")
    page.locator("#engine_time_counter_end").fill("501.8")
    page.locator("#departure_time").fill("09:00")
    page.locator("#arrival_time").fill("10:00")

    expect(group).to_be_visible()
    expect(submit).to_be_disabled()
    confirm.check()
    expect(submit).to_be_enabled()

    # Times that agree again: no confirmation needed, and none kept ticked.
    page.locator("#arrival_time").fill("10:48")
    expect(group).to_be_hidden()
    expect(confirm).not_to_be_checked()
    expect(submit).to_be_enabled()
