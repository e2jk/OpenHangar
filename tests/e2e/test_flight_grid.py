"""Several flights at once (#885): values carry down to the next line, a new
line appears when the last one is used, and times that disagree with their
counters turn red."""

import re

import pytest
from playwright.sync_api import expect

BAD = re.compile(r"\boh-grid-bad\b")
MISSING = re.compile(r"\boh-grid-missing\b")

pytestmark = pytest.mark.e2e


def _cell(page, line, name):
    return page.locator(f'[name="r{line}_{name}"]')


def test_grid_carries_values_down_and_checks_counters(
    logged_in_page, live_server_url, seed
):
    page = logged_in_page
    page.set_viewport_size({"width": 1600, "height": 900})
    page.goto(f"{live_server_url}/flights/grid?aircraft_id={seed['ac_flt']}")
    lines = page.locator("[data-grid-line]")
    expect(lines).to_have_count(5)
    registration = _cell(page, 0, "registration").input_value()
    assert registration

    _cell(page, 0, "date").fill("13/11/2025")
    _cell(page, 0, "to").fill("EBNM")
    _cell(page, 0, "flight_start").fill("500.0")
    _cell(page, 0, "flight_end").fill("501.0")
    _cell(page, 0, "takeoff").fill("10:00")
    _cell(page, 0, "landing").fill("11:00")
    # Still typing this line: nothing marked missing yet.
    expect(_cell(page, 0, "off")).not_to_have_class(MISSING)

    # The next line starts where this one ends.
    expect(_cell(page, 1, "date")).to_have_value("13/11/2025")
    expect(_cell(page, 1, "registration")).to_have_value(registration)
    expect(_cell(page, 1, "from")).to_have_value("EBNM")
    expect(_cell(page, 1, "flight_start")).to_have_value("501.0")
    expect(_cell(page, 0, "flight_time")).to_have_value("1.0")
    expect(_cell(page, 0, "landing")).not_to_have_class(BAD)

    # 1.0 h on the counter against 2.0 h of clock time: all four turn red.
    _cell(page, 0, "landing").fill("12:00")
    for name in ("takeoff", "landing", "flight_start", "flight_end"):
        expect(_cell(page, 0, name)).to_have_class(BAD)

    # Another pilot's flight is not in my logbook.
    _cell(page, 1, "pilot").fill("Somebody Else")
    expect(_cell(page, 1, "role")).to_have_value("none")

    # Once the line is left, its missing values show (a warning only).
    expect(_cell(page, 0, "off")).to_have_class(MISSING)
    expect(page.locator("[data-grid-missing]")).to_be_visible()

    # A registration changed further down carries to the lines below it.
    _cell(page, 2, "registration").fill("F-GXYZ")
    expect(_cell(page, 3, "registration")).to_have_value("F-GXYZ")

    # Enter moves down a line, never sends the form.
    _cell(page, 0, "to").press("Enter")
    expect(_cell(page, 1, "to")).to_be_focused()

    # An airfield picked from the search list carries down too.
    _cell(page, 1, "to").fill("EB")
    page.locator('[name="r1_to"] ~ .airport-ac-list .airport-ac-item').first.wait_for()
    _cell(page, 1, "to").press("ArrowDown")
    expect(page.locator(".airport-ac-active")).to_be_visible()
    _cell(page, 1, "to").press("Enter")
    expect(_cell(page, 1, "to")).to_have_value(re.compile(r"^EB[A-Z]{2}$"))
    picked = _cell(page, 1, "to").input_value()
    assert len(picked) == 4 and picked.startswith("EB")
    expect(_cell(page, 2, "from")).to_have_value(picked)

    # The calendar writes the chosen date back as DD/MM/YYYY.
    page.locator("[data-grid-line]").nth(2).locator("[data-grid-cal]").click()
    page.locator(".oh-grid-date-picker").fill("2025-11-14")
    expect(_cell(page, 2, "date")).to_have_value("14/11/2025")
    expect(_cell(page, 3, "date")).to_have_value("14/11/2025")

    # Typing in the last line adds one below it.
    _cell(page, 4, "pax").fill("1")
    expect(lines).to_have_count(6)
    expect(page.locator("[data-grid-rows]")).to_have_value("6")
    expect(_cell(page, 5, "from")).to_be_attached()

    # Saving with missing values not seen yet asks once (the next click saves).
    _cell(page, 5, "to").fill("EBAW")
    url = page.url
    page.locator('button[type="submit"]').click()
    expect(page.locator("[data-grid-confirm]")).to_be_visible()
    expect(_cell(page, 5, "from")).to_have_class(MISSING)
    assert page.url == url


CALC = re.compile(r"\boh-grid-calc\b")


