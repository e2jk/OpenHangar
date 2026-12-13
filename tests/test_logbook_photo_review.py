"""Reviewing flights read from airframe-logbook photos and saving them (#696)."""

import io
import json
import re
from datetime import date, time
from decimal import Decimal

import pytest
from logbook_photos import review  # pyright: ignore[reportMissingImports]
from models import (  # pyright: ignore[reportMissingImports]
    Flight,
    LogbookPhotoUpdate,
    User,
    db,
)
from PIL import Image

from tests.test_logbook_photo_updates import _folder, _login, _photo, _world


def _f(value, source="read"):
    return {"value": value, "source": source}


def _strip(app) -> str:
    """A row strip (400 x 20) stored next to the photos."""
    buffer = io.BytesIO()
    Image.new("RGB", (400, 20), "white").save(buffer, "JPEG")
    folder = _folder(app)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "strip.jpg").write_bytes(buffer.getvalue())
    return "strip.jpg"


def _new_row(number, end, engine, start=None, engine_start=None, **extra):
    fields = {
        "date": _f("2026-11-13"),
        "pilot": _f("VOGEL"),
        "from": _f("EBAW"),
        "to": _f("EBNM", "doubtful"),
        "takeoff": _f("10:54"),
        "landing": _f("11:30"),
        "pax": _f(1),
        "landings": _f(2),
        "flight_end": _f(end),
        "engine_end": _f(engine),
        "flight_start": _f(start, "implied"),
        "engine_start": _f(engine_start, "implied"),
    }
    fields.update(extra)
    return {"row": number, "status": "new", "flight_id": None, "fields": fields}


def read_page(app, client):
    """A read page: row 1 complete, row 2 completes a recorded flight (and
    conflicts on its takeoff), rows 3 and 4 are new."""
    uid, _tid, ac = _world(app)
    _login(client, uid)
    client.post(
        "/logbook-photos/new",
        data={"aircraft_id": ac, "airframe_left": _photo()},
        content_type="multipart/form-data",
    )
    with app.app_context():
        complete = Flight(
            aircraft_id=ac,
            date=date(2026, 11, 1),
            departure_icao="EBAW",
            arrival_icao="EGHF",
            takeoff_time=time(9, 0),
            landing_time=time(10, 12),
            pic_name="Janssens",
            passenger_count=0,
            landing_count=1,
            flight_time_counter_start=Decimal("1557.8"),
            flight_time_counter_end=Decimal("1559.0"),
            engine_time_counter_end=Decimal("1977.6"),
        )
        enrich = Flight(
            aircraft_id=ac,
            date=date(2026, 11, 2),
            departure_icao="EGHF",
            arrival_icao="EBAW",
            takeoff_time=time(16, 30),
            landing_time=time(17, 42),
            pic_name="Janssens",
            landing_count=1,
            flight_time_counter_start=Decimal("1559.0"),
            flight_time_counter_end=Decimal("1560.2"),
            engine_time_counter_start=Decimal("1977.6"),
            engine_time_counter_end=Decimal("1979.1"),
        )
        db.session.add_all([complete, enrich])
        db.session.flush()
        rows = [
            {
                "row": 1,
                "status": "recorded",
                "flight_id": complete.id,
                "fields": {
                    "date": _f("2026-11-01"),
                    "pilot": _f("JANSSENS"),
                    "from": _f("EBAW"),
                    "to": _f("EGHF"),
                    "takeoff": _f("09:00"),
                    "landing": _f("10:12"),
                    "pax": _f(0),
                    "landings": _f(1),
                    "flight_end": _f(1559.0),
                    "engine_end": _f(1977.6),
                },
            },
            {
                "row": 2,
                "status": "recorded",
                "flight_id": enrich.id,
                "fields": {
                    "date": _f("2026-11-02"),
                    "takeoff": _f("16:35"),  # read clearly: a conflict
                    "landing": _f("17:45", "doubtful"),  # unsure: not a conflict
                    "pax": _f(1),  # missing from the recorded flight
                    "flight_end": _f(1560.2),
                },
            },
            dict(
                _new_row(3, 1560.8, 1980.1, 1560.2, 1979.1),
                snippet=_strip(app),
                columns={"date": [10, 60], "pilot": [60, 60]},
            ),
            _new_row(4, 1561.5, 1981.0),
        ]
        update = LogbookPhotoUpdate.query.one()
        update.reading_status = "done"
        update.reading_result = json.dumps(rows)
        db.session.commit()
        return {
            "update": update.id,
            "aircraft": ac,
            "complete": complete.id,
            "enrich": enrich.id,
            "user": uid,
        }


