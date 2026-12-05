"""Landings a GPS track shows, touch-and-goes included (#759):

- services.gps_import counts a brief low, slow touchdown between two
  airborne stretches as a landing — not a low pass, a slow pass well above
  the field, a go-around that never levels off on the runway, a bounce
  twice, or a touchdown at a field the recording never stood on;
- the count travels with the segment's GeoJSON to GpsTrack.landing_count,
  summed over a combined track's parts (services.gps_link);
- the Data checks flag a flight whose logged landings differ.
"""

from datetime import UTC, date, datetime, time, timedelta

import pytest  # pyright: ignore[reportMissingImports]
from aircraft import gps_import  # pyright: ignore[reportMissingImports]
from aircraft.gps_import import (  # pyright: ignore[reportMissingImports]
    TrackPoint,
    _count_landings,
    _summed_landings,
    detect_segments,
    merge_segments_logged_as_one,
)
from models import Flight, GpsTrack, db  # pyright: ignore[reportMissingImports]
from services import data_checks as dc  # pyright: ignore[reportMissingImports]
from services.gps_link import (  # pyright: ignore[reportMissingImports]
    link_track,
    track_landings,
)
from services.gps_removal import (  # pyright: ignore[reportMissingImports]
    remove_part,
    restore,
)

from tests.test_data_checks import (  # pyright: ignore[reportMissingImports]
    EBAW,
    EDBK,
    _finish_jobs,  # noqa: F401 -- pytest fixture
    _line,
    _results_page,
)
from tests.test_gps_import import (  # pyright: ignore[reportMissingImports]
    _login,
    _make_user_and_aircraft,
)

FIELD_ALT = 100.0
_START = datetime(2025, 6, 1, 10, 0, tzinfo=UTC)
_STEP_S = 2


@pytest.fixture(autouse=True)
def _no_catalogue(monkeypatch):
    """The synthetic recordings fly in a world without catalogue airfields
    (each test that wants one adds it): heights come from where the
    recording stood on the ground."""
    monkeypatch.setattr(gps_import, "_airfield_elevations", lambda: ())


class _Track:
    """A synthetic recording, one point every _STEP_S seconds, built from
    phases of linearly changing speed and altitude."""

    def __init__(self) -> None:
        self.points: list[TrackPoint] = []

    def phase(
        self,
        seconds: int,
        speed: tuple[float, float],
        alt: tuple[float, float],
        lat: float = 51.0,
    ) -> "_Track":
        n = seconds // _STEP_S
        for i in range(n):
            frac = i / max(n - 1, 1)
            self.points.append(
                TrackPoint(
                    lat=lat,
                    lon=4.5,
                    alt_m=FIELD_ALT + alt[0] + (alt[1] - alt[0]) * frac,
                    speed_kt=speed[0] + (speed[1] - speed[0]) * frac,
                    utc_dt=_START + timedelta(seconds=len(self.points) * _STEP_S),
                )
            )
        return self

    def taxi_out(self) -> "_Track":
        return self.phase(60, (8, 8), (0, 0)).phase(10, (20, 55), (0, 0))

    def circuit(
        self, lat: float = 51.0, start: float = 0.0, to: float = 0.0
    ) -> "_Track":
        """Climb out (from *start* metres above the field), downwind, and an
        approach down to *to* metres above it (the runway by default)."""
        return (
            self.phase(90, (65, 70), (start, 300), lat)
            .phase(120, (90, 90), (300, 300), lat)
            .phase(90, (75, 65), (300, to), lat)
        )

    def touch_and_go(self, lat: float = 51.0, height: float = 0.0) -> "_Track":
        return self.phase(10, (50, 45), (height, height), lat)

    def full_stop(self) -> "_Track":
        return self.phase(16, (50, 32), (0, 0)).phase(60, (20, 5), (0, 0))


def _landings(track: _Track) -> int:
    return _count_landings(track.points)