def test_counters_and_times_complete_each_other(logged_in_page, live_server_url, seed):
    page = logged_in_page
    page.set_viewport_size({"width": 1600, "height": 900})
    page.goto(f"{live_server_url}/flights/grid?aircraft_id={seed['ac_flt']}")

    # Start counter and both times: the end counter is worked out.
    _cell(page, 0, "flight_start").fill("500.0")
    _cell(page, 0, "takeoff").fill("10:00")
    _cell(page, 0, "landing").fill("11:30")
    expect(_cell(page, 0, "flight_end")).to_have_value("501.5")
    expect(_cell(page, 0, "flight_end")).to_have_class(CALC)
    expect(_cell(page, 1, "flight_start")).to_have_value("501.5")

    # Both counters and the start time: the end time is worked out.
    _cell(page, 0, "engine_start").fill("700.0")
    _cell(page, 0, "engine_end").fill("701.8")
    _cell(page, 0, "off").fill("09:50")
    expect(_cell(page, 0, "on")).to_have_value("11:38")
    expect(_cell(page, 0, "on")).to_have_class(CALC)

    # The next line's calculated end follows a change above it...
    _cell(page, 1, "takeoff").fill("13:00")
    _cell(page, 1, "landing").fill("13:30")
    expect(_cell(page, 1, "flight_end")).to_have_value("502.0")
    _cell(page, 0, "landing").fill("11:00")
    expect(_cell(page, 0, "flight_end")).to_have_value("501.0")
    expect(_cell(page, 1, "flight_start")).to_have_value("501.0")
    expect(_cell(page, 1, "flight_end")).to_have_value("501.5")

    # ...but a typed value is never changed: it turns red when it no
    # longer agrees.
    _cell(page, 1, "flight_end").fill("502.0")
    expect(_cell(page, 1, "flight_end")).not_to_have_class(CALC)
    _cell(page, 0, "landing").fill("11:30")
    expect(_cell(page, 1, "flight_start")).to_have_value("501.5")
    expect(_cell(page, 1, "flight_end")).to_have_value("502.0")
    expect(_cell(page, 1, "flight_end")).not_to_have_class(BAD)
    _cell(page, 0, "landing").fill("12:30")
    expect(_cell(page, 1, "flight_end")).to_have_value("502.0")
    expect(_cell(page, 1, "flight_end")).to_have_class(BAD)

    # Clearing a typed value hands it back to the calculation.
    _cell(page, 1, "flight_end").fill("")
    expect(_cell(page, 1, "flight_end")).to_have_value("503.0")
    expect(_cell(page, 1, "flight_end")).to_have_class(CALC)


def _seed_reading(app, seed) -> int:
    """A logbook-photo reading of two airframe rows: row 1 a flight the
    aircraft already has (missing its passengers), row 2 a new one."""
    import io
    import json
    from datetime import date, time
    from pathlib import Path

    from models import Flight, LogbookPhotoUpdate, db  # type: ignore[import]
    from PIL import Image

    def f(value, source="read"):
        return {"value": value, "source": source}

    with app.app_context():
        folder = Path(app.config["UPLOAD_FOLDER"]) / "logbook-photos"
        folder.mkdir(parents=True, exist_ok=True)
        buffer = io.BytesIO()
        Image.new("RGB", (800, 30), "white").save(buffer, "JPEG")
        (folder / "e2e-strip.jpg").write_bytes(buffer.getvalue())
        recorded = Flight(
            aircraft_id=seed["ac_flt"],
            date=date(2020, 3, 1),
            departure_icao="EBAW",
            arrival_icao="EBNM",
            takeoff_time=time(10, 0),
            landing_time=time(11, 0),
        )
        db.session.add(recorded)
        db.session.flush()
        update = LogbookPhotoUpdate(
            tenant_id=recorded.aircraft.tenant_id,
            created_by_user_id=seed["admin_id"],
            aircraft_id=seed["ac_flt"],
            status="pending",
            reading_status="done",
            reading_result=json.dumps(
                [
                    {
                        "row": 1,
                        "status": "recorded",
                        "flight_id": recorded.id,
                        "fields": {"date": f("2020-03-01"), "pax": f(2)},
                    },
                    {
                        "row": 2,
                        "status": "new",
                        "flight_id": None,
                        "snippet": "e2e-strip.jpg",
                        "columns": {},
                        "fields": {
                            "date": f("2020-03-01"),
                            "from": f("EBNM"),
                            "to": f("EBAW", "doubtful"),
                            "takeoff": f("12:00"),
                            "landing": f("12:40"),
                        },
                    },
                ]
            ),
        )
        db.session.add(update)
        db.session.commit()
        return update.id


def test_logbook_photos_in_the_grid(logged_in_page, live_server_url, live_app, seed):
    if live_app is None:
        pytest.skip("seeds a reading in the in-process server's database")
    update = _seed_reading(live_app, seed)
    page = logged_in_page
    page.set_viewport_size({"width": 1600, "height": 900})
    page.goto(f"{live_server_url}/logbook-photos/{update}")
    page.locator("#logbook-grid-link").click()
    expect(page).to_have_url(re.compile(rf"/logbook-photos/{update}/grid$"))

    # The recorded flight is locked except what it lacks (passengers, read).
    expect(_cell(page, 0, "takeoff")).to_have_attribute("readonly", "")
    expect(_cell(page, 0, "pax")).to_have_value("2")
    expect(_cell(page, 0, "pax")).not_to_have_attribute("readonly", "")
    # The new line: what was read, the paper line under it, the departure
    # it starts from carried from the line above.
    expect(_cell(page, 1, "to")).to_have_class(re.compile(r"\boh-grid-doubt\b"))
    expect(page.locator(".oh-grid-strip img")).to_have_count(1)
    page.wait_for_function(
        "() => document.querySelector('.oh-grid-strip img').naturalWidth > 0"
    )
    expect(_cell(page, 1, "from")).to_have_value("EBNM")
    # Recorded lines take nothing carried down: no counters filled in.
    expect(_cell(page, 0, "flight_start")).to_have_value("")
    # ... nor are they asked for what they lack.
    expect(_cell(page, 0, "flight_end")).not_to_have_class(MISSING)

    # Unticked, the new line is left out.
    page.locator('[name="r1_include"]').uncheck()
    page.get_by_role("button", name="Save these flights").click()
    if page.locator("[data-grid-confirm]").is_visible():
        page.get_by_role("button", name="Save these flights").click()
    expect(page.locator(".alert-success, .toast")).to_contain_text(
        "Flights added: 0. Recorded flights completed: 1."
    )
