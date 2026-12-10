"""A private debrief goal carries forward to the next flight form."""

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.conftest import click_and_settle

pytestmark = pytest.mark.e2e


def test_private_debrief_goal_on_next_flight(
    logged_in_page: Page, live_server_url: str, seed: dict
) -> None:
    page = logged_in_page
    flight = f"{live_server_url}/pilot/logbook/{seed['pilot_entry_id']}/view"
    goal = "Practise holding the centreline"
    page.goto(flight)
    click_and_settle(page, page.get_by_role("link", name="My flight debrief"))
    page.locator("#debrief-goal").fill(goal)
    click_and_settle(page, page.get_by_role("button", name="Save debrief"))
    expect(page.get_by_text(goal, exact=True)).to_be_visible()

    page.goto(f"{live_server_url}/flights/new")
    expect(page.get_by_text(goal, exact=False)).to_be_visible()
    click_and_settle(page, page.get_by_role("button", name="Mark goal done"))
    expect(page.get_by_text(goal, exact=False)).to_have_count(0)

    page.goto(flight)
    click_and_settle(page, page.get_by_role("link", name="My flight debrief"))
    page.locator("#debrief-goal").fill("")
    click_and_settle(page, page.get_by_role("button", name="Save debrief"))
    expect(page.get_by_text(goal, exact=True)).to_have_count(0)
