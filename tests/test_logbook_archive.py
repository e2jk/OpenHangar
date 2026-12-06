"""The logbook archive (#690): the photographed pages of each paper logbook,
downloaded as one PDF in page order. Synthetic images only."""

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pw_hash as _pw_hash  # pyright: ignore[reportMissingImports]
from models import (  # pyright: ignore[reportMissingImports]
    Aircraft,
    LogbookPhoto,
    LogbookPhotoUpdate,
    Role,
    Tenant,
    TenantUser,
    User,
    db,
)
from PIL import Image
from services import logbook_archive  # pyright: ignore[reportMissingImports]

_T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _world(app, role=Role.ADMIN, email="arch@example.com", registration="OO-AR"):
    with app.app_context():
        tenant = Tenant(name="Archive Hangar")
        db.session.add(tenant)
        db.session.flush()
        user = User(email=email, password_hash=_pw_hash.hash("pw"), is_active=True)
        db.session.add(user)
        db.session.flush()
        db.session.add(TenantUser(user_id=user.id, tenant_id=tenant.id, role=role))
        ac = Aircraft(
            tenant_id=tenant.id, registration=registration, make="Robin", model="DR400"
        )
        db.session.add(ac)
        db.session.commit()
        return user.id, tenant.id, ac.id


def _login(client, user_id):
    with client.session_transaction() as sess:
        sess["user_id"] = user_id


def _folder(app) -> Path:
    folder = Path(app.config["UPLOAD_FOLDER"]) / "logbook-photos"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _page(app, size, name) -> str:
    """A synthetic page photo on disk; its size identifies it in the PDF."""
    filename = f"archive-{name}.jpg"
    Image.new("RGB", size, "white").save(_folder(app) / filename, "JPEG")
    return filename


def _update(app, uid, tid, ac, minutes, photos, reading=None):
    """An update taken `minutes` after _T0 with (book, slot, filename[, spread])
    photos, and what the logbook reader read on them (stored as JSON)."""
    with app.app_context():
        update = LogbookPhotoUpdate(
            tenant_id=tid,
            created_by_user_id=uid,
            aircraft_id=ac,
            created_at=_T0 + timedelta(minutes=minutes),
            reading_result=None if reading is None else json.dumps(reading),
        )
        db.session.add(update)
        db.session.flush()
        for book, slot, filename, *spread in photos:
            db.session.add(
                LogbookPhoto(
                    update_id=update.id,
                    book=book,
                    slot=slot,
                    filename=filename,
                    spread=spread[0] if spread else 1,
                )
            )
        db.session.commit()


def _rows(count, date="2026-03-01", place="EBAW", time="10:00", spread=None):
    """`count` read rows of one spread, the first one identifying the page."""
    rows = []
    for n in range(count):
        fields = {
            "date": {"value": date if n == 0 else "2026-03-09"},
            "from": {"value": place if n == 0 else "EBGB"},
            "takeoff": {"value": time if n == 0 else "14:00"},
            "departure": {"value": time if n == 0 else "14:00"},
        }
        row = {"row": n + 1, "status": "new", "fields": fields}
        if spread is not None:
            row["spread"] = spread
        rows.append(row)
    return rows


def _media_boxes(pdf: bytes) -> list[tuple[int, int]]:
    """Page sizes in points, in page order (Pillow writes one image per page)."""
    boxes = re.findall(rb"/MediaBox \[ ?0 0 ([\d.]+) ([\d.]+) ?\]", pdf)
    return [(round(float(w)), round(float(h))) for w, h in boxes]


def _points(size):
    return tuple(round(v * 72 / logbook_archive.PDF_RESOLUTION) for v in size)