@pytest.fixture
def page(app, client):
    return read_page(app, client)


def _form(**override):
    form = {
        "a2_pax_add": "1",
        "a2_pax": "1",
        "a3_include": "1",
        "a3_date": "2026-11-13",
        "a3_pilot": "VOGEL",
        "a3_from": "ebaw",
        "a3_to": "EBNM",
        "a3_takeoff": "1054",
        "a3_landing": "11:30",
        "a3_pax": "1",
        "a3_landings": "2",
        "a3_flight_end": "1560,8",
        "a3_engine_end": "1980.1",
        "a4_date": "2026-11-13",
        "a4_flight_end": "1561.5",
        "a4_engine_end": "1981.0",
    }
    form.update(override)
    return {k: v for k, v in form.items() if v is not None}


class TestReviewPage:
    def test_three_groups(self, client, page):
        html = client.get(f"/logbook-photos/{page['update']}").get_data(as_text=True)
        assert "One flight already recorded" in html and "Row 1:" in html
        assert "One recorded flight the photos can complete" in html
        assert 'name="a2_pax"' in html and "Photo: 16:35" in html
        assert "Photo: 17:45" not in html  # unsure readings aren't conflicts
        assert "2 new flights" in html and 'value="2026-11-13"' in html
        assert 'name="a3_include"' in html and "bg-warning-subtle" in html
        assert f"/logbook-photos/{page['update']}/airframe/rows/3/date.jpg" in html

    def test_an_empty_reading(self, app, client, page):
        with app.app_context():
            db.session.get(LogbookPhotoUpdate, page["update"]).reading_result = "[]"
            db.session.commit()
        html = client.get(f"/logbook-photos/{page['update']}").get_data(as_text=True)
        assert "No new flights were found" in html

    def test_a_cell_cut_from_its_row(self, client, page):
        base = f"/logbook-photos/{page['update']}/airframe/rows"
        r = client.get(f"{base}/3/date.jpg")
        assert r.status_code == 200 and r.mimetype == "image/jpeg"
        with Image.open(io.BytesIO(r.data)) as cut:
            size = cut.size
        assert size == (50, 20)
        assert client.get(f"{base}/3/pilot.jpg").status_code == 404  # empty span
        assert client.get(f"{base}/3/engine.jpg").status_code == 404  # unknown
        assert client.get(f"{base}/4/date.jpg").status_code == 404  # no strip
        assert client.get(f"{base}/9/date.jpg").status_code == 404  # no row

    def test_a_missing_strip_file(self, app, client, page):
        (_folder(app) / "strip.jpg").unlink()
        r = client.get(f"/logbook-photos/{page['update']}/airframe/rows/3/date.jpg")
        assert r.status_code == 404

    def test_an_account_pilot_is_recorded(self, app, client, page):
        with app.app_context():
            flight = db.session.get(Flight, page["enrich"])
            flight.pic_name = None
            flight.pic_user_id = page["user"]
            db.session.get(User, page["user"]).name = "Wim Janssens"
            db.session.commit()
            groups = review.build(
                json.loads(
                    db.session.get(LogbookPhotoUpdate, page["update"]).reading_result
                ),
                page["aircraft"],
            )
            pilot = groups["airframe"]["enriched"][0].cells[1]
            assert (pilot.recorded, pilot.kind) == ("JANSSENS", "recorded")
            db.session.get(User, page["user"]).name = None
            db.session.commit()
            groups = review.build(
                json.loads(
                    db.session.get(LogbookPhotoUpdate, page["update"]).reading_result
                ),
                page["aircraft"],
            )
            assert groups["airframe"]["enriched"][0].cells[1].kind == "recorded"


