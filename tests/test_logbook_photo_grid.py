"""The logbook-photo reading shown in the several-flights grid (#885): one
line per paper line, recorded flights locked except what they lack."""

import json
import re
from datetime import date, time

import pytest
from logbook_photos import grid_view, review  # pyright: ignore[reportMissingImports]
from models import (  # pyright: ignore[reportMissingImports]
    Flight,
    LogbookPhotoUpdate,
    User,
    db,
)

from tests.test_logbook_photo_review import read_page
from tests.test_logbook_photo_review_both import read_both


@pytest.fixture
def page(app, client):
    return read_page(app, client)


@pytest.fixture
def both(app, client):
    return read_both(app, client)


def _value(html: str, name: str) -> str:
    match = re.search(rf'name="{name}" value="([^"]*)"', html)
    assert match, name
    return match.group(1)


def _grid(client, update):
    return client.get(f"/logbook-photos/{update}/grid").get_data(as_text=True)


def _form(html: str, **override) -> dict[str, str]:
    """The grid as the browser would send it."""
    form = dict(re.findall(r'name="(r\d+_\w+|rows)" value="([^"]*)"', html))
    for name in re.findall(r'<select[^>]*name="(r\d+_role)"', html):
        chosen = re.search(
            rf'name="{name}".*?<option value="(\w+)"[^>]* selected', html, re.DOTALL
        )
        form[name] = chosen.group(1) if chosen else "pic"
    form.update(override)
    return {k: v for k, v in form.items() if v is not None}


class TestPage:
    def test_one_line_per_paper_line(self, client, page):
        html = _grid(client, page["update"])
        assert "Logbook photos as a grid" in html
        assert [_value(html, f"r{i}_row") for i in range(4)] == ["a1", "a2", "a3", "a4"]
        assert _value(html, "r2_date") == "13/11/2026"
        assert _value(html, "r2_registration") == "OO-LB"
        # Recorded flights are locked, what they lack isn't.
        assert html.count("oh-grid-recorded") == 2
        assert re.search(
            r'name="r1_takeoff" value="16:30"[^>]*readonly', html, re.DOTALL
        )
        assert _value(html, "r1_pax") == "1"  # read: to be added
        assert "The photo says 16:35" in html  # a conflict, kept recorded
        assert "Hard to read" in html  # r2_to was doubtful
        assert 'name="r2_include"' in html and 'name="r1_include"' not in html
        # The paper line under each new line that has one.
        assert f"/logbook-photos/{page['update']}/airframe/rows/3.jpg" in html
        assert 'name="r4_date" value=""' in html  # one empty line after
        assert "Show as the review page" in html

    def test_the_review_page_links_to_it(self, client, page):
        html = client.get(f"/logbook-photos/{page['update']}").get_data(as_text=True)
        assert f"/logbook-photos/{page['update']}/grid" in html

    def test_not_while_unread_or_once_saved(self, app, client, page):
        with app.app_context():
            update = db.session.get(LogbookPhotoUpdate, page["update"])
            update.status = "saved"
            db.session.commit()
        r = client.get(f"/logbook-photos/{page['update']}/grid")
        assert r.status_code == 302 and r.headers["Location"].endswith(
            f"/logbook-photos/{page['update']}"
        )
        r = client.post(f"/logbook-photos/{page['update']}/grid", data={})
        assert r.status_code == 302

    def test_the_strip_of_a_row(self, client, page):
        base = f"/logbook-photos/{page['update']}"
        r = client.get(f"{base}/airframe/rows/3.jpg")
        assert r.status_code == 200 and r.mimetype == "image/jpeg"
        assert client.get(f"{base}/airframe/rows/4.jpg").status_code == 404
        assert client.get(f"{base}/airframe/rows/9.jpg").status_code == 404
        assert client.get(f"{base}/other/rows/3.jpg").status_code == 404

    def test_a_strip_file_gone(self, app, client, page):
        from tests.test_logbook_photo_updates import _folder

        (_folder(app) / "strip.jpg").unlink()
        r = client.get(f"/logbook-photos/{page['update']}/airframe/rows/3.jpg")
        assert r.status_code == 404


