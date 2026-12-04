"""Tests for Phase 30: GPS log import (parsers, classification, segments, routes)."""

import decimal
import io
import json
import os
import re
import tempfile
from datetime import UTC, date, datetime, time, timedelta
from textwrap import dedent
from unittest.mock import patch

import pw_hash as _pw_hash  # pyright: ignore[reportMissingImports]
import pytest
from aircraft.gps_import import (  # pyright: ignore[reportMissingImports]
    InvalidReviewCut,
    ParsedGpsFile,
    TrackPoint,
    _extract_icao_hints,
    _haversine_km,
    _load_airports,
    _reset_airports_cache,
    _score_gps_candidate,
    _split_into_raw_groups,
    apply_review_cuts,
    build_geojson,
    classify_track,
    detect_format,
    detect_segments,
    downsample_track,
    merge_and_sort,
    parse_gps_file,
    resolve_icao,
)
from flask import Flask
from flask.testing import FlaskClient
from models import (  # pyright: ignore[reportMissingImports]
    Aircraft,
    AircraftGpsImportBatch,
    Flight,
    Role,
    Tenant,
    TenantUser,
    User,
    db,
)

# ── Helpers ───────────────────────────────────────────────────────────────────


def _utc(h: int, m: int = 0, s: int = 0) -> datetime:
    return datetime(2024, 6, 1, h, m, s, tzinfo=UTC)


def _tp(
    speed_kt: float,
    *,
    h: int = 10,
    m: int = 0,
    s: int = 0,
    lat: float = 51.0,
    lon: float = 4.5,
    alt_m: float = 0.0,
) -> TrackPoint:
    return TrackPoint(
        lat=lat, lon=lon, alt_m=alt_m, speed_kt=speed_kt, utc_dt=_utc(h, m, s)
    )


# ── Sample GPS file bytes ─────────────────────────────────────────────────────


def _gpx_bytes(
    name: str = "EBNM NAMUR - EBAW ANTWERPEN", speeds_ms: list | None = None
) -> bytes:
    if speeds_ms is None:
        speeds_ms = [0.0, 20.0, 20.0, 0.0]
    trkpts = ""
    for i, spd in enumerate(speeds_ms):
        t = f"2024-06-01T10:0{i}:00Z"
        trkpts += f"""
      <trkpt lat="51.{i}" lon="4.{i}">
        <ele>100</ele>
        <speed>{spd}</speed>
        <time>{t}</time>
      </trkpt>"""
    return dedent(f"""<?xml version="1.0"?>
    <gpx xmlns="http://www.topografix.com/GPX/1/1">
      <trk>
        <name>{name}</name>
        <trkseg>{trkpts}
        </trkseg>
      </trk>
    </gpx>
    """).encode()


def _kml_bytes(name: str = "EBNM - EBAW") -> bytes:
    return dedent(
        """<?xml version="1.0"?>
    <kml xmlns="http://www.opengis.net/kml/2.2"
         xmlns:gx="http://www.google.com/kml/ext/2.2">
      <Document>
        <Placemark>
          <name>"""
        + name
        + """</name>
          <gx:Track>
            <when>2024-06-01T10:00:00Z</when>
            <when>2024-06-01T10:30:00Z</when>
            <gx:coord>4.46 51.19 100</gx:coord>
            <gx:coord>4.46 51.50 150</gx:coord>
          </gx:Track>
        </Placemark>
      </Document>
    </kml>
    """
    ).encode()


def _garmin_csv_bytes(icao: str = "EBNM") -> bytes:
    header = (
        "#airframe_info,unit_software_part_number=006-C0873-00,"
        "unit_software_version=3.30,product=G1000,airframe_name=N12345\n"
        "lcl date,lcl time,utcofst,latitude,longitude,altmsl,gndsped,gpsfix\n"
        "Lcl Date,Lcl Time,UTCOfst,Latitude,Longitude,AltMSL,GndSpd,GPSfix\n"
    )
    rows = (
        "2024-06-01,12:00:00,+02:00,51.19,4.46,328,0,3D\n"
        "2024-06-01,12:15:00,+02:00,51.30,4.50,1000,65,3D\n"
        "2024-06-01,12:30:00,+02:00,51.46,4.46,328,0,3D\n"
    )
    return (header + rows).encode()


def _garmin_csv_named(icao: str = "EBNM") -> bytes:
    """Return Garmin CSV with the departure airport hint in the filename context."""
    return _garmin_csv_bytes(icao)


# ── Format detection ──────────────────────────────────────────────────────────


class TestDetectFormat:
    def test_gpx_extension(self):
        assert detect_format(b"", "track.gpx") == "gpx"

    def test_kml_extension(self):
        assert detect_format(b"", "flight.kml") == "kml"

    def test_garmin_csv_sniffed(self):
        data = b"#airframe_info,unit=G1000\nheader\ncols\n"
        assert detect_format(data, "log_240601_120000_EBNM.csv") == "garmin_csv"

    def test_unknown_csv_raises(self):
        with pytest.raises(ValueError):
            detect_format(b"date,time\n", "export.csv")

    def test_unsupported_extension_raises(self):
        with pytest.raises(ValueError):
            detect_format(b"", "track.nmea")


# ── ICAO hint extraction ──────────────────────────────────────────────────────


class TestExtractIcaoHints:
    def test_two_icao_codes(self):
        dep, arr = _extract_icao_hints("EBNM NAMUR - EBAW ANTWERPEN")
        assert dep == "EBNM"
        assert arr == "EBAW"

    def test_single_code_returns_dep_only(self):
        dep, arr = _extract_icao_hints("Departed EBNM")
        assert dep == "EBNM"
        assert arr is None

    def test_no_codes(self):
        dep, arr = _extract_icao_hints("Local flight")
        assert dep is None
        assert arr is None

    def test_multiple_codes_uses_first_and_last(self):
        dep, arr = _extract_icao_hints("EBNM EBAW EBLG EBBR")
        assert dep == "EBNM"
        assert arr == "EBBR"


# ── Haversine ─────────────────────────────────────────────────────────────────


class TestHaversine:
    def test_zero_distance(self):
        assert _haversine_km(51.0, 4.5, 51.0, 4.5) == pytest.approx(0.0)

    def test_known_distance(self):
        # EBNM (51.189, 4.459) to EBAW (51.463, 4.460) ≈ 30.5 km
        d = _haversine_km(51.189, 4.459, 51.463, 4.460)
        assert 28.0 < d < 33.0


# ── classify_track ────────────────────────────────────────────────────────────


class TestClassifyTrack:
    def test_empty_list(self):
        assert classify_track([]) == "empty"

    def test_all_slow(self):
        pts = [_tp(2.0, h=10, m=i) for i in range(5)]
        assert classify_track(pts) == "empty"

    def test_ground_movement_only(self):
        pts = [_tp(8.0, h=10, m=i) for i in range(5)]
        assert classify_track(pts) == "ground_movement"

    def test_brief_fast_not_sustained(self):
        # One 10-second spike above 30kt: not 30 s sustained
        pts = [
            _tp(0.0, h=10, m=0, s=0),
            _tp(35.0, h=10, m=0, s=10),
            _tp(0.0, h=10, m=0, s=20),
        ]
        assert classify_track(pts) == "ground_movement"

    def test_sustained_fast_is_flight(self):
        pts = [_tp(35.0, h=10, m=0, s=i * 10) for i in range(5)]
        assert classify_track(pts) == "flight"


# ── GPX parser ────────────────────────────────────────────────────────────────


class TestParseGpx:
    def test_basic_parse(self):
        data = _gpx_bytes()
        result = parse_gps_file(data, "flight.gpx")
        assert result.format == "gpx"
        assert len(result.trackpoints) == 4

    def test_speed_converted_from_ms(self):
        data = _gpx_bytes(speeds_ms=[0.0, 20.0, 0.0, 0.0])
        result = parse_gps_file(data, "f.gpx")
        # 20 m/s × 1.94384 ≈ 38.88 kt
        assert result.trackpoints[1].speed_kt == pytest.approx(20.0 * 1.94384)

    def test_icao_hints_extracted(self):
        data = _gpx_bytes(name="EBNM NAMUR - EBAW ANTWERPEN")
        result = parse_gps_file(data, "f.gpx")
        assert result.hint_departure_icao == "EBNM"
        assert result.hint_arrival_icao == "EBAW"

    def test_invalid_xml_raises(self):
        with pytest.raises(ValueError, match="Invalid GPX"):
            parse_gps_file(b"not xml", "bad.gpx")

    def test_classification_attached(self):
        data = _gpx_bytes(speeds_ms=[0.0, 0.0, 0.0])
        result = parse_gps_file(data, "f.gpx")
        assert result.classification == "empty"


# ── Garmin CSV parser ─────────────────────────────────────────────────────────


class TestParseGarminCsv:
    def test_device_id_extracted_from_system_id(self):
        header = (
            '#airframe_info,system_id="AABBCC112233",product=G1000\n'
            "units\n"
            "Lcl Date,Lcl Time,UTCOfst,Latitude,Longitude,AltMSL,GndSpd,GPSfix\n"
            "2024-06-01,12:00:00,+00:00,51.0,4.5,100,0,3D\n"
        )
        result = parse_gps_file(header.encode(), "log.csv")
        assert result.device_id == "AABBCC112233"

    def test_no_device_id_when_system_id_absent(self):
        data = _garmin_csv_bytes()  # no system_id in header
        result = parse_gps_file(data, "log.csv")
        assert result.device_id is None

    def test_basic_parse(self):
        data = _garmin_csv_bytes()
        result = parse_gps_file(data, "log_240601_120000_EBNM.csv")
        assert result.format == "garmin_csv"
        assert len(result.trackpoints) == 3

    def test_icao_hint_from_filename(self):
        data = _garmin_csv_bytes()
        result = parse_gps_file(data, "log_240601_120000_EBNM.csv")
        assert result.hint_departure_icao == "EBNM"

    def test_no_icao_hint_short_filename(self):
        data = _garmin_csv_bytes()
        result = parse_gps_file(data, "log.csv")
        assert result.hint_departure_icao is None

    def test_utc_conversion(self):
        data = _garmin_csv_bytes()
        result = parse_gps_file(data, "log_240601_120000_EBNM.csv")
        # Local 12:00 +02:00 → UTC 10:00
        assert result.trackpoints[0].utc_dt.hour == 10
        assert result.trackpoints[0].utc_dt.tzinfo is not None

    def test_altitude_ft_to_m(self):
        data = _garmin_csv_bytes()
        result = parse_gps_file(data, "log_240601_120000_EBNM.csv")
        # 328 ft × 0.3048 ≈ 99.97 m
        assert result.trackpoints[0].alt_m == pytest.approx(328 * 0.3048)

    def test_invalid_fix_rows_skipped(self):
        header = (
            "#airframe_info,product=G1000\n"
            "units\n"
            "Lcl Date,Lcl Time,UTCOfst,Latitude,Longitude,AltMSL,GndSpd,GPSfix\n"
            "2024-06-01,12:00:00,+00:00,51.0,4.5,100,0,NoFix\n"
            "2024-06-01,12:01:00,+00:00,51.1,4.5,100,50,3D\n"
        )
        result = parse_gps_file(header.encode(), "log_240601_120000_EBNM.csv")
        assert len(result.trackpoints) == 1


# ── KML parser ────────────────────────────────────────────────────────────────


class TestParseKml:
    def test_basic_parse(self):
        data = _kml_bytes()
        result = parse_gps_file(data, "flight.kml")
        assert result.format == "kml"
        assert len(result.trackpoints) == 2

    def test_coord_order_lon_lat(self):
        data = _kml_bytes()
        result = parse_gps_file(data, "flight.kml")
        # gx:coord "4.46 51.19 100" → lon=4.46, lat=51.19
        assert result.trackpoints[0].lat == pytest.approx(51.19)
        assert result.trackpoints[0].lon == pytest.approx(4.46)

    def test_speed_derived_from_distance(self):
        data = _kml_bytes()
        result = parse_gps_file(data, "flight.kml")
        # Second point should have a computed speed > 0
        assert result.trackpoints[1].speed_kt > 0

    def test_icao_hints(self):
        data = _kml_bytes(name="EBNM - EBAW")
        result = parse_gps_file(data, "flight.kml")
        assert result.hint_departure_icao == "EBNM"
        assert result.hint_arrival_icao == "EBAW"

    def test_missing_gx_track_raises(self):
        kml = b"""<?xml version="1.0"?>
        <kml xmlns="http://www.opengis.net/kml/2.2"><Document></Document></kml>"""
        with pytest.raises(ValueError, match="No gx:Track"):
            parse_gps_file(kml, "f.kml")


# ── merge_and_sort ────────────────────────────────────────────────────────────


class TestMergeAndSort:
    def test_empty_input(self):
        assert merge_and_sort([]) == []

    def test_skips_empty_files(self):
        f1 = ParsedGpsFile(
            trackpoints=[_tp(0.0, h=10)],
            format="gpx",
            source_filename="a.gpx",
            classification="empty",
            hint_departure_icao=None,
            hint_arrival_icao=None,
        )
        assert merge_and_sort([f1]) == []

    def test_sorts_chronologically(self):
        pts1 = [_tp(35.0, h=11), _tp(35.0, h=12)]
        pts2 = [_tp(35.0, h=9), _tp(35.0, h=10)]
        f1 = ParsedGpsFile(
            trackpoints=pts1,
            format="gpx",
            source_filename="b.gpx",
            classification="flight",
            hint_departure_icao=None,
            hint_arrival_icao=None,
        )
        f2 = ParsedGpsFile(
            trackpoints=pts2,
            format="gpx",
            source_filename="a.gpx",
            classification="flight",
            hint_departure_icao=None,
            hint_arrival_icao=None,
        )
        merged = merge_and_sort([f1, f2])
        hours = [tp.utc_dt.hour for tp in merged]
        assert hours == sorted(hours)


# ── downsample_track ──────────────────────────────────────────────────────────


def _tp_seq(n: int, speed_kt: float = 0.0) -> list[TrackPoint]:
    """Generate n TrackPoints spaced 1 minute apart starting at 10:00 UTC."""
    base = datetime(2024, 6, 1, 10, 0, 0, tzinfo=UTC)
    return [
        TrackPoint(
            lat=51.0,
            lon=4.5,
            alt_m=0.0,
            speed_kt=speed_kt,
            utc_dt=base + timedelta(minutes=i),
        )
        for i in range(n)
    ]