class TestTouchAndGoDetection:
    def test_circuit_with_two_touch_and_goes_then_a_full_stop(self):
        t = _Track().taxi_out().circuit().touch_and_go()
        t.circuit().touch_and_go().circuit().full_stop()
        assert _landings(t) == 3
        (segment,) = detect_segments(t.points)
        assert segment.landing_count == 3
        assert segment.track_geojson["properties"]["landings"] == 3

    def test_low_pass_above_the_runway_is_not_a_landing(self):
        t = _Track().taxi_out().circuit(to=20)
        t.phase(10, (85, 85), (20, 20)).circuit(start=20).full_stop()
        assert _landings(t) == 1

    def test_slow_pass_well_above_the_field_is_not_a_landing(self):
        t = _Track().taxi_out().circuit(to=30)
        t.touch_and_go(height=30).circuit(start=30).full_stop()
        assert _landings(t) == 1

    def test_a_bounce_is_one_landing(self):
        t = _Track().taxi_out().circuit().touch_and_go()
        t.phase(6, (55, 55), (15, 15)).touch_and_go().circuit().full_stop()
        assert _landings(t) == 2

    def test_one_low_fix_is_not_a_touchdown(self):
        t = _Track().taxi_out().phase(90, (65, 70), (0, 300))
        t.phase(90, (75, 65), (300, 20)).phase(2, (45, 45), (0, 0))
        t.phase(90, (65, 70), (20, 300)).circuit(start=300).full_stop()
        assert _landings(t) == 1

    def test_a_go_around_is_not_a_landing(self):
        """Down to just above the runway and straight back up: the bottom
        of a V, never level along the runway."""
        t = _Track().taxi_out().circuit(to=3).circuit(start=3).full_stop()
        assert _landings(t) == 1

    def test_touchdown_read_some_metres_high_still_counts(self):
        """GPS altitude on the runway can read ~10 m off what the
        recording showed on the ground: a level roll there still counts."""
        t = _Track().taxi_out().circuit(to=12).touch_and_go(height=12)
        t.circuit(start=12).full_stop()
        assert _landings(t) == 2

    def test_touchdown_where_it_never_stood_is_not_counted(self):
        away = 51.3  # ≈ 33 km north: no ground point of this recording there
        t = _Track().taxi_out().circuit(away).touch_and_go(away)
        t.circuit().full_stop()
        assert _landings(t) == 1

    def test_touchdown_at_a_catalogue_field_it_never_stood_on(self, monkeypatch):
        # Measured against the field's published elevation, corrected by the
        # recording's own GPS offset (+25 m on the ground at the home field).
        away = 51.3
        monkeypatch.setattr(
            gps_import,
            "_airfield_elevations",
            lambda: ((51.0, 4.5, FIELD_ALT - 25), (away, 4.5, FIELD_ALT - 25)),
        )
        t = _Track().taxi_out().circuit(away).touch_and_go(away)
        t.circuit().full_stop()
        assert _landings(t) == 2

    def test_catalogue_elevation_and_distance(self, monkeypatch):
        monkeypatch.undo()
        gps_import._airfield_elevations.cache_clear()
        fields = gps_import._airfield_elevations()
        assert fields and all(len(f) == 3 for f in fields)
        lat, lon, elev = fields[0]
        here = TrackPoint(lat=lat, lon=lon, alt_m=0.0, speed_kt=0.0, utc_dt=_START)
        assert gps_import._field_elevation(here) == elev
        far = TrackPoint(lat=lat, lon=lon + 1.0, alt_m=0.0, speed_kt=0.0, utc_dt=_START)
        assert gps_import._field_elevation(far) != elev or len(fields) > 1

    def test_no_ground_points_no_touch_and_goes(self):
        t = _Track().circuit().touch_and_go().circuit()
        assert _landings(t) == 0


class TestTrackVouches:
    def test_recording_ending_in_flight_tells_no_count(self):
        t = _Track().taxi_out().circuit().touch_and_go().circuit(to=300)
        t.phase(60, (90, 90), (300, 300))
        (segment,) = detect_segments(t.points)
        assert segment.landing_count == 1
        assert segment.track_geojson["properties"]["landings"] is None

    def test_ground_only_has_none(self):
        (segment,) = detect_segments(_Track().phase(120, (8, 8), (0, 0)).points)
        assert segment.track_geojson["properties"]["landings"] == 0

    def test_merged_legs_sum_or_tell_nothing(self):
        first = _Track().taxi_out().circuit().full_stop()
        (a,) = detect_segments(first.points)
        b = detect_segments(first.points)[0]
        assert _summed_landings([a, b]) == 2
        b.track_geojson["properties"]["landings"] = None
        assert _summed_landings([a, b]) is None

    def test_legs_logged_as_one_keep_the_sum(self):
        t = _Track().taxi_out().circuit().full_stop()
        t.phase(400, (0, 0), (0, 0)).taxi_out().circuit().full_stop()
        segments = detect_segments(t.points)
        assert len(segments) == 2
        from aircraft.gps_import import (  # pyright: ignore[reportMissingImports]
            LoggedFlightWindow,
        )

        window = LoggedFlightWindow(
            start_utc=segments[0].block_off_utc,
            end_utc=segments[1].block_on_utc,
            departure_icao=None,
            arrival_icao=None,
        )
        (merged,) = merge_segments_logged_as_one(segments, t.points, [window])
        assert merged.track_geojson["properties"]["landings"] == 2