class TestSaving:
    def test_new_rows_and_completions(self, app, client, page):
        r = client.post(f"/logbook-photos/{page['update']}/save", data=_form())
        assert r.status_code == 302 and "/flights" in r.headers["Location"]
        with app.app_context():
            new = Flight.query.filter_by(date=date(2026, 11, 13)).all()
            assert len(new) == 1  # row 4 was left out
            f = new[0]
            assert (f.pic_name, f.departure_icao, f.arrival_icao) == (
                "VOGEL",
                "EBAW",
                "EBNM",
            )
            assert (f.takeoff_time, f.landing_time) == (time(10, 54), time(11, 30))
            assert (f.passenger_count, f.landing_count, f.source) == (1, 2, "import")
            # Counters continue the recorded flight of the row above.
            assert float(f.flight_time_counter_start) == 1560.2
            assert float(f.flight_time) == 0.6 and float(f.engine_time) == 1.0
            enriched = db.session.get(Flight, page["enrich"])
            assert enriched.passenger_count == 1
            assert enriched.takeoff_time == time(16, 30)  # conflict: kept
            assert db.session.get(LogbookPhotoUpdate, page["update"]).status == "saved"
        html = client.get(f"/logbook-photos/{page['update']}").get_data(as_text=True)
        assert "have been reviewed" in html and "Discard" not in html

    def test_a_row_continues_the_new_row_above(self, app, client, page):
        client.post(
            f"/logbook-photos/{page['update']}/save", data=_form(a4_include="1")
        )
        with app.app_context():
            row4 = Flight.query.filter(Flight.flight_time_counter_end == 1561.5).one()
            assert float(row4.flight_time_counter_start) == 1560.8
            assert float(row4.flight_time) == 0.7
            assert row4.departure_icao == "ZZZZ"  # left empty

    def test_the_first_row_starts_where_the_reading_says(self, app, client, page):
        with app.app_context():
            update = db.session.get(LogbookPhotoUpdate, page["update"])
            rows = json.loads(update.reading_result)
            update.reading_result = json.dumps(rows[2:])  # rows 3 and 4 only
            db.session.commit()
        client.post(f"/logbook-photos/{page['update']}/save", data=_form())
        with app.app_context():
            f = Flight.query.filter(Flight.flight_time_counter_end == 1560.8).one()
            assert float(f.engine_time_counter_start) == 1979.1

    @pytest.mark.parametrize(
        ("field", "value", "message"),
        [
            ("a3_date", "13/11/26", "YYYY-MM-DD"),
            ("a3_date", "", "needs a date"),
            ("a3_takeoff", "25:10", "HH:MM"),
            ("a3_to", "EB1", "four-letter"),
            ("a3_pax", "x", "whole number"),
            ("a3_flight_end", "abc", "counter value"),
            ("a3_engine_end", "-3", "counter value"),
            ("a3_flight_end", "1500.0", "Lower than where the previous row ended"),
            ("a3_pilot", "X" * 200, "too long"),
            ("a2_pax", "many", "whole number"),
        ],
    )
    def test_invalid_values_save_nothing(
        self, app, client, page, field, value, message
    ):
        r = client.post(
            f"/logbook-photos/{page['update']}/save", data=_form(**{field: value})
        )
        html = r.get_data(as_text=True)
        assert r.status_code == 400 and message in html
        assert "nothing was saved" in html
        with app.app_context():
            assert Flight.query.filter_by(date=date(2026, 11, 13)).count() == 0
            assert db.session.get(Flight, page["enrich"]).passenger_count is None

    def test_a_left_out_row_is_not_checked(self, app, client, page):
        r = client.post(
            f"/logbook-photos/{page['update']}/save", data=_form(a4_date="nonsense")
        )
        assert r.status_code == 302

    def test_an_unticked_value_is_not_added(self, app, client, page):
        client.post(
            f"/logbook-photos/{page['update']}/save", data=_form(a2_pax_add=None)
        )
        with app.app_context():
            assert db.session.get(Flight, page["enrich"]).passenger_count is None

    def test_a_hard_to_read_value_starts_unticked(self, app, client, page):
        with app.app_context():
            flight = db.session.get(Flight, page["enrich"])
            flight.arrival_icao = "ZZZZ"  # unknown airfield placeholder
            update = db.session.get(LogbookPhotoUpdate, page["update"])
            rows = json.loads(update.reading_result)
            rows[1]["fields"]["to"] = _f("EBNM", "doubtful")
            update.reading_result = json.dumps(rows)
            db.session.commit()
        html = client.get(f"/logbook-photos/{page['update']}").get_data(as_text=True)

        def ticked(name):
            tag = re.search(rf'<input[^>]*name="{name}"[^>]*>', html).group(0)
            return "checked" in tag

        assert not ticked("a2_to_add") and ticked("a2_pax_add")
        # Ticked anyway, it replaces the placeholder.
        client.post(
            f"/logbook-photos/{page['update']}/save",
            data=_form(a2_to_add="1", a2_to="EBNM"),
        )
        with app.app_context():
            assert db.session.get(Flight, page["enrich"]).arrival_icao == "EBNM"

    def test_an_empty_added_value_adds_nothing(self, app, client, page):
        client.post(f"/logbook-photos/{page['update']}/save", data=_form(a2_pax=""))
        with app.app_context():
            assert db.session.get(Flight, page["enrich"]).passenger_count is None

    def test_only_a_read_and_pending_update_can_be_saved(self, app, client, page):
        url = f"/logbook-photos/{page['update']}/save"
        with app.app_context():
            db.session.get(LogbookPhotoUpdate, page["update"]).status = "saved"
            db.session.commit()
        assert client.post(url, data=_form()).status_code == 302
        with app.app_context():
            assert Flight.query.filter_by(date=date(2026, 11, 13)).count() == 0

    def test_discard_removes_the_strips_too(self, app, client, page):
        client.post(f"/logbook-photos/{page['update']}/discard")
        assert not (_folder(app) / "strip.jpg").exists()


