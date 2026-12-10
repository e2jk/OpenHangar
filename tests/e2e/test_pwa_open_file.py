"""A desktop OS launch hands a file to the existing upload form."""

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def test_desktop_csv_launch_fills_existing_pilot_form(
    logged_in_page: Page, live_server_url: str
) -> None:
    page = logged_in_page
    page.add_init_script(
        r"""Object.defineProperty(window, "launchQueue", {value: {setConsumer: callback => callback({
          files: [{getFile: async () => new File(["Date,A/C\n"], "pilot.csv")}]
        })}});"""
    )
    page.goto(f"{live_server_url}/pwa/open-file")
    expect(page.locator("[data-file-name]")).to_have_text("pilot.csv")
    expect(page.locator('[data-file-kind="pdf"]').first).to_be_hidden()
    page.get_by_role("link", name="Logbook import · Pilot logbook").click()
    expect(page.locator('input[name="logbook_file"]')).to_be_visible()
    assert (
        page.locator('input[name="logbook_file"]').evaluate(
            "input => input.files[0]?.name"
        )
        == "pilot.csv"
    )
