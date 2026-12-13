"""Placing the corners of a logbook page by hand (#888): handles to drag or
move with the keyboard, a preview of the straightened page, saved with the
photo."""

import json
import re

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.e2e


def _seed_photo(app, seed) -> tuple[int, int]:
    """An update with one airframe photo (a spread drawn at an angle)."""
    import io
    from pathlib import Path

    from models import Aircraft, LogbookPhoto, LogbookPhotoUpdate, db  # type: ignore[import]
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (1600, 1000), (60, 60, 60))
    draw = ImageDraw.Draw(image)
    draw.polygon([(200, 150), (1450, 200), (1400, 880), (150, 820)], fill="white")
    for x in range(250, 1400, 90):
        draw.line([(x, 180), (x - 20, 830)], fill="black", width=3)
    buffer = io.BytesIO()
    image.save(buffer, "JPEG")
    with app.app_context():
        folder = Path(app.config["UPLOAD_FOLDER"]) / "logbook-photos"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "e2e-corners.jpg").write_bytes(buffer.getvalue())
        aircraft = db.session.get(Aircraft, seed["ac_flt"])
        update = LogbookPhotoUpdate(
            tenant_id=aircraft.tenant_id,
            created_by_user_id=seed["admin_id"],
            aircraft_id=aircraft.id,
            status="pending",
        )
        db.session.add(update)
        db.session.flush()
        photo = LogbookPhoto(
            update_id=update.id,
            book="airframe",
            slot="left",
            filename="e2e-corners.jpg",
        )
        db.session.add(photo)
        db.session.commit()
        return update.id, photo.id


def test_place_the_corners_of_a_spread(logged_in_page, live_server_url, live_app, seed):
    if live_app is None:
        pytest.skip("seeds a photo in the in-process server's database")
    update, photo = _seed_photo(live_app, seed)
    page = logged_in_page
    page.set_viewport_size({"width": 1400, "height": 1000})
    page.goto(f"{live_server_url}/logbook-photos/{update}")
    page.locator("[data-page-corners-link]").click()
    expect(page).to_have_url(re.compile(r"/airframe/spreads/1/corners$"))

    # A photo of the whole spread: four handles per page, two previews.
    handles = page.locator(".oh-corners-handle")
    expect(handles).to_have_count(8)
    canvases = page.locator(".oh-corners-canvas")
    expect(canvases).to_have_count(2)
    page.wait_for_function(
        "() => [...document.querySelectorAll('.oh-corners-canvas')]"
        ".every((c) => c.width > 0)"
    )
    field = page.locator(f'input[name="corners_{photo}"]')

    # Drag the left page's top-left corner onto the paper's corner.
    stage = page.locator(".oh-corners-stage").bounding_box()
    first = handles.nth(0)
    box = first.bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.down()
    target = (
        stage["x"] + stage["width"] * 200 / 1600,
        stage["y"] + stage["height"] * 150 / 1000,
    )
    page.mouse.move(*target, steps=5)
    expect(page.locator(".oh-corners-loupe")).to_be_visible()
    page.mouse.up()
    expect(page.locator(".oh-corners-loupe")).to_be_hidden()
    x, y = json.loads(field.input_value())[0][0]
    assert abs(x - 0.125) < 0.01 and abs(y - 0.15) < 0.01

    # The arrow keys move the handle in focus.
    first.focus()
    page.keyboard.press("ArrowRight")
    page.keyboard.press("Shift+ArrowDown")
    x2, y2 = json.loads(field.input_value())[0][0]
    assert x2 == pytest.approx(x + 0.002, abs=1e-4)
    assert y2 == pytest.approx(y + 0.01, abs=1e-4)
    expect(first).to_have_attribute("aria-label", "Left page, top left corner")

    page.get_by_role("button", name=re.compile("Save")).click()
    expect(page).to_have_url(re.compile(rf"/logbook-photos/{update}$"))
    expect(page.locator("figcaption")).to_contain_text("corners placed by hand")
    with live_app.app_context():
        from models import LogbookPhoto, db  # type: ignore[import]

        corners = db.session.get(LogbookPhoto, photo).corners
    assert len(corners) == 2 and corners[0][0] == pytest.approx([x2, y2], abs=1e-4)