class TestDownsampleTrack:
    def test_no_downsample_needed(self):
        pts = _tp_seq(10)
        result = downsample_track(pts, max_points=500)
        assert result == pts

    def test_downsamples_to_max(self):
        pts = _tp_seq(1000)
        result = downsample_track(pts, max_points=100)
        # +1 tolerance: first+last are always included, may exceed max_points by 1
        assert len(result) <= 102

    def test_preserves_first_and_last(self):
        pts = _tp_seq(1000)
        result = downsample_track(pts, max_points=100)
        assert result[0] is pts[0]
        assert result[-1] is pts[-1]


# ── build_geojson ─────────────────────────────────────────────────────────────


class TestBuildGeojson:
    def test_structure(self):
        pts = [
            TrackPoint(
                lat=51.19, lon=4.46, alt_m=100.0, speed_kt=35.0, utc_dt=_utc(10)
            ),
            TrackPoint(
                lat=51.30, lon=4.50, alt_m=200.0, speed_kt=40.0, utc_dt=_utc(11)
            ),
        ]
        gj = build_geojson(pts)
        assert gj["type"] == "Feature"
        assert gj["geometry"]["type"] == "LineString"
        coords = gj["geometry"]["coordinates"]
        assert len(coords) == 2
        # RFC 7946: [lon, lat, alt]
        assert coords[0][0] == pytest.approx(4.46)
        assert coords[0][1] == pytest.approx(51.19)
        assert coords[0][2] == pytest.approx(100.0)

    def test_properties(self):
        pts = [
            TrackPoint(lat=51.0, lon=4.0, alt_m=50.0, speed_kt=30.0, utc_dt=_utc(10))
        ]
        gj = build_geojson(pts)
        assert "altitudes_m" in gj["properties"]
        assert "speeds_kt" in gj["properties"]
        assert gj["properties"]["speeds_kt"][0] == pytest.approx(30.0)


# ── resolve_icao ──────────────────────────────────────────────────────────────


class TestResolveIcao:
    def test_empty_airports(self):
        assert resolve_icao(51.0, 4.5, airports={}) is None

    def test_within_range(self):
        airports = {"EBNM": (51.189, 4.459)}
        result = resolve_icao(51.19, 4.46, airports=airports)
        assert result == "EBNM"

    def test_beyond_5km(self):
        airports = {"EBNM": (51.189, 4.459)}
        result = resolve_icao(52.0, 5.0, airports=airports)
        assert result is None

    def test_nearest_wins(self):
        airports = {
            "EBNM": (51.189, 4.459),
            "EBAW": (51.463, 4.460),
        }
        result = resolve_icao(51.19, 4.46, airports=airports)
        assert result == "EBNM"


# ── detect_segments ───────────────────────────────────────────────────────────


def _flight_segment(start_h: int, end_h: int, fast: bool = True) -> list[TrackPoint]:
    """Generate a simple track: slow start, fast middle, slow end."""
    pts = []
    spd = 35.0 if fast else 8.0
    for m in range(60):
        h = start_h + m // 60
        mm = m % 60
        pts.append(_tp(spd, h=h, m=mm, s=0))
    return pts


