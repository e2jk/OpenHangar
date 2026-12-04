"""
Tests for the landings shown on each segment card of the GPS import review
(aircraft and pilot imports): the GPS count, touch-and-goes included, and —
when the matched flight logs a different number — that number next to it.
Nothing is corrected.
"""

import io
from datetime import date, time
from types import SimpleNamespace

from models import Flight, db  # pyright: ignore[reportMissingImports]

from tests.test_gps_import import _gpx_bytes  # pyright: ignore[reportMissingImports]
from tests.test_gps_near_date_match import (  # pyright: ignore[reportMissingImports]
    _login,
    _world,
)


def _geojson(landings):
    return {"type": "Feature", "properties": {"landings": landings}}


def _logged(landing_count=None, day=None, night=None):
    return SimpleNamespace(
        id=1,
        aircraft_id=1,
        date=date(2024, 6, 1),
        landing_count=landing_count,
        landings_day=day,
        landings_night=night,
    )


def _landings(seg, flight):
    from aircraft.routes import _set_segment_landings  # pyright: ignore[reportMissingImports]

    _set_segment_landings(seg, flight)
    return seg["gps_landings"], seg["logged_landings"]


class TestSetSegmentLandings:
    def test_gps_count_and_differing_logged_count(self, app):
        seg = {"track_geojson": _geojson(4)}
        with app.app_context():
            assert _landings(seg, _logged(landing_count=1)) == (4, 1)
            # A pilot entry: its day and night landings.
            assert _landings(seg, _logged(day=2, night=1)) == (4, 3)

    def test_same_count_or_nothing_logged_shows_no_difference(self, app):
        seg = {"track_geojson": _geojson(3)}
        with app.app_context():
            assert _landings(seg, _logged(landing_count=3)) == (3, None)
            assert _landings(seg, _logged()) == (3, None)
            assert _landings(seg, None) == (3, None)
            # An ambiguous match: no flight to compare with yet.
            seg["matched_ambiguous"] = True
            assert _landings(seg, _logged(landing_count=1)) == (3, None)

    def test_no_count_shows_nothing(self, app):
        with app.app_context():
            # Started or ended in flight: the track can't tell.
            seg = {"track_geojson": _geojson(None)}
            assert _landings(seg, _logged(landing_count=1)) == (None, None)
            # A ground run.
            seg = {"track_geojson": _geojson(0), "is_ground_only": True}
            assert _landings(seg, _logged(landing_count=1)) == (None, None)


class TestReviewPage:
    def test_aircraft_review_shows_logged_difference(self, client, app):
        uid, ac_id, _ids = _world(app, "rl1@example.com", [])
        with app.app_context():
            f = Flight(
                aircraft_id=ac_id,
                date=date(2024, 6, 1),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                departure_time=time(10, 0),
                arrival_time=time(10, 3),
                landing_count=3,
            )
            db.session.add(f)
            db.session.commit()
        _login(client, uid)
        client.post(
            f"/aircraft/{ac_id}/gps-import",
            data={"gps_files": (io.BytesIO(_gpx_bytes()), "f.gpx")},
            content_type="multipart/form-data",
        )
        page = client.get(f"/aircraft/{ac_id}/gps-import/review").text
        assert "· one landing" in page
        assert "logbook: 3 landings" in page
        assert "The GPS count includes touch-and-goes." in page

    def test_pilot_review_shows_gps_count(self, client, app):
        uid, _ac_id, _ids = _world(app, "rl2@example.com", [], pilot=True)
        _login(client, uid)
        client.post(
            "/pilot/gps-import",
            data={"gps_files": (io.BytesIO(_gpx_bytes()), "f.gpx")},
            content_type="multipart/form-data",
        )
        page = client.get("/pilot/gps-import/review").text
        assert "· one landing" in page
        assert "logbook:" not in page