def _geojson(landings):
    return {**_line(EBAW, EDBK), "properties": {"landings": landings}}


class TestTrackLandings:
    def test_reading_the_stored_count(self):
        assert track_landings(_geojson(2)) == 2
        assert track_landings(_geojson(None)) is None
        assert track_landings(_geojson(True)) is None
        assert track_landings(_line(EBAW, EDBK)) is None
        assert track_landings(None) is None

    def test_parts_add_up_taxi_parts_have_none(self):
        parts = [{"landings": 1}, {"taxi": True}, {"landings": 2}]
        assert track_landings({"properties": {"parts": parts}}) == 3
        parts.append({"landings": None})
        assert track_landings({"properties": {"parts": parts}}) is None
        assert track_landings({"properties": {"parts": ["junk"]}}) is None

    def test_stored_on_the_track_and_combined(self, app, tmp_path):
        _uid, tid, ac_id = _make_user_and_aircraft(app)
        with app.app_context():
            flight = Flight(aircraft_id=ac_id, date=date(2025, 6, 1))
            db.session.add(flight)
            db.session.flush()
            track = link_track(
                flight,
                geojson=_geojson(2),
                files=[],
                block_off=_START,
                block_on=_START + timedelta(hours=1),
            )
            db.session.flush()
            assert track.landing_count == 2
            link_track(
                flight,
                geojson=_geojson(1),
                files=[],
                block_off=_START + timedelta(hours=2),
                block_on=_START + timedelta(hours=3),
            )
            db.session.flush()
            assert track.landing_count == 3
            removal = remove_part(
                flight, 1, tenant_id=tid, user_id=None, upload_folder=str(tmp_path)
            )
            db.session.flush()
            assert track.landing_count == 2
            restore(removal, str(tmp_path))
            db.session.flush()
            assert track.landing_count == 3

    def test_old_tracks_tell_nothing(self, app):
        with app.app_context():
            track = GpsTrack(geojson=_line(EBAW, EDBK))
            db.session.add(track)
            db.session.flush()
            assert track.landing_count is None


class TestLandingsDataCheck:
    def test_compares_logged_with_track(self):
        flight = Flight(id=1, aircraft_id=1, date=date(2025, 6, 1))
        assert dc.check_track_landings(flight, None) is None
        assert dc.check_track_landings(flight, 2) is None  # nothing logged
        flight.landings_day = 1
        finding = dc.check_track_landings(flight, 3)
        assert (finding.kind, finding.logged, finding.gps) == (
            dc.GPS_LANDINGS,
            "1",
            "3",
        )
        assert finding.suggestion == ""
        assert finding.key == "gps_landings:1:3"
        flight.landings_night = 2
        assert dc.check_track_landings(flight, 3) is None
        flight.landing_count = 3
        flight.landings_day = 9  # the airframe total comes first
        assert dc.check_track_landings(flight, 3) is None
        flight.landing_count = 0
        assert dc.check_track_landings(flight, 3).logged == "0"
        assert dc.GPS_LANDINGS in dc.PILOT_KINDS

    def test_listed_on_the_data_checks_page(self, app, client):
        uid, _tid, ac_id = _make_user_and_aircraft(app)
        with app.app_context():
            track = GpsTrack(
                geojson={**_line(EBAW, EBAW), "properties": {"landings": 3}},
                block_off_utc=datetime(2025, 3, 18, 9, 5, tzinfo=UTC),
                block_on_utc=datetime(2025, 3, 18, 10, 50, tzinfo=UTC),
            )
            db.session.add(track)
            db.session.flush()
            flight = Flight(
                aircraft_id=ac_id,
                pic_user_id=uid,
                date=date(2025, 3, 18),
                departure_icao="EBAW",
                arrival_icao="EBAW",
                departure_time=time(9, 0),
                arrival_time=time(11, 0),
                landing_count=1,
                gps_track_id=track.id,
            )
            db.session.add(flight)
            db.session.commit()
            fid = flight.id
            assert [
                (f.flight_id, f.kind, f.logged, f.gps)
                for f in dc.aircraft_findings(ac_id)
            ] == [(fid, dc.GPS_LANDINGS, "1", "3")]
            assert [f.kind for f in dc.pilot_open_findings(uid)] == [dc.GPS_LANDINGS]
            assert dc.find(db.session.get(Flight, fid), "gps_landings:1:3") is not None
            db.session.commit()
        _login(client, uid)
        page = _results_page(client, "/config/data-checks?kind=gps_landings").text
        assert "Landings differ from the GPS track (1)" in page
        assert "GPS track: 3" in page
        assert "touch-and-goes" in page
        assert "Use the GPS value" not in page