class TestDetectSegments:
    def test_single_segment(self):
        pts = [_tp(35.0, h=10, m=i) for i in range(60)]
        segs = detect_segments(pts)
        assert len(segs) == 1

    @pytest.mark.parametrize(("minutes", "expected"), [(74, 1.2), (75, 1.3)])
    def test_duration_uses_half_up_nearest_tenth(
        self, minutes: int, expected: float
    ) -> None:
        points = [_tp(35.0, h=10 + m // 60, m=m % 60, s=0) for m in range(minutes + 1)]
        (segment,) = detect_segments(points)
        assert segment.flight_time_raw_h == minutes / 60
        assert segment.flight_time_rounded_h == expected

    def test_segment_has_block_times(self):
        pts = [_tp(35.0, h=10, m=i) for i in range(10)]
        segs = detect_segments(pts)
        assert segs[0].block_off_utc == pts[0].utc_dt
        assert segs[0].block_on_utc == pts[-1].utc_dt

    def test_flight_time_positive(self):
        pts = [_tp(35.0, h=10, m=i) for i in range(60)]
        segs = detect_segments(pts)
        assert segs[0].flight_time_raw_h > 0

    def test_split_on_time_gap(self):
        # Two groups separated by > 5 min with no fast points between
        pts_a = [_tp(35.0, h=10, m=i) for i in range(5)]
        # 30-minute gap
        pts_b = [_tp(35.0, h=10, m=35 + i) for i in range(5)]
        segs = detect_segments(pts_a + pts_b)
        assert len(segs) == 2

    def test_hint_applied_when_no_airport_match(self):
        pts = [_tp(35.0, h=10, m=i, lat=0.0, lon=0.0) for i in range(10)]
        segs = detect_segments(pts, hint_dep="EBNM", hint_arr="EBAW")
        assert segs[0].departure_icao == "EBNM"
        assert segs[0].arrival_icao == "EBAW"

    def test_geojson_built(self):
        pts = [_tp(35.0, h=10, m=i) for i in range(5)]
        segs = detect_segments(pts)
        gj = segs[0].track_geojson
        assert gj["type"] == "Feature"
        assert gj["geometry"]["type"] == "LineString"

    def test_ground_only_flag(self):
        pts = [_tp(8.0, h=10, m=i) for i in range(10)]
        segs = detect_segments(pts)
        assert len(segs) == 1
        assert segs[0].is_ground_only is True

    def test_landing_count(self):
        # flying → stopped → flying → stopped = 2 landings (each stretch
        # lasting long enough to be real — see _SUSTAIN_S)
        pts = [
            _tp(35.0, h=10, m=0, s=0),
            _tp(35.0, h=10, m=1, s=0),
            _tp(5.0, h=10, m=1, s=40),
            _tp(5.0, h=10, m=2, s=30),
            _tp(35.0, h=10, m=2, s=40),
            _tp(35.0, h=10, m=3, s=40),
            _tp(5.0, h=10, m=4, s=30),
        ]
        segs = detect_segments(pts)
        assert segs[0].landing_count == 2

    def test_noise_is_neither_flight_nor_landing(self):
        """A noisy GPS (camera, phone) briefly crossing 30 kt: a 10 s spike
        while taxiing isn't a flight; a 10 s dip in flight isn't a landing."""
        from aircraft.gps_import import _airborne_periods

        taxi = [
            _tp(5.0, h=10, m=0, s=0),
            _tp(36.0, h=10, m=0, s=10),
            _tp(5.0, h=10, m=0, s=20),
        ]
        assert _airborne_periods(taxi) == []
        flight = [
            _tp(80.0, h=10, m=0, s=0),
            _tp(80.0, h=10, m=2, s=0),
            _tp(25.0, h=10, m=2, s=10),  # one noisy reading
            _tp(80.0, h=10, m=2, s=20),
            _tp(80.0, h=10, m=5, s=0),
            _tp(5.0, h=10, m=6, s=0),
        ]
        assert _airborne_periods(flight) == [(0, 4)]
        segs = detect_segments(flight)
        assert segs[0].landing_count == 1 and not segs[0].is_ground_only


# ── Route integration tests ───────────────────────────────────────────────────


def _make_user_and_aircraft(app):
    with app.app_context():
        user = User(
            email="gps@example.com",
            password_hash=_pw_hash.hash("pw"),
            is_active=True,
        )
        db.session.add(user)
        db.session.flush()
        tenant = Tenant(name="GPS Test Hangar")
        db.session.add(tenant)
        db.session.flush()
        db.session.add(
            TenantUser(user_id=user.id, tenant_id=tenant.id, role=Role.OWNER)
        )
        ac = Aircraft(
            tenant_id=tenant.id,
            registration="OO-GPS",
            make="Cessna",
            model="172",
        )
        db.session.add(ac)
        db.session.commit()
        return user.id, tenant.id, ac.id


def _session_state(sess, key="gps_import"):
    """A GPS import's state with its spilled lists (files, segments) read
    back from the server-side file (see aircraft.routes._gps_state_save)."""
    state = dict(sess[key])
    if "spill_path" in state:
        with open(state["spill_path"], encoding="utf-8") as fh:
            state.update(json.load(fh))
    return state


def _session_segments(sess, key="gps_import"):
    """The review step's segments (see _session_state)."""
    return _session_state(sess, key).get("segments", [])


def _login(client, uid):
    with client.session_transaction() as sess:
        sess["user_id"] = uid
        sess["pilot_access"] = True


class TestGpsImportRoutes:
    def test_upload_get(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        resp = client.get(f"/aircraft/{ac_id}/gps-import")
        assert resp.status_code == 200
        assert b"GPS" in resp.data

    def test_upload_no_file_flashes_error(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import",
            data={},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert resp.status_code == 200
        assert b"GPS" in resp.data

    def test_upload_gpx_redirects_to_review(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        gpx_data = _gpx_bytes(speeds_ms=[0.0, 20.0, 20.0, 20.0, 20.0, 0.0])
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import",
            data={"gps_files": (io.BytesIO(gpx_data), "flight.gpx")},
            content_type="multipart/form-data",
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        assert "review" in resp.headers["Location"]

    def test_history_page_loads(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        resp = client.get(f"/aircraft/{ac_id}/gps-import/history")
        assert resp.status_code == 200

    def test_flight_tracks_page_loads(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        resp = client.get(f"/aircraft/{ac_id}/tracks")
        assert resp.status_code == 200

    def test_flight_tracks_page_renders_gps_entry(self, client, app):
        import decimal

        from models import Flight, GpsTrack  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        with app.app_context():
            track = GpsTrack(
                source_filename="test.gpx",
                geojson={"type": "FeatureCollection", "features": []},
            )
            db.session.add(track)
            db.session.flush()
            entry = Flight(
                aircraft_id=ac_id,
                date=datetime(2024, 6, 1).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("1.0"),
                source="manual",
                gps_track_id=track.id,
            )
            db.session.add(entry)
            db.session.commit()
        resp = client.get(f"/aircraft/{ac_id}/tracks")
        assert resp.status_code == 200
        assert b"EBNM" in resp.data

    def test_aircraft_tracks_gif_endpoint(self, client, app):
        import decimal

        from models import Flight, GpsTrack  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        with app.app_context():
            track = GpsTrack(
                source_filename="test.gpx",
                geojson={
                    "type": "Feature",
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[4.0, 51.0], [4.5, 51.3], [5.0, 51.0]],
                    },
                    "properties": {},
                },
            )
            db.session.add(track)
            db.session.flush()
            entry = Flight(
                aircraft_id=ac_id,
                date=datetime(2024, 6, 1).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("1.0"),
                source="manual",
                gps_track_id=track.id,
            )
            db.session.add(entry)
            db.session.commit()
        resp = client.get(f"/aircraft/{ac_id}/tracks/animation.gif")
        assert resp.status_code == 200
        assert resp.content_type == "image/gif"
        assert resp.data[:3] == b"GIF"

    def test_rollback_deletes_batch(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        with app.app_context():
            batch = AircraftGpsImportBatch(
                aircraft_id=ac_id,
                pilot_user_id=uid,
                source_filenames=["test.gpx"],
                format_detected="gpx",
                segments_found=1,
                segments_imported=1,
            )
            db.session.add(batch)
            db.session.commit()
            batch_id = batch.id

        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/{batch_id}/rollback",
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            assert db.session.get(AircraftGpsImportBatch, batch_id) is None


# ── _load_airports edge cases ─────────────────────────────────────────────────


class TestLoadAirports:
    def test_skips_non_four_letter_ident_and_bad_latlon(self, tmp_path, monkeypatch):
        import os as _os

        csv_file = tmp_path / "airports.csv"
        csv_file.write_text(
            "ident,latitude_deg,longitude_deg\n"
            "XY,51.0,4.5\n"  # non-4-letter → skipped (line 99)
            "ABCD,bad_lat,4.5\n"  # bad lat → skipped (lines 103-104)
            "EBNM,51.19,4.459\n"  # valid
        )
        _orig_join = _os.path.join
        monkeypatch.setattr(
            "aircraft.gps_import.os.path.join",
            lambda *a: (
                str(csv_file) if "airports.csv" in str(a[-1]) else _orig_join(*a)
            ),
        )
        _reset_airports_cache()
        airports = _load_airports()
        assert "EBNM" in airports
        assert "XY" not in airports
        assert "ABCD" not in airports
        _reset_airports_cache()

    def test_reset_cache_clears_it(self):
        _reset_airports_cache()  # covers line 114
        # After reset, _load_airports() re-reads the file (no assertion needed —
        # just verify the call doesn't raise)
        result = _load_airports()
        assert isinstance(result, dict)
        _reset_airports_cache()

    def test_resolve_icao_loads_airports_when_none(self):
        # Covers line 589: `if airports is None: airports = _load_airports()`
        _reset_airports_cache()
        # Call without explicit airports dict so the branch is taken
        result = resolve_icao(0.0, 0.0)  # far from any airport → None
        assert result is None
        _reset_airports_cache()


# ── detect_format edge cases ──────────────────────────────────────────────────


class TestDetectFormatEdgeCases:
    def test_empty_csv_body_raises(self):
        # b"" → splitlines() = [] → [0] raises IndexError → caught → ValueError
        with pytest.raises(ValueError):
            detect_format(b"", "file.csv")

    def test_non_airframe_csv_raises(self):
        with pytest.raises(ValueError):
            detect_format(b"date,time\n2024,10:00\n", "data.csv")


# ── GPX parser edge cases ─────────────────────────────────────────────────────


def _gpx_with_bad_trkpt() -> bytes:
    """GPX with one trkpt that has non-numeric lat (skipped) + one valid."""
    return (
        b'<?xml version="1.0"?>'
        b'<gpx xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>'
        b'<trkpt lat="bad" lon="4.0">'
        b"<ele>100</ele><speed>20</speed><time>2024-06-01T10:00:00Z</time>"
        b"</trkpt>"
        b'<trkpt lat="51.0" lon="4.0">'
        b"<ele>100</ele><speed>20</speed><time>2024-06-01T10:01:00Z</time>"
        b"</trkpt>"
        b"</trkseg></trk></gpx>"
    )


def _gpx_with_missing_time() -> bytes:
    """GPX with one trkpt that has no <time> element (skipped) + one valid."""
    return (
        b'<?xml version="1.0"?>'
        b'<gpx xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>'
        b'<trkpt lat="51.0" lon="4.0"><ele>100</ele><speed>20</speed></trkpt>'
        b'<trkpt lat="51.1" lon="4.0">'
        b"<ele>100</ele><speed>20</speed><time>2024-06-01T10:01:00Z</time>"
        b"</trkpt>"
        b"</trkseg></trk></gpx>"
    )


def _gpx_with_bad_time() -> bytes:
    """GPX with one trkpt that has an unparseable <time> (skipped) + one valid."""
    return (
        b'<?xml version="1.0"?>'
        b'<gpx xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>'
        b'<trkpt lat="51.0" lon="4.0">'
        b"<ele>100</ele><speed>20</speed><time>not-a-date</time>"
        b"</trkpt>"
        b'<trkpt lat="51.1" lon="4.0">'
        b"<ele>100</ele><speed>20</speed><time>2024-06-01T10:01:00Z</time>"
        b"</trkpt>"
        b"</trkseg></trk></gpx>"
    )


class TestParseGpxEdgeCases:
    def test_bad_lat_trkpt_skipped(self):
        result = parse_gps_file(_gpx_with_bad_trkpt(), "f.gpx")
        assert len(result.trackpoints) == 1

    def test_missing_time_trkpt_skipped(self):
        result = parse_gps_file(_gpx_with_missing_time(), "f.gpx")
        assert len(result.trackpoints) == 1

    def test_bad_time_trkpt_skipped(self):
        result = parse_gps_file(_gpx_with_bad_time(), "f.gpx")
        assert len(result.trackpoints) == 1


# ── Garmin CSV edge cases ─────────────────────────────────────────────────────


_GARMIN_HEADER = (
    "#airframe_info,product=G1000\nunits\n"
    "Lcl Date,Lcl Time,UTCOfst,Latitude,Longitude,AltMSL,GndSpd,GPSfix\n"
)


class TestParseGarminCsvEdgeCases:
    def test_too_short_raises(self):
        with pytest.raises(ValueError, match="too short"):
            parse_gps_file(b"#airframe_info\nunits\n", "f.csv")

    def test_bad_lat_row_skipped(self):
        data = (
            _GARMIN_HEADER
            + "2024-06-01,12:00:00,+00:00,bad,4.46,100,0,3D\n"
            + "2024-06-01,12:01:00,+00:00,51.19,4.46,100,0,3D\n"
        ).encode()
        result = parse_gps_file(data, "log_240601_120000_EBNM.csv")
        assert len(result.trackpoints) == 1

    def test_bad_altmsl_defaults_to_zero(self):
        data = (
            _GARMIN_HEADER + "2024-06-01,12:00:00,+00:00,51.19,4.46,bad_alt,0,3D\n"
        ).encode()
        result = parse_gps_file(data, "log_240601_120000_EBNM.csv")
        assert result.trackpoints[0].alt_m == 0.0

    def test_bad_speed_defaults_to_zero(self):
        data = (
            _GARMIN_HEADER + "2024-06-01,12:00:00,+00:00,51.19,4.46,100,bad_spd,3D\n"
        ).encode()
        result = parse_gps_file(data, "log_240601_120000_EBNM.csv")
        assert result.trackpoints[0].speed_kt == 0.0

    def test_bad_datetime_row_skipped(self):
        data = (
            _GARMIN_HEADER
            + "bad_date,12:00:00,+00:00,51.19,4.46,100,0,3D\n"
            + "2024-06-01,12:01:00,+00:00,51.30,4.50,100,0,3D\n"
        ).encode()
        result = parse_gps_file(data, "log_240601_120000_EBNM.csv")
        assert len(result.trackpoints) == 1

    def test_leading_space_column_names_parsed(self):
        """Real Garmin CSV files use comma-space separation, so DictReader
        field names have leading spaces — the parser must strip them."""
        data = (
            b"#airframe_info,product=G1000\nunits\n"
            b"  Lcl Date, Lcl Time, UTCOfst,     Latitude,    Longitude,"
            b"    AltMSL,   GndSpd, GPSfix\n"
            b"2024-06-01, 12:00:00, +00:00,      51.19,       4.46,"
            b"       100,        0, 3D\n"
            b"2024-06-01, 12:01:00, +00:00,      51.30,       4.50,"
            b"       100,        0, 3D\n"
        )
        result = parse_gps_file(data, "log_240601_120000_EBNM.csv")
        assert len(result.trackpoints) == 2
        assert abs(result.trackpoints[0].lat - 51.19) < 0.001


# ── KML edge cases ────────────────────────────────────────────────────────────


class TestParseKmlEdgeCases:
    def test_invalid_xml_raises(self):
        with pytest.raises(ValueError, match="Invalid KML"):
            parse_gps_file(b"not xml at all", "f.kml")

    def test_bad_when_datetime_appends_none(self):
        # <when> with unparseable text → whens.append(None) → point skipped
        kml = (
            b'<?xml version="1.0"?>'
            b'<kml xmlns="http://www.opengis.net/kml/2.2"'
            b' xmlns:gx="http://www.google.com/kml/ext/2.2">'
            b"<Document><Placemark><gx:Track>"
            b"<when>not-a-date</when>"
            b"<gx:coord>4.46 51.19 100</gx:coord>"
            b"<when>2024-06-01T10:01:00Z</when>"
            b"<gx:coord>4.47 51.20 100</gx:coord>"
            b"</gx:Track></Placemark></Document></kml>"
        )
        result = parse_gps_file(kml, "f.kml")
        assert len(result.trackpoints) == 1

    def test_empty_when_appends_none(self):
        # empty <when></when> → else: whens.append(None) → point skipped
        kml = (
            b'<?xml version="1.0"?>'
            b'<kml xmlns="http://www.opengis.net/kml/2.2"'
            b' xmlns:gx="http://www.google.com/kml/ext/2.2">'
            b"<Document><Placemark><gx:Track>"
            b"<when></when>"
            b"<gx:coord>4.46 51.19 100</gx:coord>"
            b"<when>2024-06-01T10:01:00Z</when>"
            b"<gx:coord>4.47 51.20 100</gx:coord>"
            b"</gx:Track></Placemark></Document></kml>"
        )
        result = parse_gps_file(kml, "f.kml")
        assert len(result.trackpoints) == 1

    def test_malformed_coord_point_dropped(self):
        # <gx:coord> with only one number → parts < 3 → (0, 0, 0) → dropped
        kml = (
            b'<?xml version="1.0"?>'
            b'<kml xmlns="http://www.opengis.net/kml/2.2"'
            b' xmlns:gx="http://www.google.com/kml/ext/2.2">'
            b"<Document><Placemark><gx:Track>"
            b"<when>2024-06-01T10:00:00Z</when>"
            b"<gx:coord>only_one</gx:coord>"
            b"<when>2024-06-01T10:01:00Z</when>"
            b"<gx:coord>4.47 51.20 100</gx:coord>"
            b"</gx:Track></Placemark></Document></kml>"
        )
        result = parse_gps_file(kml, "f.kml")
        # The unreadable point falls back to (0, 0) — no fix, so dropped
        # (see _drop_bad_fixes); the readable one stays.
        assert [tp.lat for tp in result.trackpoints] == [51.20]

    def test_coord_bad_float_point_dropped(self):
        # <gx:coord> with 3 parts but non-numeric → (0, 0, 0) → dropped
        kml = (
            b'<?xml version="1.0"?>'
            b'<kml xmlns="http://www.opengis.net/kml/2.2"'
            b' xmlns:gx="http://www.google.com/kml/ext/2.2">'
            b"<Document><Placemark><gx:Track>"
            b"<when>2024-06-01T10:00:00Z</when>"
            b"<gx:coord>bad bad bad</gx:coord>"
            b"<when>2024-06-01T10:01:00Z</when>"
            b"<gx:coord>4.47 51.20 100</gx:coord>"
            b"</gx:Track></Placemark></Document></kml>"
        )
        result = parse_gps_file(kml, "f.kml")
        assert [tp.lat for tp in result.trackpoints] == [51.20]

    def test_when_coord_count_mismatch_raises(self):
        kml = (
            b'<?xml version="1.0"?>'
            b'<kml xmlns="http://www.opengis.net/kml/2.2"'
            b' xmlns:gx="http://www.google.com/kml/ext/2.2">'
            b"<Document><Placemark><gx:Track>"
            b"<when>2024-06-01T10:00:00Z</when>"
            b"<when>2024-06-01T10:01:00Z</when>"
            b"<gx:coord>4.46 51.19 100</gx:coord>"
            b"</gx:Track></Placemark></Document></kml>"
        )
        with pytest.raises(ValueError, match="mismatch"):
            parse_gps_file(kml, "f.kml")


# ── _split_into_raw_groups edge cases ─────────────────────────────────────────


def _tp_at(speed_kt: float, minutes: int) -> TrackPoint:
    base = datetime(2024, 6, 1, 10, 0, 0, tzinfo=UTC)
    return TrackPoint(
        lat=0.0,
        lon=0.0,
        alt_m=0.0,
        speed_kt=speed_kt,
        utc_dt=base + timedelta(minutes=minutes),
    )


def test_user_cut_keeps_every_original_point_in_only_one_half() -> None:
    points = [_tp_at(55.0, minute) for minute in range(8)]
    segments = detect_segments(points, hint_dep="EBNM", hint_arr="EBAW")

    first, second = apply_review_cuts(segments, [points[4].utc_dt.isoformat()])

    assert first.trackpoints == points[:4]
    assert second.trackpoints == points[4:]
    assert first.block_on_utc < second.block_off_utc
    assert first.departure_icao == "EBNM"
    assert second.arrival_icao == "EBAW"
    assert first.arrival_icao is None and second.departure_icao is None


@pytest.mark.parametrize("minute", [1, 8])
def test_user_cut_rejects_short_and_outside_ranges(minute: int) -> None:
    points = [_tp_at(55.0, m) for m in range(8)]
    with pytest.raises(InvalidReviewCut):
        apply_review_cuts(
            detect_segments(points), [_tp_at(0, minute).utc_dt.isoformat()]
        )


class TestSplitIntoRawGroups:
    def test_empty_input_returns_empty(self):
        # line 451: if n == 0: return []
        assert _split_into_raw_groups([]) == []

    def test_no_fast_points_returns_single_group(self):
        # if not fast_indices: return [trackpoints]
        pts = [_tp_at(5.0, i) for i in range(5)]
        groups = _split_into_raw_groups(pts)
        assert len(groups) == 1
        assert groups[0] == pts

    def test_slow_tail_after_last_fast_stays_in_group(self):
        # fast at 0, slow at 1..10 — slow tail after only fast point
        pts = [_tp_at(35.0, 0)] + [_tp_at(5.0, i) for i in range(1, 12)]
        groups = _split_into_raw_groups(pts)
        assert len(groups) == 1

    def test_slow_gap_over_5min_splits_segments(self):
        # lines 487-489: slow run ≥ 300s → real segment break
        # fast(0min), slow(1..6min, 5+ min duration), fast(7min)
        pts = (
            [_tp_at(35.0, 0)]
            + [_tp_at(5.0, i) for i in range(1, 7)]  # 5 min slow
            + [_tp_at(35.0, 7)]
        )
        groups = _split_into_raw_groups(pts)
        assert len(groups) == 2

    def test_short_slow_run_stays_in_segment(self):
        # slow run < 5min → merged into same segment (else: i = j)
        pts = (
            [_tp_at(35.0, 0), _tp_at(35.0, 1)]
            + [_tp_at(5.0, 2), _tp_at(5.0, 3)]  # 1 min slow
            + [_tp_at(35.0, 4)]
        )
        groups = _split_into_raw_groups(pts)
        assert len(groups) == 1


class TestBreakBetweenFlightsKeepsTaxi:
    """At a break between two flights each keeps its own taxi: the first
    ends where the aircraft came to rest (so its landing is counted and its
    block-on is real), the second starts where it moved off."""

    def _two_flights(self, middle):
        return (
            [_tp_at(80.0, m) for m in range(10)]  # flight 1 airborne
            + middle
            + [_tp_at(80.0, m) for m in range(40, 50)]  # flight 2 airborne
            + [_tp_at(12.0, m) for m in range(50, 53)]  # flight 2 taxi in
        )

    def test_split_at_longest_stop(self):
        middle = (
            [_tp_at(12.0, m) for m in range(10, 13)]  # taxi in
            + [_tp_at(0.0, 13)]  # short hold — not the parking stop
            + [_tp_at(12.0, 14)]
            + [_tp_at(0.0, m) for m in range(15, 35)]  # parked
            + [_tp_at(12.0, m) for m in range(35, 40)]  # taxi out
        )
        pts = self._two_flights(middle)
        groups = _split_into_raw_groups(pts)
        assert len(groups) == 2
        assert groups[0][-1].utc_dt == _tp_at(0.0, 15).utc_dt  # block-on
        assert groups[1][0].utc_dt == _tp_at(0.0, 34).utc_dt  # block-off
        segs = detect_segments(pts)
        assert [s.landing_count for s in segs] == [1, 1]

    def test_split_at_recording_gap(self):
        middle = [_tp_at(12.0, m) for m in (10, 11)] + [
            _tp_at(12.0, m) for m in (38, 39)
        ]
        groups = _split_into_raw_groups(self._two_flights(middle))
        assert len(groups) == 2
        assert groups[0][-1].utc_dt == _tp_at(12.0, 11).utc_dt
        assert groups[1][0].utc_dt == _tp_at(12.0, 38).utc_dt

    def test_ground_only_session_between_flights_is_its_own_group(self):
        """Months between two flights, with an engine ground run recorded
        in between: the second flight must start after the *last* gap, not
        swallow the ground run (a real import produced a 42.9 h segment) —
        and the ground run is a group of its own (a ground-only segment the
        review can link to a logged ground entry or a flight's taxi)."""
        middle = (
            [_tp_at(12.0, m) for m in (10, 11)]  # flight 1 taxi in
            + [_tp_at(3.0, m) for m in range(100, 110)]  # ground run
            + [_tp_at(12.0, m) for m in (38 + 200, 39 + 200)]  # taxi out
        )
        pts = (
            [_tp_at(80.0, m) for m in range(10)]
            + middle
            + [_tp_at(80.0, m) for m in range(240, 250)]
        )
        groups = _split_into_raw_groups(pts)
        assert len(groups) == 3
        assert groups[0][-1].utc_dt == _tp_at(12.0, 11).utc_dt
        assert [p.utc_dt for p in groups[1]] == [
            _tp_at(3.0, m).utc_dt for m in range(100, 110)
        ]
        assert groups[2][0].utc_dt == _tp_at(12.0, 238).utc_dt

    def test_no_stop_leaves_slow_stretch_out(self):
        middle = [_tp_at(12.0, m) for m in range(10, 40)]
        groups = _split_into_raw_groups(self._two_flights(middle))
        assert len(groups) == 2
        assert groups[0][-1].utc_dt == _tp_at(80.0, 9).utc_dt
        assert groups[1][0].utc_dt == _tp_at(80.0, 40).utc_dt


# ── detect_segments: hint_arr for non-last segment ───────────────────────────


class TestDetectSegmentsHints:
    def test_hint_arr_only_on_last_segment(self):
        # line 528: `hint_arr if idx == len(raw_groups) - 1 else None`
        # Two segments, no airport near lat=0/lon=0; hint_arr only goes on last
        seg1 = [_tp_at(35.0, i) for i in range(5)]
        gap = [_tp_at(5.0, i) for i in range(5, 11)]  # 5-min slow gap → split
        seg2 = [_tp_at(35.0, i) for i in range(11, 16)]
        pts = seg1 + gap + seg2
        segs = detect_segments(pts, hint_dep="EBNM", hint_arr="EBAW")
        assert len(segs) == 2
        # hint_arr only applied to last segment (else None branch)
        assert segs[0].arrival_icao is None
        assert segs[-1].arrival_icao == "EBAW"


# ── Route integration: upload edge cases ─────────────────────────────────────


class TestGpsUploadEdgeCases:
    def test_unsupported_extension_flashes_error(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import",
            data={"gps_files": (io.BytesIO(b"text"), "notes.txt")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert resp.status_code == 200
        assert b"unsupported" in resp.data.lower() or b"GPS" in resp.data

    def test_file_too_large_flashes_error(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        big = b"x" * (20 * 1024 * 1024 + 1)
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import",
            data={"gps_files": (io.BytesIO(big), "big.gpx")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert resp.status_code == 200
        assert b"large" in resp.data.lower() or b"GPS" in resp.data

    def test_parse_error_flashes_error(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import",
            data={"gps_files": (io.BytesIO(b"not valid xml"), "bad.gpx")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert resp.status_code == 200

    def test_empty_track_skipped_and_flashed(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        # GPX with all-zero speeds → empty classification → skipped
        empty_gpx = _gpx_bytes(speeds_ms=[0.0, 0.0, 0.0])
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import",
            data={"gps_files": (io.BytesIO(empty_gpx), "empty.gpx")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert resp.status_code == 200
        assert b"skipped" in resp.data.lower() or b"GPS" in resp.data

    def test_no_valid_files_renders_upload(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        # One unsupported extension + nothing else → no valid files
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import",
            data={"gps_files": (io.BytesIO(b"data"), "data.pdf")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert resp.status_code == 200


# ── Route integration: review and confirm ────────────────────────────────────


class TestGpsReviewAndConfirm:
    def test_review_can_split_a_recording(
        self, client: FlaskClient, app: Flask
    ) -> None:
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        path = f"/aircraft/{ac_id}/gps-import"
        assert client.post(f"{path}/split").status_code == 404
        upload = self._upload_gpx(client, ac_id)
        assert upload.status_code == 302
        assert client.post(f"{path}/split").status_code == 400
        review = client.get(f"{path}/review")
        assert b'id="gps-cut-0"' in review.data
        assert b'id="gps-cut-1"' not in review.data
        assert client.post(f"{path}/split", data={"segment": 100}).status_code == 400
        bad_cut = client.post(
            f"{path}/split",
            data={"cut": "2024-06-01T10:00:10", "segment": 0},
            follow_redirects=True,
        )
        assert b"Choose a UTC time" in bad_cut.data
        malformed = client.post(
            f"{path}/split",
            data={"cut": "invalid", "segment": 0},
            follow_redirects=True,
        )
        assert b"Choose a UTC time" in malformed.data
        outside = client.post(
            f"{path}/split",
            data={"cut": "2024-06-01T11:00", "segment": 0},
            follow_redirects=True,
        )
        assert b"Choose a UTC time" in outside.data
        split = client.post(
            f"{path}/split",
            data={"cut": "2024-06-01T10:03", "segment": 0},
            follow_redirects=True,
        )
        assert split.status_code == 200
        assert b'id="gps-cut-1"' in split.data
        assert (
            client.post(f"{path}/confirm-one", data={"seg_idx": 0}).status_code == 409
        )
        assert client.post(f"{path}/split", data={"segment": 0}).status_code == 409

    def test_undo_keeps_the_aircraft_flight(
        self, client: FlaskClient, app: Flask
    ) -> None:
        uid, _, aircraft_id = _make_user_and_aircraft(app)
        _login(client, uid)
        path = f"/aircraft/{aircraft_id}/gps-import"
        assert client.post(f"{path}/undo").status_code == 404
        assert self._upload_gpx(client, aircraft_id).status_code == 302
        assert client.get(f"{path}/review").status_code == 200
        assert (
            client.post(
                f"{path}/split", data={"cut": "2024-06-01T10:03", "segment": 0}
            ).status_code
            == 302
        )
        confirm = {"seg_idx": 0, "split_revision": 1, "remarks": "Keep this note"}
        page = client.post(f"{path}/confirm-one", data=confirm, follow_redirects=True)
        marker = re.search(rb'name="confirmation" value="([0-9a-f]+)"', page.data)
        assert marker is not None
        with app.app_context():
            flight = Flight.query.filter_by(aircraft_id=aircraft_id).one()
            flight_id = flight.id
            assert flight.gps_track_id is not None
            flight.notes = "Edited after confirmation"
            db.session.commit()

        assert client.post(f"{path}/undo", data=confirm).status_code == 409
        undo = {**confirm, "confirmation": marker.group(1).decode()}
        page = client.post(f"{path}/undo", data=undo, follow_redirects=True)
        assert b"GPS link undone." in page.data
        assert b"Undo GPS link" not in page.data
        assert client.post(f"{path}/undo", data=undo).status_code == 404
        with app.app_context():
            flight = db.session.get(Flight, flight_id)
            assert flight.gps_track_id is None
            assert flight.notes == "Edited after confirmation"

    @pytest.mark.parametrize("finalize", [True, False])
    def test_undo_link_unavailable_after_finalizing_or_removing_the_track(
        self, client: FlaskClient, app: Flask, finalize: bool
    ) -> None:
        from services.gps_removal import unlink_review_part

        uid, _, aircraft_id = _make_user_and_aircraft(app)
        _login(client, uid)
        path = f"/aircraft/{aircraft_id}/gps-import"
        assert self._upload_gpx(client, aircraft_id).status_code == 302
        assert client.get(f"{path}/review").status_code == 200
        assert (
            client.post(
                f"{path}/split", data={"cut": "2024-06-01T10:03", "segment": 0}
            ).status_code
            == 302
        )
        confirm = {"seg_idx": 0, "split_revision": 1}
        page = client.post(f"{path}/confirm-one", data=confirm, follow_redirects=True)
        marker = re.search(rb'name="confirmation" value="([0-9a-f]+)"', page.data)
        assert marker is not None
        confirmation = marker.group(1).decode()
        if finalize:
            assert client.post(f"{path}/confirm-all", data=confirm).status_code == 302
        else:
            with app.app_context():
                flight = Flight.query.filter_by(aircraft_id=aircraft_id).one()
                assert unlink_review_part(flight, confirmation)
                db.session.commit()
        response = client.post(
            f"{path}/undo", data={**confirm, "confirmation": confirmation}
        )
        assert response.status_code == (404 if finalize else 409)

    def test_split_when_the_original_is_missing(
        self, client: FlaskClient, app: Flask
    ) -> None:
        uid, _, aircraft_id = _make_user_and_aircraft(app)
        _login(client, uid)
        path = f"/aircraft/{aircraft_id}/gps-import"
        assert self._upload_gpx(client, aircraft_id).status_code == 302
        assert client.get(f"{path}/review").status_code == 200
        with (
            client.session_transaction() as session,
            open(session["gps_import"]["spill_path"], encoding="utf-8") as state,
        ):
            os.unlink(json.load(state)["files"][0]["tmp_path"])
        response = client.post(
            f"{path}/split", data={"cut": "2024-06-01T10:03", "segment": 0}
        )
        assert response.status_code == 302
        assert response.location.endswith("/gps-import")

    def _upload_gpx(self, client, ac_id):
        """Upload a flight GPX and return after redirect to review."""
        gpx = _gpx_bytes(speeds_ms=[0.0, 20.0, 20.0, 20.0, 20.0, 0.0])
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import",
            data={"gps_files": (io.BytesIO(gpx), "flight.gpx")},
            content_type="multipart/form-data",
            follow_redirects=False,
        )
        return resp

    def test_review_session_expired_redirects(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        # No session state → "session expired"
        resp = client.get(
            f"/aircraft/{ac_id}/gps-import/review", follow_redirects=False
        )
        assert resp.status_code == 302
        assert "gps-import" in resp.headers["Location"]

    def test_review_with_lost_state_file_redirects(self, client, app):
        """The spilled state file is gone (e.g. tmp cleaned up) — treated
        like an expired session, not a crash."""
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        with client.session_transaction() as sess:
            sess["gps_import"] = {
                "aircraft_id": ac_id,
                "spill_path": "/nonexistent/state.json",
            }
        resp = client.get(
            f"/aircraft/{ac_id}/gps-import/review", follow_redirects=False
        )
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/gps-import")

    def test_cleanup_tolerates_missing_state_file(self, app):
        from aircraft.routes import (
            _gps_cleanup,  # pyright: ignore[reportMissingImports]
        )

        with app.test_request_context():
            _gps_cleanup({"spill_path": "/nonexistent/state.json"})

    def test_review_loads_after_upload(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        upload_resp = self._upload_gpx(client, ac_id)
        assert upload_resp.status_code in (302, 303)
        # Follow redirect to review
        resp = client.get(f"/aircraft/{ac_id}/gps-import/review", follow_redirects=True)
        assert resp.status_code == 200

    def test_review_file_read_error_redirects(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        # Set up session with a nonexistent tmp file
        with client.session_transaction() as sess:
            sess["gps_import"] = {
                "user_id": uid,
                "aircraft_id": ac_id,
                "files": [
                    {
                        "tmp_path": "/nonexistent/path/file.gpx",
                        "original_filename": "flight.gpx",
                        "format": "gpx",
                        "classification": "flight",
                        "trkpt_count": 5,
                        "hint_dep": None,
                        "hint_arr": None,
                    }
                ],
                "skipped_empty": 0,
            }
        resp = client.get(
            f"/aircraft/{ac_id}/gps-import/review", follow_redirects=False
        )
        assert resp.status_code == 302

    def test_confirm_session_expired_redirects(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0"},
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert "gps-import" in resp.headers["Location"]

    def test_confirm_empty_segments_redirects(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        with client.session_transaction() as sess:
            sess["gps_import"] = {
                "user_id": uid,
                "aircraft_id": ac_id,
                "files": [],
                "segments": [],
                "skipped_empty": 0,
            }
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={},
            follow_redirects=False,
        )
        assert resp.status_code == 302

    def _make_segment_dict(self):
        return {
            "idx": 0,
            "block_off_utc": "2024-06-01T10:00:00+00:00",
            "block_on_utc": "2024-06-01T11:00:00+00:00",
            "takeoff_utc": "2024-06-01T10:02:00+00:00",
            "landing_utc": "2024-06-01T10:58:00+00:00",
            "departure_icao": "EBNM",
            "arrival_icao": "EBAW",
            "flight_time_raw_h": 1.0,
            "flight_time_rounded_h": 1.0,
            "landing_count": 1,
            "is_ground_only": False,
            "track_geojson": {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": []},
                "properties": {},
            },
        }

    def _set_confirm_session(self, client, uid, ac_id, segments=None):
        with client.session_transaction() as sess:
            sess["gps_import"] = {
                "user_id": uid,
                "aircraft_id": ac_id,
                "files": [
                    {
                        "tmp_path": "/tmp/nonexistent.gpx",
                        "original_filename": "flight.gpx",
                        "format": "gpx",
                        "classification": "flight",
                        "trkpt_count": 5,
                        "hint_dep": None,
                        "hint_arr": None,
                    }
                ],
                "segments": segments or [self._make_segment_dict()],
                "skipped_empty": 0,
            }

    def test_confirm_creates_flight_entry(self, client, app):
        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        seg = self._make_segment_dict()
        seg["takeoff_utc"] = "2024-06-01T10:06:00+00:00"
        seg["landing_utc"] = "2024-06-01T10:54:00+00:00"
        self._set_confirm_session(client, uid, ac_id, segments=[seg])
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0"},
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=ac_id).one()
            # Block time is the engine side, the detected airborne span
            # the airframe log's flight time.
            assert fe.departure_time == time(10, 0)
            assert fe.engine_time == decimal.Decimal("1.0")
            assert fe.takeoff_time == time(10, 6)
            assert fe.landing_time == time(10, 54)
            assert fe.flight_time == decimal.Decimal("0.8")

    def test_confirm_matched_flight_keeps_its_airborne_time(self, client, app):
        """Confirming with a pilot role onto a matched flight records the
        pilot's block time, but never replaces the flight's own airborne
        flight_time (e.g. from its counters) with it."""
        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        with app.app_context():
            existing = Flight(
                aircraft_id=ac_id,
                date=date(2024, 6, 1),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("0.8"),
            )
            db.session.add(existing)
            db.session.commit()
            existing_id = existing.id
        seg = self._make_segment_dict()
        seg["matched_flight_id"] = existing_id
        self._set_confirm_session(client, uid, ac_id, segments=[seg])
        client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "pic"},
        )
        with app.app_context():
            fe = db.session.get(Flight, existing_id)
            assert fe.flight_time == decimal.Decimal("0.8")
            assert fe.engine_time == decimal.Decimal("1.0")
            assert fe.single_pilot_se == decimal.Decimal("1.0")

    def test_confirm_matched_flight_without_pilot_role_fills_empty_times(
        self, client, app
    ):
        """A matched flight gets the GPS block / airborne times for whichever
        it lacks even with no pilot role (e.g. a previous owner's flights),
        and keeps the ones its logbook recorded."""
        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        with app.app_context():
            airframe_only = Flight(
                aircraft_id=ac_id,
                date=date(2024, 6, 1),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("0.7"),
            )
            pilot_only = Flight(
                aircraft_id=ac_id,
                date=date(2024, 6, 1),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                engine_time=decimal.Decimal("1.2"),
            )
            db.session.add_all([airframe_only, pilot_only])
            db.session.commit()
            ids = [airframe_only.id, pilot_only.id]
        segs = []
        for fid in ids:
            seg = self._make_segment_dict()
            seg["takeoff_utc"] = "2024-06-01T10:06:00+00:00"
            seg["landing_utc"] = "2024-06-01T10:54:00+00:00"
            seg["matched_flight_id"] = fid
            segs.append(seg)
        self._set_confirm_session(client, uid, ac_id, segments=segs)
        for i in range(2):
            client.post(
                f"/aircraft/{ac_id}/gps-import/confirm-one",
                data={"seg_idx": str(i), "pilot_role": "none"},
            )
        with app.app_context():
            a, p = (db.session.get(Flight, i) for i in ids)
            assert (a.flight_time, a.engine_time) == (
                decimal.Decimal("0.7"),
                decimal.Decimal("1.0"),
            )
            assert (p.flight_time, p.engine_time) == (
                decimal.Decimal("0.8"),
                decimal.Decimal("1.2"),
            )
            assert a.pic_user_id is None and p.pic_user_id is None

    def test_confirm_with_pilot_entries(self, client, app):
        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_confirm_session(client, uid, ac_id)
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "pic"},
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            entry = Flight.query.filter_by(pic_user_id=uid).first()
            assert entry is not None
            assert entry.pic_name == "gps"  # display_name derived from email prefix

    def test_confirm_unchecked_segment_skipped(self, client, app):
        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_confirm_session(client, uid, ac_id)
        # Don't check keep_segment_0 → no flight entries
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={},
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            assert Flight.query.filter_by(aircraft_id=ac_id).count() == 0

    def test_confirm_pilot_role_dual_sets_function_dual(self, client, app):
        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_confirm_session(client, uid, ac_id)
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "dual"},
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            entry = Flight.query.filter_by(second_crew_user_id=uid).first()
            assert entry is not None
            assert entry.function_dual is not None
            assert entry.function_pic is None

    def test_confirm_pilot_role_none_skips_logbook(self, client, app):
        from models import Flight  # pyright: ignore[reportMissingImports]
        from sqlalchemy import or_  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_confirm_session(client, uid, ac_id)
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "none"},
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            assert (
                Flight.query.filter(
                    or_(Flight.pic_user_id == uid, Flight.second_crew_user_id == uid)
                ).count()
                == 0
            )

    def test_confirm_invalid_pilot_role_treated_as_none(self, client, app):
        from models import Flight  # pyright: ignore[reportMissingImports]
        from sqlalchemy import or_  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_confirm_session(client, uid, ac_id)
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "INVALID"},
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            assert (
                Flight.query.filter(
                    or_(Flight.pic_user_id == uid, Flight.second_crew_user_id == uid)
                ).count()
                == 0
            )

    def test_confirm_links_gps_to_existing_flight(self, client, app):
        """GPS import links track to a pre-existing Flight with overlapping UTC range."""

        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)

        # Create a pre-existing flight covering the same time as the segment
        import decimal
        from datetime import datetime as _dt

        with app.app_context():
            existing = Flight(
                aircraft_id=ac_id,
                date=_dt(2024, 6, 1).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("1.0"),
                block_off_utc=_dt(2024, 6, 1, 10, 0, 0, tzinfo=UTC),
                block_on_utc=_dt(2024, 6, 1, 11, 0, 0, tzinfo=UTC),
            )
            db.session.add(existing)
            db.session.commit()
            existing_id = existing.id

        # Session segment matches existing flight
        seg = self._make_segment_dict()
        seg["matched_flight_id"] = existing_id
        self._set_confirm_session(client, uid, ac_id, segments=[seg])
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0"},
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            # No new flight was created — only the pre-existing one remains
            assert Flight.query.filter_by(aircraft_id=ac_id).count() == 1
            # Block times were updated on the linked flight
            updated = db.session.get(Flight, existing_id)
            assert updated.block_off_utc is not None
            # Batch records the linked flight ID
            from models import (
                AircraftGpsImportBatch as _Batch,  # pyright: ignore[reportMissingImports]
            )

            batch = _Batch.query.filter_by(aircraft_id=ac_id).first()
            assert existing_id in batch.linked_flight_entry_ids

    def test_linked_pilot_entries_helper_returns_other_user_metadata(self, client, app):
        """_linked_pilot_entries returns metadata for the *other* crew slot on
        a shared Flight row (unified model: no more separate
        PilotLogbookEntry — the second occupant is second_crew_user_id on
        the same row) (lines 970-971)."""
        import decimal
        from datetime import datetime as _dt

        from aircraft.routes import (
            _linked_pilot_entries,  # pyright: ignore[reportMissingImports]
        )
        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _tenant_id, ac_id = _make_user_and_aircraft(app)

        with app.app_context():
            # Create a second user (renter / co-pilot)
            other_user = User(
                email="renter@example.com",
                password_hash=_pw_hash.hash("pw"),
                is_active=True,
                name="Renter Pilot",
            )
            db.session.add(other_user)
            db.session.flush()
            other_uid = other_user.id

            flight = Flight(
                aircraft_id=ac_id,
                date=_dt(2024, 6, 1).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("1.0"),
                block_off_utc=_dt(2024, 6, 1, 10, 0, tzinfo=UTC),
                block_on_utc=_dt(2024, 6, 1, 11, 0, tzinfo=UTC),
                second_crew_user_id=other_uid,
                second_crew_name="Renter Pilot",
            )
            db.session.add(flight)
            db.session.commit()
            flight_id = flight.id

            result = _linked_pilot_entries(flight_id, uid)

        assert len(result) == 1
        assert result[0]["user_id"] == other_uid
        assert result[0]["display_name"] == "Renter Pilot"
        assert result[0]["has_existing_track"] is False

    def test_linked_pilot_entries_helper_reports_pic_slot_when_excluding_second_crew(
        self, client, app
    ):
        """Mirror of the above, exercising the pic_user_id branch: the
        confirming user occupies the second-crew slot, so the *other*
        reported occupant is the PIC."""
        import decimal
        from datetime import datetime as _dt

        from aircraft.routes import (
            _linked_pilot_entries,  # pyright: ignore[reportMissingImports]
        )
        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _tenant_id, ac_id = _make_user_and_aircraft(app)

        with app.app_context():
            pic_user = User(
                email="pic@example.com",
                password_hash=_pw_hash.hash("pw"),
                is_active=True,
                name="PIC Pilot",
            )
            db.session.add(pic_user)
            db.session.flush()
            pic_uid = pic_user.id

            flight = Flight(
                aircraft_id=ac_id,
                date=_dt(2024, 6, 1).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("1.0"),
                block_off_utc=_dt(2024, 6, 1, 10, 0, tzinfo=UTC),
                block_on_utc=_dt(2024, 6, 1, 11, 0, tzinfo=UTC),
                pic_user_id=pic_uid,
                pic_name="PIC Pilot",
                second_crew_user_id=uid,
                second_crew_name="Second Crew",
            )
            db.session.add(flight)
            db.session.commit()
            flight_id = flight.id

            result = _linked_pilot_entries(flight_id, uid)

        assert len(result) == 1
        assert result[0]["user_id"] == pic_uid
        assert result[0]["display_name"] == "PIC Pilot"

    def test_confirm_links_gps_to_other_user_pilot_entry(self, client, app):
        """Confirming a matched flight updates the shared Flight row's GPS
        track even when a second crew member (not the confirming user) is
        also linked to it — the unified model has only one gps_track_id per
        row, shared by both crew slots, so there's no separate pilot-side
        entry left to update (line 1293)."""
        import decimal
        from datetime import datetime as _dt

        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _tenant_id, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)

        with app.app_context():
            other_user = User(
                email="renter2@example.com",
                password_hash=_pw_hash.hash("pw"),
                is_active=True,
            )
            db.session.add(other_user)
            db.session.flush()
            other_uid = other_user.id

            existing = Flight(
                aircraft_id=ac_id,
                date=_dt(2024, 6, 1).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("1.0"),
                block_off_utc=_dt(2024, 6, 1, 10, 0, 0, tzinfo=UTC),
                block_on_utc=_dt(2024, 6, 1, 11, 0, 0, tzinfo=UTC),
                second_crew_user_id=other_uid,
                second_crew_name="Other Pilot",
                gps_track_id=None,
            )
            db.session.add(existing)
            db.session.commit()
            existing_id = existing.id

        seg = self._make_segment_dict()
        seg["matched_flight_id"] = existing_id
        self._set_confirm_session(client, uid, ac_id, segments=[seg])
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "pic"},
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            flight = db.session.get(Flight, existing_id)
            assert flight is not None
            assert flight.gps_track_id is not None
            # The other crew member's identity survives the confirming
            # user's "pic" role being applied to their own slot.
            assert flight.second_crew_user_id == other_uid

    def test_review_detects_duplicate_flight(self, client, app):
        """Review page detects a pre-existing flight overlapping the GPS segment."""
        import decimal
        import io as _io
        from datetime import datetime as _dt

        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)

        gpx = _gpx_bytes(speeds_ms=[0.0, 20.0, 20.0, 20.0, 20.0, 0.0])

        # Upload the file to populate session
        client.post(
            f"/aircraft/{ac_id}/gps-import",
            data={"gps_files": (_io.BytesIO(gpx), "flight.gpx")},
            content_type="multipart/form-data",
        )

        # Create an existing flight that overlaps with the GPS segment times
        with app.app_context():
            # The GPX helper creates a track; detect_segments will produce block times.
            # We use a wide window to guarantee overlap.
            existing = Flight(
                aircraft_id=ac_id,
                date=_dt.now(UTC).date(),
                departure_icao="XXXX",
                arrival_icao="YYYY",
                flight_time=decimal.Decimal("1.0"),
                block_off_utc=_dt(2000, 1, 1, 0, 0, tzinfo=UTC),
                block_on_utc=_dt(2099, 1, 1, 0, 0, tzinfo=UTC),
            )
            db.session.add(existing)
            db.session.commit()
            existing_id = existing.id

        resp = client.get(f"/aircraft/{ac_id}/gps-import/review")
        assert resp.status_code == 200

        # Session should now have matched_flight_id for the segment
        with client.session_transaction() as sess:
            segs = _session_segments(sess)
            assert any(s.get("matched_flight_id") == existing_id for s in segs)

    def test_confirm_stale_matched_flight_falls_through_to_create(self, client, app):
        """If matched_flight_id no longer exists, a new Flight is created instead."""
        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)

        seg = self._make_segment_dict()
        seg["matched_flight_id"] = 999999  # non-existent flight ID
        self._set_confirm_session(client, uid, ac_id, segments=[seg])
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0"},
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            # Falls through to create a new Flight
            assert Flight.query.filter_by(aircraft_id=ac_id).count() == 1

    def test_rollback_unlinks_linked_flights(self, client, app):
        """Rollback nulls out GPS track on linked (pre-existing) Flight."""
        import decimal
        from datetime import datetime as _dt

        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)

        with app.app_context():
            from models import GpsTrack  # pyright: ignore[reportMissingImports]

            gps_track = GpsTrack(
                block_off_utc=_dt(2024, 6, 1, 10, 0, tzinfo=UTC),
                block_on_utc=_dt(2024, 6, 1, 11, 0, tzinfo=UTC),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                geojson={"type": "Feature"},
            )
            db.session.add(gps_track)
            db.session.flush()
            existing = Flight(
                aircraft_id=ac_id,
                date=_dt(2024, 6, 1).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("1.0"),
                gps_track_id=gps_track.id,
                block_off_utc=_dt(2024, 6, 1, 10, 0, tzinfo=UTC),
                block_on_utc=_dt(2024, 6, 1, 11, 0, tzinfo=UTC),
            )
            db.session.add(existing)
            db.session.flush()
            batch = AircraftGpsImportBatch(
                aircraft_id=ac_id,
                source_filenames=["test.gpx"],
                format_detected="gpx",
                segments_found=1,
                segments_imported=1,
                linked_flight_entry_ids=[existing.id],
            )
            db.session.add(batch)
            db.session.commit()
            batch_id = batch.id
            existing_id = existing.id

        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/{batch_id}/rollback",
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            assert db.session.get(AircraftGpsImportBatch, batch_id) is None
            # Pre-existing flight preserved but GPS track unlinked
            flight = db.session.get(Flight, existing_id)
            assert flight is not None
            assert flight.gps_track_id is None
            assert flight.block_off_utc is None

    def test_confirm_seg_idx_out_of_range_redirects(self, client, app):
        """seg_idx >= len(segments) flashes error and redirects to review."""
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_confirm_session(client, uid, ac_id)  # 1 segment
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "99"},
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        assert "review" in resp.headers["Location"]

    def test_confirm_already_confirmed_segment_redirects(self, client, app):
        """Re-confirming an already-confirmed segment flashes info and redirects."""
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        # Set up two segments; mark segment 0 as already confirmed so the
        # handler hits the "already confirmed" guard and redirects to review.
        seg0 = self._make_segment_dict()
        seg1 = {
            **self._make_segment_dict(),
            "block_off_utc": "2024-06-01T12:00:00+00:00",
            "block_on_utc": "2024-06-01T13:00:00+00:00",
        }
        with client.session_transaction() as sess:
            sess["gps_import"] = {
                "user_id": uid,
                "aircraft_id": ac_id,
                "files": [
                    {
                        "tmp_path": "/tmp/nonexistent.gpx",
                        "original_filename": "flight.gpx",
                        "format": "gpx",
                        "classification": "flight",
                        "trkpt_count": 5,
                        "hint_dep": None,
                        "hint_arr": None,
                    }
                ],
                "segments": [seg0, seg1],
                "confirmed_segments": {"0": 42},
                "skipped_empty": 0,
            }
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0"},
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        assert "review" in resp.headers["Location"]

    def test_confirm_partial_multi_segment_redirects_to_review(self, client, app):
        """Confirming one of N>1 segments stays on the review page, not logbook."""
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        seg0 = self._make_segment_dict()
        seg1 = {
            **self._make_segment_dict(),
            "block_off_utc": "2024-06-01T12:00:00+00:00",
            "block_on_utc": "2024-06-01T13:00:00+00:00",
        }
        self._set_confirm_session(client, uid, ac_id, segments=[seg0, seg1])
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "none"},
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        assert "review" in resp.headers["Location"]

    def test_final_summary_counts_skipped_segments_separately(self, client, app):
        """Skipping one segment then confirming the last one must not report
        the skipped segment as an imported flight."""
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        seg0 = self._make_segment_dict()
        seg1 = {
            **self._make_segment_dict(),
            "block_off_utc": "2024-06-01T12:00:00+00:00",
            "block_on_utc": "2024-06-01T13:00:00+00:00",
        }
        self._set_confirm_session(client, uid, ac_id, segments=[seg0, seg1])
        url = f"/aircraft/{ac_id}/gps-import/confirm-one"
        client.post(url, data={"seg_idx": "0", "skip": "1"})
        client.post(url, data={"seg_idx": "1", "pilot_role": "none"})
        with client.session_transaction() as sess:
            messages = [msg for _cat, msg in sess.get("_flashes", [])]
        assert "one flight imported successfully." in messages
        assert "one segment skipped." in messages


# ── Route integration: prefill-segment ───────────────────────────────────────


class TestGpsPrefillSegment:
    """Coverage for gps_import_prefill_segment (GET → sets gps_prefill → /flights/new)."""

    def _set_prefill_session(self, client, uid, ac_id):
        with client.session_transaction() as sess:
            sess["gps_import"] = {
                "user_id": uid,
                "aircraft_id": ac_id,
                "files": [
                    {
                        "tmp_path": "/tmp/nonexistent.gpx",
                        "original_filename": "flight.gpx",
                        "format": "gpx",
                        "classification": "flight",
                        "trkpt_count": 5,
                        "hint_dep": None,
                        "hint_arr": None,
                    }
                ],
                "segments": [
                    {
                        "block_off_utc": "2024-06-01T10:00:00+00:00",
                        "block_on_utc": "2024-06-01T11:00:00+00:00",
                        "departure_icao": "EBNM",
                        "arrival_icao": "EBAW",
                        "flight_time_rounded_h": 1.0,
                        "landing_count": 1,
                    }
                ],
                "skipped_empty": 0,
            }

    def test_no_session_redirects_to_upload(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        resp = client.get(
            f"/aircraft/{ac_id}/gps-import/prefill-segment/0",
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        loc = resp.headers["Location"]
        assert "gps-import" in loc
        assert "review" not in loc

    def test_session_mismatch_redirects_to_upload(self, client, app):
        """Session aircraft_id differs from URL → session-expired redirect to upload."""
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        with client.session_transaction() as sess:
            sess["gps_import"] = {
                "user_id": uid,
                "aircraft_id": 99999,  # does not match ac_id in URL
                "files": [],
                "segments": [],
                "skipped_empty": 0,
            }
        resp = client.get(
            f"/aircraft/{ac_id}/gps-import/prefill-segment/0",
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        loc = resp.headers["Location"]
        assert "gps-import" in loc
        assert "review" not in loc

    def test_out_of_range_seg_idx_redirects_to_review(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_prefill_session(client, uid, ac_id)
        resp = client.get(
            f"/aircraft/{ac_id}/gps-import/prefill-segment/99",
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        assert "review" in resp.headers["Location"]

    def test_valid_sets_gps_prefill_and_redirects_to_flights_new(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_prefill_session(client, uid, ac_id)
        resp = client.get(
            f"/aircraft/{ac_id}/gps-import/prefill-segment/0",
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        loc = resp.headers["Location"]
        assert "/flights/new" in loc
        assert "gps_review_return" in loc
        with client.session_transaction() as sess:
            prefill = sess.get("gps_prefill")
        assert prefill is not None
        assert prefill["departure_icao"] == "EBNM"
        assert prefill["arrival_icao"] == "EBAW"
        assert prefill["date"] == "2024-06-01"


# ── Duplicate detection: tolerance and overwrite warning ──────────────────────


class TestDuplicateDetection:
    """Coverage for ±15 min block-time tolerance and matched_has_existing_track."""

    def _upload_and_get_session_segs(self, client, app, ac_id):
        """Upload a minimal GPX and return session segments after visiting review."""
        import io as _io

        gpx = _gpx_bytes(speeds_ms=[0.0, 20.0, 20.0, 20.0, 20.0, 0.0])
        client.post(
            f"/aircraft/{ac_id}/gps-import",
            data={"gps_files": (_io.BytesIO(gpx), "flight.gpx")},
            content_type="multipart/form-data",
        )
        client.get(f"/aircraft/{ac_id}/gps-import/review")
        with client.session_transaction() as sess:
            return _session_segments(sess)

    def test_flight_within_tolerance_is_matched(self, client, app):
        """A flight that ends 10 min before the GPS block_off is matched (within ±15 min)."""
        import decimal
        from datetime import datetime as _dt
        from datetime import timedelta as _td

        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        segs_before = self._upload_and_get_session_segs(client, app, ac_id)
        block_off = _dt.fromisoformat(segs_before[0]["block_off_utc"])

        with app.app_context():
            # Flight ends 10 min before the GPS track starts — within the ±15 min window
            near_miss = Flight(
                aircraft_id=ac_id,
                date=block_off.date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("0.2"),
                block_off_utc=block_off - _td(minutes=20),
                block_on_utc=block_off - _td(minutes=10),
            )
            db.session.add(near_miss)
            db.session.commit()
            near_miss_id = near_miss.id

        segs = self._upload_and_get_session_segs(client, app, ac_id)
        assert any(s.get("matched_flight_id") == near_miss_id for s in segs)

    def test_flight_outside_tolerance_is_not_matched(self, client, app):
        """A flight that ends 20 min before the GPS block_off is NOT matched (> ±15 min)."""
        import decimal
        from datetime import datetime as _dt
        from datetime import timedelta as _td

        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        segs_before = self._upload_and_get_session_segs(client, app, ac_id)
        block_off = _dt.fromisoformat(segs_before[0]["block_off_utc"])

        with app.app_context():
            far_miss = Flight(
                aircraft_id=ac_id,
                date=block_off.date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("0.2"),
                block_off_utc=block_off - _td(minutes=40),
                block_on_utc=block_off - _td(minutes=20),
            )
            db.session.add(far_miss)
            db.session.commit()

        segs = self._upload_and_get_session_segs(client, app, ac_id)
        assert all(s.get("matched_flight_id") is None for s in segs)

    def test_matched_flight_with_existing_track_sets_flag(self, client, app):
        """matched_has_existing_track is True when the matched flight already has a GPS track."""
        import decimal
        from datetime import datetime as _dt

        from models import Flight, GpsTrack  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        segs_before = self._upload_and_get_session_segs(client, app, ac_id)
        block_off = _dt.fromisoformat(segs_before[0]["block_off_utc"])
        block_on = _dt.fromisoformat(segs_before[0]["block_on_utc"])

        with app.app_context():
            existing_track = GpsTrack(
                block_off_utc=block_off,
                block_on_utc=block_on,
                geojson={"type": "Feature"},
            )
            db.session.add(existing_track)
            db.session.flush()
            existing_flight = Flight(
                aircraft_id=ac_id,
                date=block_off.date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("1.0"),
                block_off_utc=block_off,
                block_on_utc=block_on,
                gps_track_id=existing_track.id,
            )
            db.session.add(existing_flight)
            db.session.commit()

        segs = self._upload_and_get_session_segs(client, app, ac_id)
        matched = next((s for s in segs if s.get("matched_flight_id")), None)
        assert matched is not None
        assert matched["matched_has_existing_track"] is True

    def test_no_match_sets_flag_false(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        segs = self._upload_and_get_session_segs(client, app, ac_id)
        assert all(not s.get("matched_has_existing_track") for s in segs)


class TestGpsCandidateStr:
    """Direct coverage of the match-picker label — separate from the
    fuzzy-match integration tests below, since most of those candidates
    don't happen to have both departure_time and arrival_time set."""

    def test_includes_time_range_when_both_set(self, app):
        import decimal
        from datetime import date, time

        from aircraft.routes import (
            _gps_candidate_str,  # pyright: ignore[reportMissingImports]
        )
        from models import Flight  # pyright: ignore[reportMissingImports]

        _, _, ac_id = _make_user_and_aircraft(app)
        with app.app_context():
            fe = Flight(
                aircraft_id=ac_id,
                date=date(2024, 6, 1),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                departure_time=time(9, 0),
                arrival_time=time(10, 30),
                single_pilot_se=decimal.Decimal("1.5"),
            )
            db.session.add(fe)
            db.session.commit()
            s = _gps_candidate_str(fe)
        assert "09:00" in s
        assert "10:30" in s
        assert "1.5 h" in s


class TestScoreGpsCandidate:
    """Unit coverage of _score_gps_candidate's time matching — a GPS track's
    single recorded block_off/block_on instant is compared against whichever
    of the existing row's departure_time/takeoff_time (or landing_time/
    arrival_time) are set, widened by offset_ring_step_minutes(offset_hours)
    on each side, since the track can start before engine start (setting up
    a flight plan on a tablet) or keep running a little after landing."""

    def _entry(self, **kw):
        defaults: dict = {
            "aircraft_id": 1,
            "departure_icao": "ZZZZ",
            "arrival_icao": "ZZZZ",
            "departure_time": None,
            "arrival_time": None,
            "takeoff_time": None,
            "landing_time": None,
            "flight_time": None,
            "landing_count": None,
            "flight_time_counter_end": None,
        }
        defaults.update(kw)
        return Flight(**defaults)

    def test_credit_spans_both_departure_and_takeoff_time(self, app):
        """GPS recording starting anywhere from departure_time to
        takeoff_time — not just close to one of them — scores full credit."""
        with app.app_context():
            existing = self._entry(departure_time=time(9, 0), takeoff_time=time(9, 18))
            for gps_time in (time(9, 0), time(9, 9), time(9, 18)):
                assert (
                    _score_gps_candidate({"takeoff_time": gps_time}, existing, 0.3)
                    == 1.0
                )

    def test_credit_extends_before_departure_time(self, app):
        """The exact scenario reported: GPS recording starts before engine
        start (setting up a flight plan on a tablet) — still full credit
        within the widened window before departure_time."""
        with app.app_context():
            existing = self._entry(departure_time=time(9, 0), takeoff_time=time(9, 18))
            assert (
                _score_gps_candidate({"takeoff_time": time(8, 54)}, existing, 0.3)
                == 1.0
            )

    def test_single_known_edge_still_widened(self, app):
        with app.app_context():
            existing = self._entry(takeoff_time=time(9, 0))
            assert (
                _score_gps_candidate({"takeoff_time": time(8, 54)}, existing, 0.3)
                == 1.0
            )
            assert (
                _score_gps_candidate({"takeoff_time": time(8, 48)}, existing, 0.3)
                == 0.75
            )

    def test_landing_side_spans_landing_and_arrival_time(self, app):
        with app.app_context():
            existing = self._entry(landing_time=time(10, 0), arrival_time=time(10, 18))
            assert (
                _score_gps_candidate({"landing_time": time(10, 24)}, existing, 0.3)
                == 1.0
            )

    def test_no_existing_time_scores_zero_for_that_dimension(self, app):
        with app.app_context():
            existing = self._entry()
            assert (
                _score_gps_candidate({"takeoff_time": time(9, 0)}, existing, 0.3) == 0.0
            )

    def test_reuses_non_time_signals(self, app):
        """Route/duration/landings/counter still count via
        _score_airframe_non_time_signals — not reimplemented here."""
        with app.app_context():
            existing = self._entry(
                departure_icao="EBOS", arrival_icao="EBBR", flight_time=1.5
            )
            fields = {
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time": 1.5,
            }
            # departure(1) + arrival(1) + duration(1) — no time-of-day data
            # on either side, no landing_count/counter in fields.
            assert _score_gps_candidate(fields, existing, 0.3) == 3


class TestFuzzyGpsMatchAircraftSide:
    """A flight logged manually or imported from a CSV (airframe or pilot
    logbook) never has block_off_utc/block_on_utc set, so the exact
    overlap check above can never find it — this is the fuzzy date/route/
    duration/landings fallback (docs/backlog.md's GPS-vs-CSV
    reconciliation follow-up), reusing airframe_import's near-match
    scorer."""

    def _upload_and_get_session_segs(self, client, app, ac_id):
        import io as _io

        gpx = _gpx_bytes(speeds_ms=[0.0, 20.0, 20.0, 20.0, 20.0, 0.0])
        client.post(
            f"/aircraft/{ac_id}/gps-import",
            data={"gps_files": (_io.BytesIO(gpx), "flight.gpx")},
            content_type="multipart/form-data",
        )
        resp = client.get(f"/aircraft/{ac_id}/gps-import/review")
        assert resp.status_code == 200
        with client.session_transaction() as sess:
            return _session_segments(sess)

    def test_fuzzy_match_finds_csv_imported_flight(self, client, app):
        import decimal
        from datetime import datetime as _dt

        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        segs_before = self._upload_and_get_session_segs(client, app, ac_id)
        seg0 = segs_before[0]

        with app.app_context():
            imported = Flight(
                aircraft_id=ac_id,
                date=_dt.fromisoformat(seg0["block_off_utc"]).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal(str(seg0["flight_time_rounded_h"])),
                landing_count=seg0["landing_count"],
                source="logbook_import",
                pic_user_id=uid,
                pic_name="Test Pilot",
            )
            db.session.add(imported)
            db.session.commit()
            imported_id = imported.id

        segs = self._upload_and_get_session_segs(client, app, ac_id)
        seg = segs[0]
        # The only candidate, at nearly the same time: a match, not a doubt
        # (a logbook records 0.1 h, a GPS log the second).
        assert seg["matched_ambiguous"] is False
        assert seg["matched_flight_id"] == imported_id
        assert seg["matched_flight_str"].startswith(f"#{imported_id} — ")

    def test_fuzzy_match_below_threshold_is_not_surfaced(self, client, app):
        """A same-day flight with a different route never reaches
        _CANDIDATE_MIN_SCORE — no possible-match prompt."""
        import decimal
        from datetime import datetime as _dt

        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        segs_before = self._upload_and_get_session_segs(client, app, ac_id)
        seg0 = segs_before[0]

        with app.app_context():
            unrelated = Flight(
                aircraft_id=ac_id,
                date=_dt.fromisoformat(seg0["block_off_utc"]).date(),
                departure_icao="EBLG",
                arrival_icao="EBCI",
                flight_time=decimal.Decimal("3.5"),
            )
            db.session.add(unrelated)
            db.session.commit()

        segs = self._upload_and_get_session_segs(client, app, ac_id)
        seg = segs[0]
        assert seg["matched_ambiguous"] is False
        assert seg["matched_candidates"] == []
        assert seg["matched_flight_id"] is None

    def test_confirm_fuzzy_match_merges_into_existing_flight(self, client, app):
        """Confirming the pre-selected fuzzy candidate attaches the GPS
        track to the existing row instead of creating a duplicate, and
        preserves the pilot-side data the CSV import already set."""
        import decimal
        from datetime import datetime as _dt

        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        segs_before = self._upload_and_get_session_segs(client, app, ac_id)
        seg0 = segs_before[0]

        with app.app_context():
            imported = Flight(
                aircraft_id=ac_id,
                date=_dt.fromisoformat(seg0["block_off_utc"]).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal(str(seg0["flight_time_rounded_h"])),
                landing_count=seg0["landing_count"],
                source="logbook_import",
                pic_user_id=uid,
                pic_name="Test Pilot",
                second_crew_name="Co Pilot",
                second_crew_role="COPILOT",
            )
            db.session.add(imported)
            db.session.commit()
            imported_id = imported.id

        self._upload_and_get_session_segs(client, app, ac_id)
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={
                "seg_idx": "0",
                "pilot_role": "pic",
                "matched_flight_id": str(imported_id),
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200

        with app.app_context():
            assert Flight.query.filter_by(aircraft_id=ac_id).count() == 1
            fe = db.session.get(Flight, imported_id)
            assert fe.gps_track_id is not None
            assert fe.block_off_utc is not None
            # Identity/EASA fields recomputed from the confirmed GPS
            # duration (apply_pilot_identity's job), but the *other* crew
            # slot the CSV import populated — untouched by this confirm —
            # survives the merge.
            assert fe.pic_user_id == uid
            assert fe.pic_name == "Test Pilot"
            assert fe.second_crew_name == "Co Pilot"
            assert fe.second_crew_role == "COPILOT"

    def test_confirm_fuzzy_match_none_of_these_creates_new_flight(self, client, app):
        import decimal
        from datetime import datetime as _dt

        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        segs_before = self._upload_and_get_session_segs(client, app, ac_id)
        seg0 = segs_before[0]

        with app.app_context():
            # Two equally likely candidates: the picker is shown.
            twins = [
                Flight(
                    aircraft_id=ac_id,
                    date=_dt.fromisoformat(seg0["block_off_utc"]).date(),
                    departure_icao="EBNM",
                    arrival_icao="EBAW",
                    flight_time=decimal.Decimal(str(seg0["flight_time_rounded_h"])),
                    landing_count=seg0["landing_count"],
                    source="logbook_import",
                )
                for _ in range(2)
            ]
            db.session.add_all(twins)
            db.session.commit()
            imported_id = twins[0].id

        segs = self._upload_and_get_session_segs(client, app, ac_id)
        assert segs[0]["matched_ambiguous"] is True
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "pic", "matched_flight_id": ""},
            follow_redirects=True,
        )
        assert resp.status_code == 200

        with app.app_context():
            assert Flight.query.filter_by(aircraft_id=ac_id).count() == 3
            fe = db.session.get(Flight, imported_id)
            assert fe.gps_track_id is None  # untouched


# ── Skip functionality ────────────────────────────────────────────────────────


class TestGpsSegmentSkip:
    """Coverage for the per-segment Skip button in gps_import_confirm_one."""

    def _set_two_segment_session(self, client, uid, ac_id):
        seg0 = {
            "block_off_utc": "2024-06-01T10:00:00+00:00",
            "block_on_utc": "2024-06-01T11:00:00+00:00",
            "departure_icao": "EBNM",
            "arrival_icao": "EBAW",
            "flight_time_raw_h": 1.0,
            "flight_time_rounded_h": 1.0,
            "landing_count": 1,
            "is_ground_only": False,
            "track_geojson": None,
            "matched_flight_id": None,
            "matched_flight_str": None,
            "matched_has_existing_track": False,
        }
        seg1 = {
            **seg0,
            "block_off_utc": "2024-06-01T12:00:00+00:00",
            "block_on_utc": "2024-06-01T13:00:00+00:00",
        }
        with client.session_transaction() as sess:
            sess["gps_import"] = {
                "user_id": uid,
                "aircraft_id": ac_id,
                "files": [
                    {
                        "tmp_path": "/tmp/x.gpx",
                        "original_filename": "f.gpx",
                        "format": "gpx",
                    }
                ],
                "segments": [seg0, seg1],
                "skipped_empty": 0,
                "other_aircraft": False,
                "other_ac_make_model": "",
                "other_ac_reg": "",
            }

    def test_skip_partial_marks_skipped_and_redirects_to_review(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_two_segment_session(client, uid, ac_id)
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "none", "skip": "1"},
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        assert "review" in resp.headers["Location"]
        with client.session_transaction() as sess:
            confirmed = sess["gps_import"]["confirmed_segments"]
        assert confirmed.get("0") == "skip"
        assert "1" not in confirmed

    def test_skip_all_clears_session_and_redirects_to_flights(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_two_segment_session(client, uid, ac_id)
        # Skip segment 0 first
        client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "none", "skip": "1"},
            follow_redirects=False,
        )
        # Skip segment 1 — all handled
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "1", "pilot_role": "none", "skip": "1"},
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        # Redirect target now uses the registration (AircraftRefConverter)
        # rather than the numeric id.
        assert "/aircraft/OO-GPS/flights" in resp.headers["Location"]
        with client.session_transaction() as sess:
            assert "gps_import" not in sess

    def test_skip_last_after_confirm_redirects_to_logbook_when_pic(self, client, app):
        """Skipping the last segment when prior segments were PIC → logbook redirect."""

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_two_segment_session(client, uid, ac_id)
        # Confirm segment 0 as PIC
        client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "pic"},
            follow_redirects=False,
        )
        # Skip segment 1 — all handled, pilot_role "pic" in form
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "1", "pilot_role": "pic", "skip": "1"},
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        assert "/pilot/logbook" in resp.headers["Location"]

    def test_skip_already_confirmed_segment_redirects(self, client, app):
        """Trying to skip an already-handled segment is rejected."""
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_two_segment_session(client, uid, ac_id)
        with client.session_transaction() as sess:
            sess["gps_import"]["confirmed_segments"] = {"0": "skip"}
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "none", "skip": "1"},
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        assert "review" in resp.headers["Location"]

    def test_skip_all_with_invalid_pilot_role_redirects_to_flights(self, client, app):
        """Invalid pilot_role is normalised to 'none' — all-skip redirects to flights."""
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_two_segment_session(client, uid, ac_id)
        client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "bad_value", "skip": "1"},
            follow_redirects=False,
        )
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "1", "pilot_role": "bad_value", "skip": "1"},
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        # Redirect target now uses the registration (AircraftRefConverter)
        # rather than the numeric id.
        assert "/aircraft/OO-GPS/flights" in resp.headers["Location"]


# ── Route integration: flight_detail ─────────────────────────────────────────


class TestFlightDetail:
    def test_flight_detail_loads(self, client, app):
        import decimal

        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        with app.app_context():
            entry = Flight(
                aircraft_id=ac_id,
                date=datetime(2024, 6, 1).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("1.0"),
                source="manual",
            )
            db.session.add(entry)
            db.session.commit()
            entry_id = entry.id
        resp = client.get(f"/aircraft/{ac_id}/flights/{entry_id}")
        assert resp.status_code == 200

    def test_flight_detail_wrong_aircraft_404(self, client, app):
        import decimal

        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, tenant_id, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        # Create a second aircraft in the same tenant, attach the flight to it
        with app.app_context():
            from models import Aircraft  # pyright: ignore[reportMissingImports]

            ac2 = Aircraft(
                tenant_id=tenant_id,
                registration="OO-OTH",
                make="Piper",
                model="PA-28",
            )
            db.session.add(ac2)
            db.session.flush()
            entry = Flight(
                aircraft_id=ac2.id,
                date=datetime(2024, 6, 1).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("1.0"),
                source="manual",
            )
            db.session.add(entry)
            db.session.commit()
            entry_id = entry.id
        # Requesting the flight via the wrong aircraft → 404
        resp = client.get(f"/aircraft/{ac_id}/flights/{entry_id}")
        assert resp.status_code == 404

    def test_flight_detail_with_gps_track_renders_map(self, client, app):
        import decimal

        from models import Flight, GpsTrack  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        with app.app_context():
            track = GpsTrack(
                source_filename="flight.gpx",
                geojson={"type": "FeatureCollection", "features": []},
            )
            db.session.add(track)
            db.session.flush()
            entry = Flight(
                aircraft_id=ac_id,
                date=datetime(2024, 6, 1).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("1.0"),
                source="manual",
                gps_track_id=track.id,
            )
            db.session.add(entry)
            db.session.commit()
            entry_id = entry.id
        resp = client.get(f"/aircraft/{ac_id}/flights/{entry_id}")
        assert resp.status_code == 200
        assert b"detail-map" in resp.data


# ── Route: retired logbook precision setting ────────────────────────────────


class TestSaveAircraftPrecision:
    def test_legacy_minute_preference_is_ignored(self, client, app) -> None:
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        resp = client.post(
            f"/aircraft/{ac_id}/edit",
            data={
                "registration": "OO-GPS",
                "make": "Cessna",
                "model": "172",
                "logbook_time_precision": "minute",
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        assert (
            b'name="logbook_time_precision"'
            not in client.get(f"/aircraft/{ac_id}/edit").data
        )
        with app.app_context():
            ac = db.session.get(Aircraft, ac_id)
            assert ac.logbook_time_precision == "tenth_hour"


# ── Route: upload file with empty filename ────────────────────────────────────


class TestGpsUploadEmptyFilename:
    def test_empty_filename_skipped(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        # Line 812 only short-circuits when ALL files have empty names.
        # To reach line 824 we need at least one real file so the loop runs,
        # then an empty-named file that the loop skips.
        gpx = _gpx_bytes(speeds_ms=[0.0, 20.0, 20.0, 20.0, 20.0, 0.0])
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import",
            data={
                "gps_files": [
                    (io.BytesIO(gpx), "flight.gpx"),
                    (io.BytesIO(b"extra"), ""),
                ]
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert resp.status_code == 200


# ── Route: confirm with empty dep/arr ICAO ────────────────────────────────────


class TestGpsConfirmEmptyIcao:
    def _make_segment_no_icao(self):
        return {
            "idx": 0,
            "block_off_utc": "2024-06-01T10:00:00+00:00",
            "block_on_utc": "2024-06-01T11:00:00+00:00",
            "takeoff_utc": "2024-06-01T10:02:00+00:00",
            "landing_utc": "2024-06-01T10:58:00+00:00",
            "departure_icao": "",
            "arrival_icao": "",
            "flight_time_raw_h": 1.0,
            "flight_time_rounded_h": 1.0,
            "landing_count": 1,
            "is_ground_only": False,
            "track_geojson": {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": []},
                "properties": {},
            },
        }

    def test_confirm_empty_icao_uses_fallback(self, client, app):
        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        with client.session_transaction() as sess:
            sess["gps_import"] = {
                "user_id": uid,
                "aircraft_id": ac_id,
                "files": [
                    {
                        "tmp_path": "/tmp/nonexistent.gpx",
                        "original_filename": "flight.gpx",
                        "format": "gpx",
                        "classification": "flight",
                        "trkpt_count": 5,
                        "hint_dep": None,
                        "hint_arr": None,
                    }
                ],
                "segments": [self._make_segment_no_icao()],
                "skipped_empty": 0,
            }
        # dep_icao and arr_icao both empty → fall back to "????" (lines 1025, 1027)
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0"},
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            entry = Flight.query.filter_by(aircraft_id=ac_id).first()
            assert entry is not None
            assert entry.departure_icao == "????"
            assert entry.arrival_icao == "????"


# ── Route: rollback wrong aircraft → 404 ────────────────────────────────────


class TestGpsRollbackWrongAircraft:
    def test_rollback_wrong_aircraft_404(self, client, app):
        uid, tenant_id, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        with app.app_context():
            # Create a second aircraft in same tenant
            ac2 = Aircraft(
                tenant_id=tenant_id,
                registration="OO-OTH",
                make="Piper",
                model="PA-28",
            )
            db.session.add(ac2)
            db.session.flush()
            # Batch belongs to ac2
            batch = AircraftGpsImportBatch(
                aircraft_id=ac2.id,
                pilot_user_id=uid,
                source_filenames=["test.gpx"],
                format_detected="gpx",
                segments_found=1,
                segments_imported=1,
            )
            db.session.add(batch)
            db.session.commit()
            batch_id = batch.id

        # Request rollback via ac_id (different aircraft) → 404
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/{batch_id}/rollback",
            follow_redirects=False,
        )
        assert resp.status_code == 404


# ── Unit: _load_segment_geojson ──────────────────────────────────────────────


class TestLoadSegmentGeojson:
    def test_returns_none_when_no_path(self):
        from aircraft.routes import (
            _load_segment_geojson,  # pyright: ignore[reportMissingImports]
        )

        assert _load_segment_geojson({}) is None

    def test_returns_none_when_path_missing(self):
        from aircraft.routes import (
            _load_segment_geojson,  # pyright: ignore[reportMissingImports]
        )

        assert (
            _load_segment_geojson({"geojson_path": "/nonexistent/path.geojson"}) is None
        )

    def test_reads_geojson_from_file(self):
        from aircraft.routes import (
            _load_segment_geojson,  # pyright: ignore[reportMissingImports]
        )

        geojson = {
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": []},
            "properties": {},
        }
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".geojson", delete=False
        ) as fh:
            json.dump(geojson, fh)
            path = fh.name
        try:
            result = _load_segment_geojson({"geojson_path": path})
            assert result == geojson
        finally:
            os.unlink(path)


# ── Route: confirm geojson cleanup OSError ───────────────────────────────────


class TestConfirmGeojsonCleanupError:
    """Confirm route must not crash when geojson tmp-file cleanup raises OSError."""

    def _make_segment_with_geojson(self, geojson_path):
        return {
            "idx": 0,
            "block_off_utc": "2024-06-01T10:00:00+00:00",
            "block_on_utc": "2024-06-01T11:00:00+00:00",
            "takeoff_utc": "2024-06-01T10:02:00+00:00",
            "landing_utc": "2024-06-01T10:58:00+00:00",
            "departure_icao": "EBNM",
            "arrival_icao": "EBAW",
            "flight_time_raw_h": 1.0,
            "flight_time_rounded_h": 1.0,
            "landing_count": 1,
            "is_ground_only": False,
            "geojson_path": geojson_path,
        }

    def test_confirm_survives_geojson_unlink_error(self, client, app):
        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)

        geojson = {
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": []},
            "properties": {},
        }
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".geojson", delete=False
        ) as fh:
            json.dump(geojson, fh)
            gj_path = fh.name

        with client.session_transaction() as sess:
            sess["gps_import"] = {
                "user_id": uid,
                "aircraft_id": ac_id,
                "files": [
                    {
                        "tmp_path": "/tmp/nonexistent.gpx",
                        "original_filename": "f.gpx",
                        "format": "gpx",
                        "classification": "flight",
                        "trkpt_count": 5,
                        "hint_dep": None,
                        "hint_arr": None,
                    }
                ],
                "segments": [self._make_segment_with_geojson(gj_path)],
                "skipped_empty": 0,
            }

        real_unlink = os.unlink

        def selective_unlink(path):
            if path == gj_path:
                raise OSError("simulated cleanup failure")
            real_unlink(path)

        with patch("aircraft.routes.os.unlink", side_effect=selective_unlink):
            resp = client.post(
                f"/aircraft/{ac_id}/gps-import/confirm-one",
                data={"seg_idx": "0"},
                follow_redirects=True,
            )

        assert resp.status_code == 200
        with app.app_context():
            assert Flight.query.filter_by(aircraft_id=ac_id).count() == 1
        # Clean up the file if it wasn't deleted due to the simulated error
        if os.path.exists(gj_path):
            os.unlink(gj_path)


# ── Phase 31: GPS import other-aircraft mode ──────────────────────────────────


class TestGpsImportOtherAircraft:
    """GPS import in other-aircraft mode: a standalone Flight row (aircraft_id
    NULL, other_aircraft_* free text) rather than one linked to a managed
    Aircraft."""

    def _set_confirm_session(
        self,
        client,
        uid,
        ac_id,
        other_aircraft=True,
        other_ac_make_model="Piper PA-28",
        other_ac_reg="OO-TST",
    ):
        with client.session_transaction() as sess:
            sess["gps_import"] = {
                "user_id": uid,
                "aircraft_id": ac_id,
                "files": [
                    {
                        "original_filename": "test.gpx",
                        "format": "gpx",
                        "tmp_path": "/tmp/x",
                    }
                ],
                "skipped_empty": 0,
                "segments": [
                    {
                        "block_off_utc": "2026-05-26T09:00:00",
                        "block_on_utc": "2026-05-26T10:00:00",
                        "flight_time_raw_h": 1.0,
                        "flight_time_rounded_h": 1.0,
                        "departure_icao": "EBNM",
                        "arrival_icao": "EBAW",
                        "is_ground_only": False,
                        "landing_count": 1,
                        "track_geojson": None,
                        "matched_flight_id": None,
                        "matched_flight_str": None,
                    }
                ],
                "other_aircraft": other_aircraft,
                "other_ac_make_model": other_ac_make_model,
                "other_ac_reg": other_ac_reg,
            }

    def test_other_aircraft_creates_logbook_entry_not_flight_entry(self, client, app):
        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_confirm_session(client, uid, ac_id)

        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "pic"},
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            # No airframe-side row was created against the managed aircraft
            assert Flight.query.filter_by(aircraft_id=ac_id).count() == 0
            entry = Flight.query.filter_by(pic_user_id=uid).first()
            assert entry is not None
            assert entry.other_aircraft_type == "Piper PA-28"
            assert entry.other_aircraft_registration == "OO-TST"
            assert entry.aircraft_id is None
            assert entry.function_pic is not None

    def test_other_aircraft_dual_role(self, client, app):
        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_confirm_session(client, uid, ac_id)

        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "dual"},
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            entry = Flight.query.filter_by(second_crew_user_id=uid).first()
            assert entry is not None
            assert entry.function_dual is not None
            assert entry.function_pic is None

    def test_other_aircraft_role_none_defaults_to_pic(self, client, app):
        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_confirm_session(client, uid, ac_id)

        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "none"},
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            entry = Flight.query.filter_by(pic_user_id=uid).first()
            assert entry is not None
            assert entry.function_pic is not None

    def test_other_aircraft_rollback_deletes_logbook_entry(self, client, app):
        """KNOWN APP BUG (found while porting this test to the unified Flight
        model, deliberately not fixed here — see task notes): the standalone
        Flight row built in the "entry is None" branch of
        _gps_import_create_segment (app/aircraft/routes.py, the `entry =
        Flight(...)` call around line 1513) never sets
        gps_import_batch_id=batch.id, unlike the airframe-linked branch a
        few lines above it that does. gps_import_rollback filters on
        `Flight.query.filter_by(gps_import_batch_id=batch.id)`, so an
        other-aircraft-mode GPS import can never be rolled back — the batch
        row gets deleted but the Flight it created is silently orphaned.
        This test still asserts the correct/intended behaviour and is
        expected to fail (0 == 1) until that's fixed in app code."""
        from models import (  # pyright: ignore[reportMissingImports]
            AircraftGpsImportBatch,
            Flight,
        )

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_confirm_session(client, uid, ac_id)

        # Import
        client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "pic"},
            follow_redirects=True,
        )

        with app.app_context():
            batch = AircraftGpsImportBatch.query.filter_by(aircraft_id=ac_id).first()
            assert batch is not None
            batch_id = batch.id
            assert Flight.query.filter_by(gps_import_batch_id=batch_id).count() == 1

        # Rollback
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/{batch_id}/rollback",
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            assert Flight.query.filter_by(gps_import_batch_id=batch_id).count() == 0

    def test_other_aircraft_batch_stores_make_model_and_reg(self, client, app):
        from models import (
            AircraftGpsImportBatch,  # pyright: ignore[reportMissingImports]
        )

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_confirm_session(
            client, uid, ac_id, other_ac_make_model="Cessna 172", other_ac_reg="OO-XYZ"
        )

        client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "pic"},
            follow_redirects=True,
        )
        with app.app_context():
            batch = AircraftGpsImportBatch.query.filter_by(aircraft_id=ac_id).first()
            assert batch is not None
            assert batch.other_aircraft_make_model == "Cessna 172"
            assert batch.other_aircraft_registration == "OO-XYZ"