class TestHelpers:
    def test_shown_values(self):
        col = {c.name: c for c in review.COLUMNS["airframe"]}
        pcol = {c.name: c for c in review.COLUMNS["pilot"]}
        assert review._shown(col["from"], "zzzz") is None
        assert review._shown(col["pilot"], "  ") is None
        assert review._shown(col["pax"], "") is None
        assert review._shown(col["pilot"], "Wim Janssens") == "JANSSENS"
        assert review._shown(pcol["se"], Decimal("1.1")) == "1:06"
        assert review._shown(pcol["se"], "") is None
        assert review._shown(pcol["registration"], "oo-qxa") == "OOQXA"
        assert review.normalise([{"row": 1}]) == {
            "airframe": [{"row": 1}],
            "links": [],
            "errors": {},
        }

    def test_completing_never_overwrites_and_fills_durations(self, app, page):
        with app.app_context():
            flight = db.session.get(Flight, page["enrich"])
            flight.flight_time = None
            flight.engine_time_counter_end = None
            review.apply(
                [
                    (flight, "takeoff_time", time(8, 0)),  # already recorded
                    (flight, "engine_time_counter_end", Decimal("1979.0")),
                ],
                1,
            )
            assert flight.takeoff_time == time(16, 30)
            assert float(flight.flight_time) == 1.2  # from its counters
            assert float(flight.engine_time) == 1.4
            db.session.rollback()