class TestPilotLogbookPdf:
    def test_pages_in_the_order_they_were_taken_left_before_right(self, app, client):
        uid, tid, ac = _world(app)
        later_right = _page(app, (300, 100), "p-later-right")
        later_left = _page(app, (100, 300), "p-later-left")
        first = _page(app, (200, 100), "p-first")
        airframe = _page(app, (500, 100), "p-airframe")
        # Inserted out of order: the newer update first, its right page first.
        _update(
            app,
            uid,
            tid,
            None,
            10,
            [("pilot", "right", later_right), ("pilot", "left", later_left)],
        )
        _update(
            app,
            uid,
            tid,
            ac,
            0,
            [("pilot", "left", first), ("airframe", "left", airframe)],
        )
        _login(client, uid)
        r = client.get("/logbook-photos/archive/pilot.pdf")
        assert r.status_code == 200
        assert r.mimetype == "application/pdf"
        assert "attachment" in r.headers["Content-Disposition"]
        assert _media_boxes(r.data) == [
            _points((200, 100)),
            _points((100, 300)),
            _points((300, 100)),
        ]

    def test_another_pilots_pages_are_not_included(self, app, client):
        uid, tid, _ac = _world(app)
        with app.app_context():
            other = User(email="other@example.com", password_hash="x", is_active=True)
            db.session.add(other)
            db.session.flush()
            db.session.add(TenantUser(user_id=other.id, tenant_id=tid, role=Role.PILOT))
            db.session.commit()
            other_id = other.id
        _update(
            app, other_id, tid, None, 0, [("pilot", "left", _page(app, (50, 50), "o"))]
        )
        _login(client, uid)
        r = client.get("/logbook-photos/archive/pilot.pdf")
        assert r.status_code == 302
        assert r.headers["Location"].endswith("/logbook-photos/archive/")

    def test_missing_and_damaged_files_are_left_out(self, app, client):
        uid, tid, _ac = _world(app)
        broken = "archive-broken.jpg"
        (_folder(app) / broken).write_bytes(b"not an image")
        good = _page(app, (120, 80), "good")
        _update(
            app,
            uid,
            tid,
            None,
            0,
            [("pilot", "left", "archive-gone.jpg"), ("pilot", "right", broken)],
        )
        _update(app, uid, tid, None, 5, [("pilot", "left", good)])
        _login(client, uid)
        r = client.get("/logbook-photos/archive/pilot.pdf")
        assert _media_boxes(r.data) == [_points((120, 80))]

    def test_large_photos_are_scaled_down(self, app):
        uid, tid, _ac = _world(app)
        big = _page(app, (logbook_archive.PDF_MAX_SIDE * 2, 100), "big")
        _update(app, uid, tid, None, 0, [("pilot", "left", big)])
        with app.app_context():
            pages = logbook_archive.pilot_pages(tid, uid)
            pdf = logbook_archive.build_pdf(_folder(app), pages)
        assert _media_boxes(pdf) == [_points((logbook_archive.PDF_MAX_SIDE, 50))]

    def test_without_pilot_access_is_forbidden(self, app, client):
        uid, _tid, _ac = _world(app, role=Role.VIEWER)
        _login(client, uid)
        assert client.get("/logbook-photos/archive/pilot.pdf").status_code == 403
        assert client.get("/logbook-photos/archive/").status_code == 403


class TestAirframeLogbookPdf:
    def test_every_photographers_pages_of_that_aircraft(self, app, client):
        uid, tid, ac = _world(app, registration="OO-A/R")
        with app.app_context():
            other = Aircraft(tenant_id=tid, registration="OO-XX", make="P", model="J3")
            db.session.add(other)
            db.session.commit()
            other_ac = other.id
        _update(
            app, uid, tid, ac, 0, [("airframe", "left", _page(app, (60, 40), "a1"))]
        )
        _update(
            app,
            uid,
            tid,
            other_ac,
            1,
            [("airframe", "left", _page(app, (90, 40), "a2"))],
        )
        _update(app, uid, tid, ac, 2, [("pilot", "left", _page(app, (70, 40), "a3"))])
        _login(client, uid)
        r = client.get(f"/logbook-photos/archive/aircraft/{ac}.pdf")
        assert r.status_code == 200
        assert (
            'filename="airframe-logbook-OO-AR.pdf"' in r.headers["Content-Disposition"]
        )
        assert _media_boxes(r.data) == [_points((60, 40))]

    def test_an_aircraft_without_pages_redirects_with_a_message(self, app, client):
        uid, _tid, ac = _world(app)
        _login(client, uid)
        r = client.get(
            f"/logbook-photos/archive/aircraft/{ac}.pdf", follow_redirects=True
        )
        assert "No photographed page of this logbook" in r.get_data(as_text=True)

    def test_an_aircraft_of_another_hangar_is_not_found(self, app, client):
        uid, _tid, _ac = _world(app)
        _other_uid, _other_tid, other_ac = _world(
            app, email="b@example.com", registration="OO-BB"
        )
        _login(client, uid)
        r = client.get(f"/logbook-photos/archive/aircraft/{other_ac}.pdf")
        assert r.status_code == 404
        assert (
            client.get("/logbook-photos/archive/aircraft/999999.pdf").status_code == 404
        )

    def test_an_aircraft_the_pilot_may_not_access_is_not_found(self, app, client):
        uid, tid, ac = _world(app, role=Role.PILOT)
        _update(app, uid, tid, ac, 0, [("airframe", "left", _page(app, (60, 40), "n"))])
        _login(client, uid)
        assert (
            client.get(f"/logbook-photos/archive/aircraft/{ac}.pdf").status_code == 404
        )