# ── Confirm redirect: logbook vs flight list ──────────────────────────────────


class TestConfirmRedirect:
    """After GPS confirm, redirect goes to the pilot logbook (PIC/dual) or aircraft
    flight list (not flying)."""

    def _set_session(self, client, uid, ac_id):
        with client.session_transaction() as sess:
            sess["gps_import"] = {
                "user_id": uid,
                "aircraft_id": ac_id,
                "files": [
                    {
                        "original_filename": "f.gpx",
                        "format": "gpx",
                        "tmp_path": "/tmp/x",
                    }
                ],
                "skipped_empty": 0,
                "segments": [
                    {
                        "block_off_utc": "2024-06-01T10:00:00+00:00",
                        "block_on_utc": "2024-06-01T11:00:00+00:00",
                        "flight_time_raw_h": 1.0,
                        "flight_time_rounded_h": 1.0,
                        "departure_icao": "EBNM",
                        "arrival_icao": "EBAW",
                        "is_ground_only": False,
                        "landing_count": 1,
                        "track_geojson": None,
                        "matched_flight_id": None,
                        "matched_flight_str": None,
                    }
                ],
                "other_aircraft": False,
                "other_ac_make_model": "",
                "other_ac_reg": "",
            }

    def test_pic_role_redirects_to_pilot_logbook(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_session(client, uid, ac_id)
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "pic"},
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        assert "/pilot/logbook" in resp.headers["Location"]

    def test_dual_role_redirects_to_pilot_logbook(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_session(client, uid, ac_id)
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "dual"},
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        assert "/pilot/logbook" in resp.headers["Location"]

    def test_none_role_redirects_to_aircraft_flights(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_session(client, uid, ac_id)
        resp = client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "none"},
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        # Redirect target now uses the registration (AircraftRefConverter)
        # rather than the numeric id.
        assert "/aircraft/OO-GPS/flights" in resp.headers["Location"]


