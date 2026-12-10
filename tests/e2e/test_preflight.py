"""The checklist updates the accumulation flag locally after boosted navigation."""

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.conftest import click_and_settle

pytestmark = pytest.mark.e2e


def test_preflight_accumulation_flag(
    logged_in_page: Page, live_server_url: str
) -> None:
    page = logged_in_page
    page.goto(f"{live_server_url}/pilot/logbook")
    click_and_settle(page, page.get_by_role("link", name="Pre-flight check"))
    warning = page.locator("#preflight-borderline-warning")
    expect(warning).to_be_hidden()
    page.locator('[name="fitness"][value="borderline"]').check()
    expect(warning).to_be_hidden()
    page.locator('[name="performance"][value="borderline"]').check()
    expect(warning).to_be_visible()
    page.locator('[name="fitness"][value="concern"]').check()
    expect(warning).to_be_hidden()
    page.reload()
    expect(page.locator('[name="fitness"][value="unchecked"]')).to_be_checked()
    page.locator('[name="fitness"][value="borderline"]').check()
    page.locator('[name="performance"][value="borderline"]').check()
    click_and_settle(
        page, page.get_by_role("button", name="Save pre-flight check privately")
    )
    expect(page.get_by_text("Several factors were marked borderline.")).to_be_visible()
    page.get_by_role("button", name="Delete pre-flight check").click()
    click_and_settle(page, page.locator("#oh-confirm-modal-confirm"))
    expect(page.get_by_role("heading", name="My pre-flight checks")).to_be_visible()