class TestArchivePage:
    def test_lists_the_logbooks_with_pages_and_their_downloads(self, app, client):
        uid, tid, ac = _world(app)
        with app.app_context():
            empty = Aircraft(tenant_id=tid, registration="OO-EM", make="P", model="J3")
            db.session.add(empty)
            db.session.commit()
        _update(
            app,
            uid,
            tid,
            ac,
            0,
            [
                ("airframe", "left", _page(app, (60, 40), "l1")),
                ("pilot", "left", _page(app, (60, 40), "l2")),
                ("pilot", "right", _page(app, (60, 40), "l3")),
            ],
        )
        _login(client, uid)
        html = client.get("/logbook-photos/archive/").get_data(as_text=True)
        assert "My pilot logbook" in html and "2 pages" in html
        assert "OO-AR" in html and "one page" in html
        assert "OO-EM" not in html
        assert (
            f'hx-boost="false" href="/logbook-photos/archive/aircraft/{ac}.pdf"' in html
        )
        assert 'hx-boost="false" href="/logbook-photos/archive/pilot.pdf"' in html

    def test_empty_archive_says_so(self, app, client):
        uid, _tid, _ac = _world(app)
        _login(client, uid)
        html = client.get("/logbook-photos/archive/").get_data(as_text=True)
        assert "No logbook page photographed yet" in html

    def test_pending_photos_page_links_to_the_archive(self, app, client):
        uid, _tid, _ac = _world(app)
        _login(client, uid)
        html = client.get("/logbook-photos/").get_data(as_text=True)
        assert 'href="/logbook-photos/archive/"' in html