# ── Confirm: nature_of_flight and remarks fields ──────────────────────────────


class TestConfirmNatureAndRemarks:
    """Nature and remarks from the review form are persisted on the unified
    Flight row: nature_of_flight always, notes (remarks) only when a pilot
    identity is attached to the row."""

    def _set_session(self, client, uid, ac_id):
        with client.session_transaction() as sess:
            sess["gps_import"] = {
                "user_id": uid,
                "aircraft_id": ac_id,
                "files": [
                    {
                        "original_filename": "f.gpx",
                        "format": "gpx",
                        "tmp_path": "/tmp/x",
                    }
                ],
                "skipped_empty": 0,
                "segments": [
                    {
                        "block_off_utc": "2024-06-01T10:00:00+00:00",
                        "block_on_utc": "2024-06-01T11:00:00+00:00",
                        "flight_time_raw_h": 1.0,
                        "flight_time_rounded_h": 1.0,
                        "departure_icao": "EBNM",
                        "arrival_icao": "EBAW",
                        "is_ground_only": False,
                        "landing_count": 1,
                        "track_geojson": None,
                        "matched_flight_id": None,
                        "matched_flight_str": None,
                    }
                ],
                "other_aircraft": False,
                "other_ac_make_model": "",
                "other_ac_reg": "",
            }

    def test_nature_stored_on_flight_entry(self, client, app):
        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_session(client, uid, ac_id)
        client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={
                "seg_idx": "0",
                "pilot_role": "none",
                "nature": "Navigation",
            },
            follow_redirects=True,
        )
        with app.app_context():
            entry = Flight.query.filter_by(aircraft_id=ac_id).first()
            assert entry is not None
            assert entry.nature_of_flight == "Navigation"

    def test_remarks_stored_on_pilot_logbook_entry(self, client, app):
        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_session(client, uid, ac_id)
        client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={
                "seg_idx": "0",
                "pilot_role": "pic",
                "remarks": "Smooth landing",
            },
            follow_redirects=True,
        )
        with app.app_context():
            entry = Flight.query.filter_by(pic_user_id=uid).first()
            assert entry is not None
            assert entry.notes == "Smooth landing"

    def test_empty_nature_stored_as_null(self, client, app):
        from models import Flight  # pyright: ignore[reportMissingImports]

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        self._set_session(client, uid, ac_id)
        client.post(
            f"/aircraft/{ac_id}/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "none"},
            follow_redirects=True,
        )
        with app.app_context():
            entry = Flight.query.filter_by(aircraft_id=ac_id).first()
            assert entry is not None
            assert entry.nature_of_flight is None