class TestSave:
    def test_new_flights_and_completions(self, app, client, page):
        html = _grid(client, page["update"])
        form = _form(html, r2_flight_start="1560.2", r3_flight_start="1560.8")
        r = client.post(f"/logbook-photos/{page['update']}/grid", data=form)
        assert r.status_code == 302, r.get_data(as_text=True)[-3000:]
        with app.app_context():
            enrich = db.session.get(Flight, page["enrich"])
            assert enrich.passenger_count == 1  # added
            assert enrich.takeoff_time == time(16, 30)  # never overwritten
            added = Flight.query.filter_by(logbook_photo_update_id=page["update"]).all()
            assert len(added) == 2
            assert {f.arrival_icao for f in added} == {"EBNM"}
            assert all(f.source == "import" for f in added)
            assert db.session.get(LogbookPhotoUpdate, page["update"]).status == "saved"

    def test_a_line_left_out(self, app, client, page):
        form = _form(_grid(client, page["update"]), r3_include=None)
        r = client.post(f"/logbook-photos/{page['update']}/grid", data=form)
        assert r.status_code == 302
        with app.app_context():
            assert (
                Flight.query.filter_by(logbook_photo_update_id=page["update"]).count()
                == 1
            )

    def test_a_flight_typed_in_under_the_photos(self, app, client, page):
        form = _form(
            _grid(client, page["update"]),
            r4_date="14/11/2026",
            r4_registration="OO-LB",
            r4_from="EBNM",
            r4_to="EBAW",
            r4_flight_end="1562.0",
        )
        r = client.post(f"/logbook-photos/{page['update']}/grid", data=form)
        assert r.status_code == 302
        with app.app_context():
            assert Flight.query.filter_by(date=date(2026, 11, 14)).count() == 1

    def test_corrections_keep_everything(self, app, client, page):
        html = _grid(client, page["update"])
        form = _form(html, r2_takeoff="25:99", r1_fuel="3/8", r1_notes="x" * 1001)
        r = client.post(f"/logbook-photos/{page['update']}/grid", data=form)
        out = r.get_data(as_text=True)
        assert r.status_code == 400 and "nothing was saved" in out
        assert 'name="r2_takeoff" value="25:99"' in out
        assert "oh-grid-recorded" in out and 'name="r2_include"' in out
        with app.app_context():
            assert db.session.get(Flight, page["enrich"]).passenger_count is None
            assert (
                Flight.query.filter_by(logbook_photo_update_id=page["update"]).count()
                == 0
            )

    def test_an_unticked_line_stays_unticked(self, client, page):
        html = _grid(client, page["update"])
        form = _form(html, r3_include=None, r2_takeoff="25:99")
        out = client.post(f"/logbook-photos/{page['update']}/grid", data=form)
        text = out.get_data(as_text=True)
        assert re.search(r'name="r2_include"[^>]*checked', text)
        assert not re.search(r'name="r3_include"[^>]*checked', text)