class TestOnePhotoPerPage:
    """A page photographed again as it fills up is kept once, from its
    latest photo, at the place of its first one."""

    def test_a_page_photographed_again_replaces_its_earlier_photo(self, app, client):
        uid, tid, _ac = _world(app)
        first = _page(app, (100, 200), "same-first")
        other = _page(app, (300, 100), "same-other")
        fuller = _page(app, (120, 240), "same-fuller")
        _update(app, uid, tid, None, 0, [("pilot", "left", first)], {"pilot": _rows(3)})
        _update(
            app,
            uid,
            tid,
            None,
            10,
            [("pilot", "left", other)],
            {"pilot": _rows(2, date="2026-02-01")},
        )
        _update(
            app, uid, tid, None, 20, [("pilot", "left", fuller)], {"pilot": _rows(7)}
        )
        _login(client, uid)
        pdf = client.get("/logbook-photos/archive/pilot.pdf")
        # The fuller photo takes the first one's place, before the other page.
        assert _media_boxes(pdf.data) == [_points((120, 240)), _points((300, 100))]
        page = client.get("/logbook-photos/archive/").get_data(as_text=True)
        assert "2 pages" in page
        assert "one earlier photo of the same page left out" in page

    def test_an_airframe_spread_of_two_photos_is_replaced_whole(self, app, client):
        uid, tid, ac = _world(app)
        old_left = _page(app, (100, 100), "af-old-left")
        old_right = _page(app, (110, 100), "af-old-right")
        new_left = _page(app, (200, 100), "af-new-left")
        reading = {"airframe": _rows(2)}
        _update(
            app,
            uid,
            tid,
            ac,
            0,
            [("airframe", "left", old_left), ("airframe", "right", old_right)],
            reading,
        )
        _update(
            app,
            uid,
            tid,
            ac,
            5,
            [("airframe", "left", new_left)],
            {"airframe": _rows(2)},
        )
        _login(client, uid)
        pdf = client.get(f"/logbook-photos/archive/aircraft/{ac}.pdf")
        assert _media_boxes(pdf.data) == [_points((200, 100))]
        page = client.get("/logbook-photos/archive/").get_data(as_text=True)
        assert "2 earlier photos of the same pages left out" in page

    def test_photos_that_differ_or_were_not_read_are_all_kept(self, app):
        uid, tid, _ac = _world(app)
        cases = [
            ({"pilot": _rows(5)}, "kept-a"),
            ({"pilot": _rows(3)}, "kept-fewer-rows"),  # fewer rows: not the same
            (None, "kept-unread"),
            ({"pilot": _rows(4, place="", time="")}, "kept-no-place"),
            ({"pilot": _rows(4, date="")}, "kept-no-date"),
            ({"pilot": []}, "kept-no-rows"),
            ({"pilot": [{"fields": "?"}]}, "kept-bad-fields"),
            ({"pilot": {"rows": 1}}, "kept-bad-rows"),
            (7, "kept-not-a-reading"),
        ]
        for minutes, (reading, name) in enumerate(cases):
            filename = _page(app, (100, 100), name)
            _update(
                app, uid, tid, None, minutes, [("pilot", "left", filename)], reading
            )
        with app.app_context():
            update = LogbookPhotoUpdate.query.order_by(LogbookPhotoUpdate.id).first()
            update.reading_result = "not json"  # replaces kept-a's own reading
            db.session.commit()
            pages, replaced = logbook_archive.current_pages(
                logbook_archive.pilot_pages(tid, uid)
            )
            assert replaced == 0
            assert len(pages) == len(cases)

    def test_readings_stored_as_a_list_of_airframe_rows(self, app):
        uid, tid, ac = _world(app)
        for minutes, name in enumerate(("list-old", "list-new")):
            filename = _page(app, (100, 100), name)
            _update(app, uid, tid, ac, minutes, [("airframe", "left", filename)])
            with app.app_context():
                update = LogbookPhotoUpdate.query.order_by(
                    LogbookPhotoUpdate.id.desc()
                ).first()
                update.reading_result = json.dumps(_rows(2))
                db.session.commit()
        with app.app_context():
            pages, replaced = logbook_archive.current_pages(
                logbook_archive.airframe_pages(tid, ac)
            )
            assert [p.filename for p in pages] == ["archive-list-new.jpg"]
            assert replaced == 1

    def test_an_updates_spreads_come_in_reading_order(self, app, client):
        uid, tid, _ac = _world(app)
        s2 = _page(app, (300, 100), "spread-2")
        s1_right = _page(app, (200, 100), "spread-1-right")
        s1_left = _page(app, (100, 100), "spread-1-left")
        reading = {"pilot": _rows(2, spread=1) + _rows(2, date="2026-04-01", spread=2)}
        _update(
            app,
            uid,
            tid,
            None,
            0,
            [
                ("pilot", "left", s2, 2),
                ("pilot", "right", s1_right, 1),
                ("pilot", "left", s1_left, 1),
            ],
            reading,
        )
        _login(client, uid)
        pdf = client.get("/logbook-photos/archive/pilot.pdf")
        assert _media_boxes(pdf.data) == [
            _points((100, 100)),
            _points((200, 100)),
            _points((300, 100)),
        ]


class TestStraightenedPages:
    def test_the_pdf_uses_the_straightened_page_when_there_is_one(self, app, client):
        uid, tid, _ac = _world(app)
        photo = _page(app, (100, 300), "raw-photo")
        straight = _page(app, (300, 100), "straightened")
        gone_photo = _page(app, (200, 200), "raw-other")
        _update(app, uid, tid, None, 0, [("pilot", "left", photo)])
        _update(app, uid, tid, None, 5, [("pilot", "left", gone_photo)])
        with app.app_context():
            first, second = LogbookPhoto.query.order_by(LogbookPhoto.id).all()
            first.page_filename = straight
            second.page_filename = "missing.jpg"  # its file is gone: the photo
            db.session.commit()
        _login(client, uid)
        pdf = client.get("/logbook-photos/archive/pilot.pdf")
        assert _media_boxes(pdf.data) == [_points((300, 100)), _points((200, 200))]