class TestUploadTooLarge:
    """A multi-file upload over MAX_CONTENT_LENGTH in total (e.g. a season of
    Garmin data logs, each file within the per-file limit) gets a reason and
    a way back to the form, not a bare 413 page."""

    def _post_oversized(self, client, ac_id, headers):
        return client.post(
            f"/aircraft/{ac_id}/gps-import",
            data={
                "gps_files": [
                    (io.BytesIO(b"x" * 4096), f"log_{i}.csv") for i in range(2)
                ]
            },
            content_type="multipart/form-data",
            headers=headers,
        )

    def test_redirects_back_to_form_with_message(self, client, app, monkeypatch):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        monkeypatch.setitem(app.config, "MAX_CONTENT_LENGTH", 4096)
        form_url = f"http://localhost/aircraft/{ac_id}/gps-import"
        resp = self._post_oversized(client, ac_id, {"Referer": form_url})
        assert resp.status_code == 302
        assert resp.headers["Location"] == f"/aircraft/{ac_id}/gps-import"
        with client.session_transaction() as sess:
            flashes = sess.get("_flashes", [])
        assert any(
            cat == "danger" and "maximum 0 MB in total" in msg for cat, msg in flashes
        )

    def test_foreign_referrer_falls_back_to_home(self, client, app, monkeypatch):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        monkeypatch.setitem(app.config, "MAX_CONTENT_LENGTH", 4096)
        resp = self._post_oversized(client, ac_id, {"Referer": "https://evil.example/"})
        assert resp.status_code == 302
        assert resp.headers["Location"] == "/"

    def test_keeps_query_string(self, client, app, monkeypatch):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        monkeypatch.setitem(app.config, "MAX_CONTENT_LENGTH", 4096)
        resp = self._post_oversized(
            client, ac_id, {"Referer": "http://localhost/pilot/gps-import?x=1"}
        )
        assert resp.headers["Location"] == "/pilot/gps-import?x=1"

    def test_protocol_relative_path_falls_back_to_home(self, client, app, monkeypatch):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        monkeypatch.setitem(app.config, "MAX_CONTENT_LENGTH", 4096)
        resp = self._post_oversized(
            client, ac_id, {"Referer": "http://localhost//evil.example/x"}
        )
        assert resp.headers["Location"] == "/"