class TestBothBooks:
    def test_airframe_and_pilot_rows_on_one_line(self, client, both):
        html = _grid(client, both["update"])
        rows = re.findall(r'name="r\d+_row" value="(\w+)"', html)
        assert rows == ["a1", "p5", "p7"]
        assert _value(html, "r0_off") == "14:36"  # from the pilot row
        assert _value(html, "r0_takeoff") == "14:48"
        assert f"/logbook-photos/{both['update']}/pilot/rows/6.jpg" not in html
        # The recorded flight found in the pilot logbook: was the user on it.
        assert re.search(
            r'name="r1_role".*?<option value="pic" selected', html, re.DOTALL
        )
        assert _value(html, "r2_registration") == "OOABC"  # as the review page reads it
        assert _value(html, "r2_night") == "0:48"

    def test_saving_both_books(self, app, client, both):
        form = _form(_grid(client, both["update"]))
        r = client.post(f"/logbook-photos/{both['update']}/grid", data=form)
        assert r.status_code == 302, r.get_data(as_text=True)[-3000:]
        with app.app_context():
            recorded = db.session.get(Flight, both["recorded"])
            assert recorded.pic_user_id == both["user"]  # now in their logbook
            assert recorded.departure_time == time(10, 42)
            other = Flight.query.filter_by(other_aircraft_registration="OOABC").one()
            assert other.pic_user_id == both["user"]

    def test_dual_from_the_pilot_logbook(self, app, client, both):
        with app.app_context():
            update = db.session.get(LogbookPhotoUpdate, both["update"])
            result = review.normalise(json.loads(update.reading_result))
            result["pilot"][2]["fields"]["pic_time"] = {"value": None, "source": ""}
            result["pilot"][2]["fields"]["dual"] = {"value": "1:06", "source": "read"}
            update.reading_result = json.dumps(result)
            db.session.commit()
        html = _grid(client, both["update"])
        assert re.search(
            r'name="r2_role".*?<option value="dual" selected', html, re.DOTALL
        )


def _reading(app, update_id, change):
    with app.app_context():
        update = db.session.get(LogbookPhotoUpdate, update_id)
        result = review.normalise(json.loads(update.reading_result))
        change(result)
        update.reading_result = json.dumps(result)
        db.session.commit()


class TestRecordedInBothBooks:
    def test_one_line_for_a_flight_in_both_books(self, app, client, both):
        """The recorded flight on the airframe page and in the pilot
        logbook: one line, the user's role from their account."""

        def change(result):
            result["airframe"].insert(
                0,
                {
                    "row": 0,
                    "status": "recorded",
                    "flight_id": both["recorded"],
                    "fields": {"date": {"value": "2026-11-13", "source": "read"}},
                },
            )

        _reading(app, both["update"], change)
        with app.app_context():
            flight = db.session.get(Flight, both["recorded"])
            flight.pic_user_id = both["user"]
            db.session.commit()
        html = _grid(client, both["update"])
        rows = re.findall(r'name="r\d+_row" value="(\w+)"', html)
        assert rows == ["a0", "a1", "p7"]  # p5 is on a0's line
        assert _value(html, "r0_off") == "10:42"  # from the pilot logbook
        with app.app_context():
            name = db.session.get(User, both["user"]).display_name
        assert _value(html, "r0_pilot") == name  # the account's name
        assert re.search(r'<select[^>]*name="r0_role"[^>]*disabled', html, re.DOTALL)

    def test_a_role_from_the_pilot_logbook_for_an_airframe_line(
        self, app, client, both
    ):
        def change(result):
            result["airframe"].insert(
                0,
                {
                    "row": 0,
                    "status": "recorded",
                    "flight_id": both["recorded"],
                    "fields": {},
                },
            )

        _reading(app, both["update"], change)
        html = _grid(client, both["update"])
        assert re.search(
            r'name="r0_role".*?<option value="pic" selected', html, re.DOTALL
        )

    def test_corrections_with_a_linked_pilot_row(self, client, both):
        html = _grid(client, both["update"])
        r = client.post(
            f"/logbook-photos/{both['update']}/grid",
            data=_form(html, r0_off="99:99"),
        )
        out = r.get_data(as_text=True)
        assert r.status_code == 400 and 'name="r0_off" value="99:99"' in out
        assert _value(out, "r0_row") == "a1"


def test_a_pilot_only_update_goes_to_the_logbook(app, client, both):
    def change(result):
        result["airframe"] = []

    _reading(app, both["update"], change)
    r = client.post(
        f"/logbook-photos/{both['update']}/grid",
        data=_form(_grid(client, both["update"])),
    )
    assert r.status_code == 302 and r.headers["Location"].endswith("/pilot/logbook")


def test_a_date_read_badly_is_shown_as_read():
    assert grid_view._read_text("date", "13/1") == "13/1"
    assert grid_view._read_text("date", "2026-11-13") == "13/11/2026"
    assert grid_view.Meta().key == ""
