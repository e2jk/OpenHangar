"""Tests for pilot GPS import (airplane-agnostic batch upload from pilot logbook)."""

import contextlib
import decimal
import io
import os
import re
import tempfile
from datetime import UTC, date, datetime, time
from textwrap import dedent

import pw_hash as _pw_hash  # pyright: ignore[reportMissingImports]
from flask import Flask
from flask.testing import FlaskClient
from models import (  # pyright: ignore[reportMissingImports]
    Aircraft,
    Flight,
    GpsTrack,
    Role,
    Tenant,
    TenantUser,
    User,
    db,
)

from tests.test_gps_import import _session_segments  # pyright: ignore[reportMissingImports]

# ── Helpers ───────────────────────────────────────────────────────────────────


def _utc(h: int, m: int = 0) -> datetime:
    return datetime(2024, 6, 1, h, m, tzinfo=UTC)


def _gpx_bytes(speeds_ms=None) -> bytes:
    if speeds_ms is None:
        speeds_ms = [0.0, 20.0, 20.0, 0.0]
    trkpts = ""
    for i, spd in enumerate(speeds_ms):
        t = f"2024-06-01T10:0{i}:00Z"
        trkpts += (
            f'\n      <trkpt lat="51.{i}" lon="4.{i}">'
            f"\n        <ele>100</ele>"
            f"\n        <speed>{spd}</speed>"
            f"\n        <time>{t}</time>"
            f"\n      </trkpt>"
        )
    return dedent(f"""<?xml version="1.0"?>
    <gpx xmlns="http://www.topografix.com/GPX/1/1">
      <trk><name>EBNM - EBAW</name><trkseg>{trkpts}
      </trkseg></trk>
    </gpx>
    """).encode()


def _make_user_and_aircraft(app, email="pgps@example.com", reg="OO-PIL"):
    with app.app_context():
        user = User(
            email=email,
            password_hash=_pw_hash.hash("pw"),
            is_active=True,
        )
        db.session.add(user)
        db.session.flush()
        tenant = Tenant(name="Pilot GPS Hangar")
        db.session.add(tenant)
        db.session.flush()
        db.session.add(
            TenantUser(user_id=user.id, tenant_id=tenant.id, role=Role.PILOT)
        )
        ac = Aircraft(
            tenant_id=tenant.id,
            registration=reg,
            make="Piper",
            model="PA-28",
        )
        db.session.add(ac)
        db.session.commit()
        return user.id, tenant.id, ac.id


def _login(client, uid):
    with client.session_transaction() as sess:
        sess["user_id"] = uid
        sess["pilot_access"] = True


def _seg_dict(idx=0, matched_flight_id=None):
    """Build a segment dict suitable for session['pilot_gps_import']['segments']."""
    return {
        "idx": idx,
        "block_off_utc": "2024-06-01T10:00:00+00:00",
        "block_on_utc": "2024-06-01T11:00:00+00:00",
        "takeoff_utc": "2024-06-01T10:02:00+00:00",
        "landing_utc": "2024-06-01T10:58:00+00:00",
        "departure_icao": "EBNM",
        "arrival_icao": "EBAW",
        "flight_time_raw_h": 1.0,
        "flight_time_rounded_h": 1.0,
        "flight_time_h": 1.0,
        "landing_count": 1,
        "is_ground_only": False,
        "track_geojson": None,
        "geojson_path": None,
        "matched_flight_id": matched_flight_id,
        "matched_flight_str": None,
        "matched_has_existing_track": False,
        "matched_aircraft_id": None,
        "matched_aircraft_reg": None,
        "matched_ambiguous": False,
        "matched_candidates": [],
        "linked_pilot_entries": [],
    }


def _set_upload_session(client, uid, segments=None, files=None):
    with client.session_transaction() as sess:
        sess["pilot_gps_import"] = {
            "user_id": uid,
            "files": files
            or [
                {
                    "tmp_path": "/tmp/nonexistent.gpx",
                    "original_filename": "flight.gpx",
                    "format": "gpx",
                    "classification": "flight",
                    "trkpt_count": 5,
                    "hint_dep": None,
                    "hint_arr": None,
                    "device_id": None,
                }
            ],
            "segments": segments or [_seg_dict()],
            "skipped_empty": 0,
        }


# ── Upload route ─────────────────────────────────────────────────────────────


class TestPilotGpsUpload:
    def test_get_renders_page(self, client, app):
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        resp = client.get("/pilot/gps-import")
        assert resp.status_code == 200
        assert b"GPS" in resp.data

    def test_unauthenticated_redirects(self, client, app):
        resp = client.get("/pilot/gps-import")
        assert resp.status_code == 302

    def test_post_no_file_flashes_warning(self, client, app):
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        resp = client.post(
            "/pilot/gps-import",
            data={},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert resp.status_code == 200
        assert b"GPS" in resp.data

    def test_post_unsupported_ext_flashes_error(self, client, app):
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        resp = client.post(
            "/pilot/gps-import",
            data={"gps_files": (io.BytesIO(b"data"), "track.nmea")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert resp.status_code == 200
        assert b"unsupported" in resp.data.lower()

    def test_post_empty_gpx_flashes_skipped(self, client, app):
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        empty_gpx = b'<?xml version="1.0"?><gpx xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg></trkseg></trk></gpx>'
        resp = client.post(
            "/pilot/gps-import",
            data={"gps_files": (io.BytesIO(empty_gpx), "empty.gpx")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert resp.status_code == 200

    def test_post_valid_gpx_agnostic_sets_session_and_redirects(self, client, app):
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        gpx = _gpx_bytes(speeds_ms=[0.0, 20.0, 20.0, 20.0, 20.0, 0.0])
        resp = client.post(
            "/pilot/gps-import",
            data={"gps_files": (io.BytesIO(gpx), "flight.gpx"), "mode": "agnostic"},
            content_type="multipart/form-data",
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        assert "pilot/gps-import/review" in resp.headers["Location"]
        with client.session_transaction() as sess:
            assert "pilot_gps_import" in sess

    def test_post_valid_gpx_one_aircraft_sets_gps_import_session(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        gpx = _gpx_bytes(speeds_ms=[0.0, 20.0, 20.0, 20.0, 20.0, 0.0])
        resp = client.post(
            "/pilot/gps-import",
            data={
                "gps_files": (io.BytesIO(gpx), "flight.gpx"),
                "mode": "one_aircraft",
                "aircraft_id": str(ac_id),
            },
            content_type="multipart/form-data",
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        # Redirect target now uses the registration (AircraftRefConverter)
        # rather than the numeric id.
        assert "/aircraft/OO-PIL/gps-import/review" in resp.headers["Location"]
        with client.session_transaction() as sess:
            assert "gps_import" in sess
            assert sess["gps_import"]["aircraft_id"] == ac_id

    def test_post_one_aircraft_no_aircraft_id_flashes_warning(self, client, app):
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        gpx = _gpx_bytes(speeds_ms=[0.0, 20.0, 20.0, 20.0, 20.0, 0.0])
        resp = client.post(
            "/pilot/gps-import",
            data={
                "gps_files": (io.BytesIO(gpx), "flight.gpx"),
                "mode": "one_aircraft",
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert resp.status_code == 200
        assert b"aircraft" in resp.data.lower()

    def test_post_empty_filename_silently_skipped(self, client, app):
        """Werkzeug routes empty-filename parts to request.form, not request.files.
        The continue branch is excluded via pragma; this test documents the behavior.
        """
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        resp = client.post(
            "/pilot/gps-import",
            data={"gps_files": (io.BytesIO(b"data"), "")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert resp.status_code == 200

    def test_post_file_too_large_flashes_error(self, client, app):
        """Files exceeding the byte limit produce an error flash (lines 1126-1127)."""
        from unittest.mock import patch

        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        with patch("aircraft.routes._GPS_MAX_BYTES", 5):
            resp = client.post(
                "/pilot/gps-import",
                data={"gps_files": (io.BytesIO(b"1234567"), "track.gpx")},
                content_type="multipart/form-data",
                follow_redirects=True,
            )
        assert resp.status_code == 200
        assert b"too large" in resp.data.lower()

    def test_post_parse_error_flashes_error(self, client, app):
        """ValueError from parse_gps_file produces an error flash (lines 1130-1132)."""
        from unittest.mock import patch

        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        with patch(
            "aircraft.routes.parse_gps_file",
            side_effect=ValueError("bad format"),
        ):
            resp = client.post(
                "/pilot/gps-import",
                data={"gps_files": (io.BytesIO(b"garbage"), "track.gpx")},
                content_type="multipart/form-data",
                follow_redirects=True,
            )
        assert resp.status_code == 200
        assert b"bad format" in resp.data


# ── Review route ──────────────────────────────────────────────────────────────


class TestPilotGpsReview:
    def test_review_can_split_a_recording(
        self, client: FlaskClient, app: Flask
    ) -> None:
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        path = "/pilot/gps-import"
        assert client.post(f"{path}/split").status_code == 404
        gpx = _gpx_bytes(speeds_ms=[0, 20, 20, 20, 20, 0])
        upload = client.post(
            path, data={"gps_files": (io.BytesIO(gpx), "split-test.gpx")}
        )
        assert upload.status_code == 302
        assert b'id="gps-cut-0"' in client.get(f"{path}/review").data
        split = client.post(
            f"{path}/split",
            data={"cut": "2024-06-01T10:03", "segment": 0},
            follow_redirects=True,
        )
        assert split.status_code == 200
        assert b'id="gps-cut-1"' in split.data

    def test_undo_keeps_the_pilot_entry(self, client: FlaskClient, app: Flask) -> None:
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        path = "/pilot/gps-import"
        assert client.post(f"{path}/undo").status_code == 404
        gpx = _gpx_bytes(speeds_ms=[0, 20, 20, 20, 20, 0])
        assert (
            client.post(
                path, data={"gps_files": (io.BytesIO(gpx), "undo-test.gpx")}
            ).status_code
            == 302
        )
        assert client.get(f"{path}/review").status_code == 200
        assert (
            client.post(
                f"{path}/split", data={"cut": "2024-06-01T10:03", "segment": 0}
            ).status_code
            == 302
        )
        confirm = {"seg_idx": 0, "split_revision": 1, "other_reg": "OO-UNDO"}
        page = client.post(f"{path}/confirm-one", data=confirm, follow_redirects=True)
        marker = re.search(rb'name="confirmation" value="([0-9a-f]+)"', page.data)
        assert marker is not None
        undo = {**confirm, "confirmation": marker.group(1).decode()}
        page = client.post(f"{path}/undo", data=undo, follow_redirects=True)
        assert b"GPS link undone." in page.data
        with app.app_context():
            flight = Flight.query.filter_by(other_aircraft_registration="OO-UNDO").one()
            assert flight.pic_user_id == uid
            assert flight.gps_track_id is None

    def test_no_session_redirects_to_upload(self, client, app):
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        resp = client.get("/pilot/gps-import/review", follow_redirects=False)
        assert resp.status_code == 302
        assert "pilot/gps-import" in resp.headers["Location"]

    def test_session_with_real_gpx_renders_review(self, client, app):
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        gpx = _gpx_bytes(speeds_ms=[0.0, 20.0, 20.0, 20.0, 20.0, 0.0])
        with tempfile.NamedTemporaryFile(suffix=".gpx", delete=False) as tf:
            tf.write(gpx)
            tmp_path = tf.name
        try:
            with client.session_transaction() as sess:
                sess["pilot_gps_import"] = {
                    "user_id": uid,
                    "files": [
                        {
                            "tmp_path": tmp_path,
                            "original_filename": "flight.gpx",
                            "format": "gpx",
                            "classification": "flight",
                            "trkpt_count": 6,
                            "hint_dep": "EBNM",
                            "hint_arr": "EBAW",
                            "device_id": None,
                        }
                    ],
                    "skipped_empty": 0,
                }
            resp = client.get("/pilot/gps-import/review")
            assert resp.status_code == 200
            assert b"GPS" in resp.data
        finally:
            os.unlink(tmp_path)

    def test_missing_tmp_file_redirects_to_upload(self, client, app):
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        with client.session_transaction() as sess:
            sess["pilot_gps_import"] = {
                "user_id": uid,
                "files": [
                    {
                        "tmp_path": "/tmp/no-such-file-99999.gpx",
                        "original_filename": "missing.gpx",
                        "format": "gpx",
                        "classification": "flight",
                        "trkpt_count": 4,
                        "hint_dep": None,
                        "hint_arr": None,
                        "device_id": None,
                    }
                ],
                "skipped_empty": 0,
            }
        resp = client.get("/pilot/gps-import/review", follow_redirects=False)
        assert resp.status_code == 302
        assert "pilot/gps-import" in resp.headers["Location"]

    def test_match_via_pic_user_id(self, client, app):
        """A Flight where the pilot occupies the pic_user_id slot is
        returned as a match for the segment."""
        import decimal

        uid, _tenant_id, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)

        gpx = _gpx_bytes(speeds_ms=[0.0, 20.0, 20.0, 20.0, 20.0, 0.0])
        with tempfile.NamedTemporaryFile(suffix=".gpx", delete=False) as tf:
            tf.write(gpx)
            tmp_path = tf.name

        try:
            with app.app_context():
                entry = Flight(
                    aircraft_id=ac_id,
                    date=datetime(2024, 6, 1).date(),
                    departure_icao="EBNM",
                    arrival_icao="EBAW",
                    flight_time=decimal.Decimal("1.0"),
                    source="manual",
                    block_off_utc=_utc(10, 0),
                    block_on_utc=_utc(11, 0),
                    pic_user_id=uid,
                    pic_name="Test Pilot",
                )
                db.session.add(entry)
                db.session.commit()
                entry_id = entry.id

            with client.session_transaction() as sess:
                sess["pilot_gps_import"] = {
                    "user_id": uid,
                    "files": [
                        {
                            "tmp_path": tmp_path,
                            "original_filename": "flight.gpx",
                            "format": "gpx",
                            "classification": "flight",
                            "trkpt_count": 6,
                            "hint_dep": None,
                            "hint_arr": None,
                            "device_id": None,
                        }
                    ],
                    "skipped_empty": 0,
                }

            resp = client.get("/pilot/gps-import/review")
            assert resp.status_code == 200
            # Session should have segments with matched_flight_id set
            with client.session_transaction() as sess:
                segs = _session_segments(sess, "pilot_gps_import")
                assert len(segs) > 0
                assert segs[0].get("matched_flight_id") == entry_id
        finally:
            os.unlink(tmp_path)

    def test_match_via_second_crew_user_id(self, client, app):
        """A Flight where the pilot occupies the second_crew_user_id slot
        (e.g. a student on a dual flight) is also returned as a match."""
        import decimal

        uid, _tenant_id, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)

        gpx = _gpx_bytes(speeds_ms=[0.0, 20.0, 20.0, 20.0, 20.0, 0.0])
        with tempfile.NamedTemporaryFile(suffix=".gpx", delete=False) as tf:
            tf.write(gpx)
            tmp_path = tf.name

        try:
            with app.app_context():
                entry = Flight(
                    aircraft_id=ac_id,
                    date=datetime(2024, 6, 1).date(),
                    departure_icao="EBNM",
                    arrival_icao="EBAW",
                    flight_time=decimal.Decimal("1.0"),
                    source="manual",
                    block_off_utc=_utc(10, 5),
                    block_on_utc=_utc(10, 55),
                    pic_name="Instructor",
                    second_crew_user_id=uid,
                    second_crew_name="Test Pilot",
                    second_crew_role="student",
                )
                db.session.add(entry)
                db.session.commit()
                entry_id = entry.id

            with client.session_transaction() as sess:
                sess["pilot_gps_import"] = {
                    "user_id": uid,
                    "files": [
                        {
                            "tmp_path": tmp_path,
                            "original_filename": "flight.gpx",
                            "format": "gpx",
                            "classification": "flight",
                            "trkpt_count": 6,
                            "hint_dep": None,
                            "hint_arr": None,
                            "device_id": None,
                        }
                    ],
                    "skipped_empty": 0,
                }
            resp = client.get("/pilot/gps-import/review")
            assert resp.status_code == 200
            with client.session_transaction() as sess:
                segs = _session_segments(sess, "pilot_gps_import")
                assert any(s.get("matched_flight_id") == entry_id for s in segs)
        finally:
            os.unlink(tmp_path)


# ── Confirm-one route ──────────────────────────────────────────────────────────


class TestPilotGpsConfirmOne:
    def test_no_session_redirects_to_upload(self, client, app):
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        resp = client.post(
            "/pilot/gps-import/confirm-one",
            data={"seg_idx": "0"},
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert "pilot/gps-import" in resp.headers["Location"]
        assert "review" not in resp.headers["Location"]

    def test_empty_segments_redirects_to_upload(self, client, app):
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        with client.session_transaction() as sess:
            sess["pilot_gps_import"] = {
                "user_id": uid,
                "files": [],
                "segments": [],
                "skipped_empty": 0,
            }
        resp = client.post(
            "/pilot/gps-import/confirm-one",
            data={"seg_idx": "0"},
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert "review" not in resp.headers["Location"]

    def test_invalid_seg_idx_redirects_to_review(self, client, app):
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        _set_upload_session(client, uid)
        resp = client.post(
            "/pilot/gps-import/confirm-one",
            data={"seg_idx": "99"},
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert "review" in resp.headers["Location"]

    def test_non_numeric_seg_idx_redirects_to_review(self, client, app):
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        _set_upload_session(client, uid)
        resp = client.post(
            "/pilot/gps-import/confirm-one",
            data={"seg_idx": "abc"},
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert "review" in resp.headers["Location"]

    def test_already_confirmed_segment_redirects(self, client, app):
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        # Two-segment session with seg 0 already confirmed
        with client.session_transaction() as sess:
            sess["pilot_gps_import"] = {
                "user_id": uid,
                "files": [],
                "segments": [_seg_dict(0), _seg_dict(1)],
                "confirmed_segments": {"0": 42},
                "skipped_empty": 0,
            }
        resp = client.post(
            "/pilot/gps-import/confirm-one",
            data={"seg_idx": "0"},
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert "review" in resp.headers["Location"]

    def test_skip_partial_marks_skipped_redirects_to_review(self, client, app):
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        _set_upload_session(client, uid, segments=[_seg_dict(0), _seg_dict(1)])
        resp = client.post(
            "/pilot/gps-import/confirm-one",
            data={"seg_idx": "0", "skip": "1"},
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert "review" in resp.headers["Location"]
        with client.session_transaction() as sess:
            assert sess["pilot_gps_import"]["confirmed_segments"]["0"] == "skip"

    def test_skip_all_clears_session_redirects_to_logbook(self, client, app):
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        _set_upload_session(client, uid, segments=[_seg_dict(0)])
        resp = client.post(
            "/pilot/gps-import/confirm-one",
            data={"seg_idx": "0", "skip": "1"},
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert "logbook" in resp.headers["Location"]
        with client.session_transaction() as sess:
            assert "pilot_gps_import" not in sess

    def test_skip_last_with_prior_import_flashes_success(self, client, app):
        """Skipping the last segment when others were imported flashes success (lines 1337, 1356)."""
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        with client.session_transaction() as sess:
            sess["pilot_gps_import"] = {
                "user_id": uid,
                "files": [],
                "segments": [_seg_dict(0), _seg_dict(1)],
                "confirmed_segments": {"0": 42},
                "skipped_empty": 0,
            }
        resp = client.post(
            "/pilot/gps-import/confirm-one",
            data={"seg_idx": "1", "skip": "1", "pilot_role": "pic"},
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert "logbook" in resp.headers["Location"]
        with client.session_transaction() as sess:
            assert "pilot_gps_import" not in sess

    def test_confirm_creates_flight_pic(self, client, app):
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        _set_upload_session(client, uid)
        resp = client.post(
            "/pilot/gps-import/confirm-one",
            data={
                "seg_idx": "0",
                "pilot_role": "pic",
                "resolution": "other_aircraft",
                "other_reg": "OO-TEST",
                "other_make_model": "Cessna 172",
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            flight = Flight.query.filter_by(pic_user_id=uid).first()
            assert flight is not None
            assert flight.function_pic is not None
            assert flight.function_dual is None
            assert flight.other_aircraft_registration == "OO-TEST"

    def test_confirm_other_aircraft_stores_remarks(self, client, app):
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        _set_upload_session(client, uid)
        resp = client.post(
            "/pilot/gps-import/confirm-one",
            data={
                "seg_idx": "0",
                "pilot_role": "pic",
                "resolution": "other_aircraft",
                "other_reg": "OO-TEST",
                "other_make_model": "Cessna 172",
                "remarks": "Local sightseeing flight",
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            flight = Flight.query.filter_by(pic_user_id=uid).first()
            assert flight is not None
            assert flight.notes == "Local sightseeing flight"

    def test_confirm_creates_flight_dual(self, client, app):
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        _set_upload_session(client, uid)
        resp = client.post(
            "/pilot/gps-import/confirm-one",
            data={
                "seg_idx": "0",
                "pilot_role": "dual",
                "resolution": "other_aircraft",
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            flight = Flight.query.filter_by(second_crew_user_id=uid).first()
            assert flight is not None
            assert flight.function_dual is not None
            assert flight.function_pic is None

    def test_confirm_managed_aircraft_creates_single_flight_row(self, client, app):
        uid, _, ac_id = _make_user_and_aircraft(app)
        with app.app_context():
            aircraft = db.session.get(Aircraft, ac_id)
            aircraft.logbook_time_precision = "minute"
            db.session.commit()
        _login(client, uid)
        seg = _seg_dict()
        seg["block_on_utc"] = "2024-06-01T11:14:00+00:00"
        seg["flight_time_raw_h"] = 74 / 60
        seg["takeoff_utc"] = "2024-06-01T10:06:00+00:00"
        seg["landing_utc"] = "2024-06-01T10:51:00+00:00"
        _set_upload_session(client, uid, segments=[seg])
        resp = client.post(
            "/pilot/gps-import/confirm-one",
            data={
                "seg_idx": "0",
                "pilot_role": "pic",
                "resolution": "managed_aircraft",
                "aircraft_id": str(ac_id),
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            flights = Flight.query.filter_by(aircraft_id=ac_id).all()
            # Airframe side and pilot-log side are the same unified row —
            # no separate linked pilot-logbook entry to check for.
            assert len(flights) == 1
            assert flights[0].pic_user_id == uid
            # Block time on the engine side, airborne span on the airframe side.
            assert flights[0].engine_time == decimal.Decimal("1.2")
            assert flights[0].flight_time == decimal.Decimal("0.8")
            assert flights[0].takeoff_time == time(10, 6)
            assert flights[0].single_pilot_se == decimal.Decimal("1.2")

    def test_confirm_managed_aircraft_rejects_cross_tenant_aircraft_id(
        self, client, app
    ):
        """A pilot cannot create a Flight on another tenant's aircraft (N-26)."""
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)

        with app.app_context():
            other_tenant = Tenant(name="Other Tenant Hangar")
            db.session.add(other_tenant)
            db.session.flush()
            other_ac = Aircraft(
                tenant_id=other_tenant.id,
                registration="OO-OTHER",
                make="Cessna",
                model="172",
            )
            db.session.add(other_ac)
            db.session.commit()
            other_ac_id = other_ac.id

        _set_upload_session(client, uid)
        resp = client.post(
            "/pilot/gps-import/confirm-one",
            data={
                "seg_idx": "0",
                "pilot_role": "pic",
                "resolution": "managed_aircraft",
                "aircraft_id": str(other_ac_id),
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            assert Flight.query.filter_by(aircraft_id=other_ac_id).count() == 0
            # Falls through to the external-aircraft branch: standalone
            # pilot-only row (aircraft_id NULL).
            flight = Flight.query.filter_by(pic_user_id=uid).first()
            assert flight is not None
            assert flight.aircraft_id is None

    def test_confirm_matched_flight_links_track_to_existing_entry(self, client, app):
        import decimal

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
                block_off_utc=_utc(10, 0),
                block_on_utc=_utc(11, 0),
            )
            db.session.add(entry)
            db.session.commit()
            entry_id = entry.id

        _set_upload_session(
            client, uid, segments=[_seg_dict(0, matched_flight_id=entry_id)]
        )
        resp = client.post(
            "/pilot/gps-import/confirm-one",
            data={
                "seg_idx": "0",
                "pilot_role": "pic",
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            updated = db.session.get(Flight, entry_id)
            assert updated.gps_track_id is not None

    def test_confirm_matched_flight_replaces_track_and_updates_row_in_place(
        self, client, app
    ):
        """Re-confirming a matched flight (e.g. re-uploading the same GPS
        file) must replace the track's data in place — no orphan GpsTrack
        left behind — and update the existing
        Flight row in place, not create a second one — there's only one
        unified row per real-world flight, so "not duplicating the pilot's
        own entry" and "not duplicating the flight" are the same guarantee
        now."""
        import decimal

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)

        with app.app_context():
            old_track = GpsTrack(
                block_off_utc=_utc(9, 55),
                block_on_utc=_utc(10, 55),
                departure_icao="EBNM",
                arrival_icao="EBAW",
            )
            db.session.add(old_track)
            db.session.flush()
            entry = Flight(
                aircraft_id=ac_id,
                date=datetime(2024, 6, 1).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("1.0"),
                source="gps_import",
                block_off_utc=_utc(9, 55),
                block_on_utc=_utc(10, 55),
                gps_track_id=old_track.id,
                pic_user_id=uid,
                pic_name="Test Pilot",
                single_pilot_se=decimal.Decimal("1.0"),
            )
            db.session.add(entry)
            db.session.commit()
            entry_id = entry.id
            old_track_id = old_track.id

        _set_upload_session(
            client, uid, segments=[_seg_dict(0, matched_flight_id=entry_id)]
        )
        resp = client.post(
            "/pilot/gps-import/confirm-one",
            data={"seg_idx": "0", "pilot_role": "pic"},
            follow_redirects=True,
        )
        assert resp.status_code == 200

        with app.app_context():
            # Still exactly one row for this pilot — not duplicated.
            assert Flight.query.filter_by(pic_user_id=uid).count() == 1
            updated = db.session.get(Flight, entry_id)
            assert updated is not None  # updated in place, not replaced
            # The same track row, its data replaced — none left orphaned.
            assert GpsTrack.query.count() == 1
            assert updated.gps_track_id == old_track_id

    def test_confirm_matched_flight_preserves_other_crew_slot(self, client, app):
        """Confirming a matched flight where the current pilot occupies the
        second-crew slot must link the GPS track (a single field on the
        shared row) without disturbing the other crew member's identity —
        the old two-table design needed to propagate the track link to a
        second PilotLogbookEntry row; the unified row makes that automatic."""
        import decimal

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)

        with app.app_context():
            other_user = User(
                email="renter@pgps.example.com",
                password_hash=_pw_hash.hash("pw"),
                is_active=True,
            )
            db.session.add(other_user)
            db.session.flush()
            other_uid = other_user.id

            entry = Flight(
                aircraft_id=ac_id,
                date=datetime(2024, 6, 1).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("1.0"),
                source="manual",
                block_off_utc=_utc(10, 0),
                block_on_utc=_utc(11, 0),
                pic_user_id=other_uid,
                pic_name="Other Pilot",
                second_crew_user_id=uid,
                second_crew_name="Test Pilot",
                second_crew_role="student",
            )
            db.session.add(entry)
            db.session.commit()
            entry_id = entry.id

        _set_upload_session(
            client, uid, segments=[_seg_dict(0, matched_flight_id=entry_id)]
        )
        resp = client.post(
            "/pilot/gps-import/confirm-one",
            data={
                "seg_idx": "0",
                "pilot_role": "dual",
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            updated = db.session.get(Flight, entry_id)
            assert updated.gps_track_id is not None
            # Other crew member's identity untouched by this confirmation.
            assert updated.pic_user_id == other_uid

    def test_confirm_stale_matched_flight_id_falls_through_to_external(
        self, client, app
    ):
        """If matched_flight_id no longer exists in DB, treat segment as unmatched."""
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        _set_upload_session(
            client, uid, segments=[_seg_dict(0, matched_flight_id=99999)]
        )
        resp = client.post(
            "/pilot/gps-import/confirm-one",
            data={
                "seg_idx": "0",
                "pilot_role": "pic",
                "resolution": "other_aircraft",
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            flight = Flight.query.filter_by(pic_user_id=uid).first()
            assert flight is not None

    def test_confirm_external_aircraft_with_geojson_saves_gps_track(self, client, app):
        """External aircraft resolution with real geojson writes a GpsTrack (lines 1458-1468)."""
        import json
        import tempfile

        from models import GpsTrack  # pyright: ignore[reportMissingImports]

        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)

        geojson_data = {"type": "LineString", "coordinates": [[4.0, 51.0], [4.1, 51.1]]}
        with tempfile.NamedTemporaryFile(
            suffix=".json", mode="w", delete=False, encoding="utf-8"
        ) as tf:
            json.dump(geojson_data, tf)
            geojson_path = tf.name

        try:
            seg = _seg_dict()
            seg["geojson_path"] = geojson_path

            with client.session_transaction() as sess:
                sess["pilot_gps_import"] = {
                    "user_id": uid,
                    "files": [],
                    "segments": [seg],
                    "skipped_empty": 0,
                }

            resp = client.post(
                "/pilot/gps-import/confirm-one",
                data={
                    "seg_idx": "0",
                    "pilot_role": "pic",
                    "resolution": "other_aircraft",
                    "other_reg": "OO-EXT",
                    "other_make_model": "Cessna 172",
                },
                follow_redirects=False,
            )
            assert resp.status_code == 302
            with app.app_context():
                track = GpsTrack.query.order_by(GpsTrack.id.desc()).first()
                assert track is not None
                assert track.geojson is not None
        finally:
            with contextlib.suppress(
                FileNotFoundError
            ):  # _gps_cleanup may have already deleted it
                os.unlink(geojson_path)

    def test_confirm_partial_redirects_to_review(self, client, app):
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        _set_upload_session(client, uid, segments=[_seg_dict(0), _seg_dict(1)])
        resp = client.post(
            "/pilot/gps-import/confirm-one",
            data={
                "seg_idx": "0",
                "pilot_role": "pic",
                "resolution": "other_aircraft",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert "review" in resp.headers["Location"]

    def test_confirm_all_handled_clears_session_and_redirects_to_logbook(
        self, client, app
    ):
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        _set_upload_session(client, uid, segments=[_seg_dict(0)])
        resp = client.post(
            "/pilot/gps-import/confirm-one",
            data={
                "seg_idx": "0",
                "pilot_role": "pic",
                "resolution": "other_aircraft",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert "logbook" in resp.headers["Location"]
        with client.session_transaction() as sess:
            assert "pilot_gps_import" not in sess

    def test_invalid_pilot_role_normalised_to_pic(self, client, app):
        uid, _, _ = _make_user_and_aircraft(app)
        _login(client, uid)
        _set_upload_session(client, uid)
        resp = client.post(
            "/pilot/gps-import/confirm-one",
            data={
                "seg_idx": "0",
                "pilot_role": "INVALID",
                "resolution": "other_aircraft",
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        with app.app_context():
            flight = Flight.query.filter_by(pic_user_id=uid).first()
            assert flight is not None
            assert flight.function_pic is not None


# ── _pilot_seg_match_dict unit tests ─────────────────────────────────────────


class TestPilotSegMatchDict:
    def test_no_matches_returns_empty_dict(self, app):
        from pilots.routes import (
            _pilot_seg_match_dict,  # pyright: ignore[reportMissingImports]
        )

        result = _pilot_seg_match_dict([])
        assert result["matched_flight_id"] is None
        assert result["matched_ambiguous"] is False
        assert result["matched_candidates"] == []

    def test_single_match_not_ambiguous(self, app):
        import decimal

        from pilots.routes import (
            _pilot_seg_match_dict,  # pyright: ignore[reportMissingImports]
        )

        _uid, _, ac_id = _make_user_and_aircraft(app)
        with app.app_context():
            fe = Flight(
                aircraft_id=ac_id,
                date=datetime(2024, 6, 1).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("1.0"),
                source="manual",
            )
            db.session.add(fe)
            db.session.commit()
            result = _pilot_seg_match_dict([fe])
        assert result["matched_flight_id"] == fe.id
        assert result["matched_ambiguous"] is False
        assert len(result["matched_candidates"]) == 1

    def test_multiple_matches_sets_ambiguous(self, app):
        import decimal

        from pilots.routes import (
            _pilot_seg_match_dict,  # pyright: ignore[reportMissingImports]
        )

        _uid, _, ac_id = _make_user_and_aircraft(app)
        with app.app_context():
            entries = []
            for i in range(2):
                fe = Flight(
                    aircraft_id=ac_id,
                    date=datetime(2024, 6, 1).date(),
                    departure_icao="EBNM",
                    arrival_icao="EBAW",
                    flight_time=decimal.Decimal("1.0"),
                    source="manual",
                )
                db.session.add(fe)
                entries.append(fe)
            db.session.commit()
            result = _pilot_seg_match_dict(entries)
        assert result["matched_ambiguous"] is True
        assert len(result["matched_candidates"]) == 2


# ── Fuzzy match fallback (Step 2 follow-up) ─────────────────────────────────
# A flight logged manually or imported from a personal-logbook CSV never has
# block_off_utc/block_on_utc set, so _pilot_match_segment's exact overlap
# check can never find it. _pilot_fuzzy_match_segment is the fallback —
# reuses pilots.logbook_import._score_candidate (the same near-match scorer
# the CSV-import review already uses) rather than a second implementation.


class TestPilotFuzzyMatchSegment:
    def test_finds_csv_imported_flight_with_no_block_data(self, app):
        import decimal

        from pilots.routes import (
            _pilot_fuzzy_match_segment,  # pyright: ignore[reportMissingImports]
        )

        uid, _, ac_id = _make_user_and_aircraft(app)
        with app.app_context():
            imported = Flight(
                aircraft_id=ac_id,
                date=datetime(2024, 6, 1).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                single_pilot_se=decimal.Decimal("1.0"),
                pic_user_id=uid,
                source="logbook_import",
            )
            db.session.add(imported)
            db.session.commit()
            imported_id = imported.id

            seg = _seg_dict(0)
            matches = _pilot_fuzzy_match_segment(uid, seg, _utc(10, 0), _utc(11, 0))
        assert [fe.id for fe in matches] == [imported_id]

    def test_excludes_flight_with_real_gps_block_data(self, app):
        """A flight that already has its own GPS track is a different real
        flight, not the one the exact-overlap check just ruled out — must
        not show up as a fuzzy candidate too."""
        import decimal

        from pilots.routes import (
            _pilot_fuzzy_match_segment,  # pyright: ignore[reportMissingImports]
        )

        uid, _, ac_id = _make_user_and_aircraft(app)
        with app.app_context():
            already_tracked = Flight(
                aircraft_id=ac_id,
                date=datetime(2024, 6, 1).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                single_pilot_se=decimal.Decimal("1.0"),
                pic_user_id=uid,
                block_off_utc=_utc(6, 0),
                block_on_utc=_utc(7, 0),
            )
            db.session.add(already_tracked)
            db.session.commit()

            seg = _seg_dict(0)
            matches = _pilot_fuzzy_match_segment(uid, seg, _utc(10, 0), _utc(11, 0))
        assert matches == []

    def test_below_threshold_returns_empty(self, app):
        import decimal

        from pilots.routes import (
            _pilot_fuzzy_match_segment,  # pyright: ignore[reportMissingImports]
        )

        uid, _, ac_id = _make_user_and_aircraft(app)
        with app.app_context():
            unrelated = Flight(
                aircraft_id=ac_id,
                date=datetime(2024, 6, 1).date(),
                departure_icao="EBLG",
                arrival_icao="EBCI",
                single_pilot_se=decimal.Decimal("3.5"),
                pic_user_id=uid,
            )
            db.session.add(unrelated)
            db.session.commit()

            seg = _seg_dict(0)
            matches = _pilot_fuzzy_match_segment(uid, seg, _utc(10, 0), _utc(11, 0))
        assert matches == []


class TestPilotSegMatchDictForceAmbiguous:
    def test_single_fuzzy_match_is_still_ambiguous(self, app):
        """Unlike an exact GPS-block overlap, a single fuzzy match is a
        guess and must not auto-apply — force_ambiguous keeps the picker
        (and its explicit "none of these" option) in front of the human."""
        import decimal

        from pilots.routes import (
            _pilot_seg_match_dict,  # pyright: ignore[reportMissingImports]
        )

        _uid, _, ac_id = _make_user_and_aircraft(app)
        with app.app_context():
            fe = Flight(
                aircraft_id=ac_id,
                date=datetime(2024, 6, 1).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("1.0"),
                source="logbook_import",
            )
            db.session.add(fe)
            db.session.commit()
            result = _pilot_seg_match_dict([fe], force_ambiguous=True)
        assert result["matched_ambiguous"] is True
        assert len(result["matched_candidates"]) == 1
        assert result["matched_flight_id"] == fe.id


class TestPilotConfirmMatchedFlightIdOverride:
    """Regression coverage: the "select the matching flight" picker
    rendered by pilots/gps_import_review.html submits a `matched_flight_id`
    radio value, but pilot_gps_import_confirm_one never read it — the
    human's choice was silently ignored in favour of whichever candidate
    happened to be scored/listed first. Fixed alongside the fuzzy-match
    fallback since the new "possible match" flow depends on it."""

    def test_form_selection_overrides_default_candidate(self, client, app):
        import decimal

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)

        with app.app_context():
            default_candidate = Flight(
                aircraft_id=ac_id,
                date=datetime(2024, 6, 1).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("1.0"),
            )
            other_candidate = Flight(
                aircraft_id=ac_id,
                date=datetime(2024, 6, 1).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("1.1"),
            )
            db.session.add_all([default_candidate, other_candidate])
            db.session.commit()
            default_id, other_id = default_candidate.id, other_candidate.id

        seg = _seg_dict(0, matched_flight_id=default_id)
        seg["matched_ambiguous"] = True
        seg["matched_candidates"] = [
            {
                "id": default_id,
                "str": "default",
                "aircraft_id": ac_id,
                "aircraft_reg": "OO-PIL",
                "has_existing_track": False,
            },
            {
                "id": other_id,
                "str": "other",
                "aircraft_id": ac_id,
                "aircraft_reg": "OO-PIL",
                "has_existing_track": False,
            },
        ]
        _set_upload_session(client, uid, segments=[seg])

        resp = client.post(
            "/pilot/gps-import/confirm-one",
            data={
                "seg_idx": "0",
                "pilot_role": "pic",
                "matched_flight_id": str(other_id),
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200

        with app.app_context():
            assert db.session.get(Flight, other_id).gps_track_id is not None
            assert db.session.get(Flight, default_id).gps_track_id is None

    def test_a_flight_that_was_not_offered_is_never_linked(self, client, app):
        """A posted id outside the offered candidates (here another
        organisation's flight) is ignored: no track, no crew seat on it."""
        import decimal

        uid, _, ac_id = _make_user_and_aircraft(app)
        _other_uid, _other_tid, other_ac_id = _make_user_and_aircraft(
            app, email="victim@example.com", reg="OO-VIC"
        )
        _login(client, uid)

        with app.app_context():
            offered = Flight(
                aircraft_id=ac_id,
                date=datetime(2024, 6, 1).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("1.0"),
            )
            victim = Flight(
                aircraft_id=other_ac_id,
                date=datetime(2024, 6, 1).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("1.0"),
            )
            db.session.add_all([offered, victim])
            db.session.commit()
            offered_id, victim_id = offered.id, victim.id

        seg = _seg_dict(0, matched_flight_id=offered_id)
        seg["matched_ambiguous"] = True
        seg["matched_candidates"] = [
            {
                "id": offered_id,
                "str": "offered",
                "aircraft_id": ac_id,
                "aircraft_reg": "OO-PIL",
                "has_existing_track": False,
            }
        ]
        _set_upload_session(client, uid, segments=[seg])

        client.post(
            "/pilot/gps-import/confirm-one",
            data={
                "seg_idx": "0",
                "pilot_role": "dual",
                "resolution": "other_aircraft",
                "matched_flight_id": str(victim_id),
            },
            follow_redirects=True,
        )

        with app.app_context():
            victim = db.session.get(Flight, victim_id)
            assert victim.gps_track_id is None
            assert uid not in (victim.pic_user_id, victim.second_crew_user_id)

    def test_none_of_these_creates_new_flight_instead(self, client, app):
        import decimal

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)

        with app.app_context():
            candidate = Flight(
                aircraft_id=ac_id,
                date=datetime(2024, 6, 1).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                flight_time=decimal.Decimal("1.0"),
            )
            db.session.add(candidate)
            db.session.commit()
            candidate_id = candidate.id

        seg = _seg_dict(0, matched_flight_id=candidate_id)
        seg["matched_ambiguous"] = True
        seg["matched_candidates"] = [
            {
                "id": candidate_id,
                "str": "candidate",
                "aircraft_id": ac_id,
                "aircraft_reg": "OO-PIL",
                "has_existing_track": False,
            }
        ]
        _set_upload_session(client, uid, segments=[seg])

        resp = client.post(
            "/pilot/gps-import/confirm-one",
            data={
                "seg_idx": "0",
                "pilot_role": "pic",
                "resolution": "other_aircraft",
                "matched_flight_id": "",
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200

        with app.app_context():
            assert db.session.get(Flight, candidate_id).gps_track_id is None
            new_flight = Flight.query.filter(Flight.id != candidate_id).first()
            assert new_flight is not None
            assert new_flight.pic_user_id == uid


class TestPilotFuzzyMatchEndToEnd:
    """Real upload → review → confirm round trip, proving the fuzzy
    fallback is actually wired into pilot_gps_import_review (not just unit
    tested in isolation)."""

    def test_review_surfaces_and_confirm_merges_csv_imported_flight(self, client, app):
        import decimal

        uid, _, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)

        with app.app_context():
            imported = Flight(
                aircraft_id=ac_id,
                date=datetime(2024, 6, 1).date(),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                single_pilot_se=decimal.Decimal("1.0"),
                pic_user_id=uid,
                pic_name="Test Pilot",
                source="logbook_import",
            )
            db.session.add(imported)
            db.session.commit()
            imported_id = imported.id

        gpx = _gpx_bytes(speeds_ms=[0.0, 20.0, 20.0, 20.0, 20.0, 0.0])
        with tempfile.NamedTemporaryFile(suffix=".gpx", delete=False) as tf:
            tf.write(gpx)
            tmp_path = tf.name
        try:
            with client.session_transaction() as sess:
                sess["pilot_gps_import"] = {
                    "user_id": uid,
                    "files": [
                        {
                            "tmp_path": tmp_path,
                            "original_filename": "flight.gpx",
                            "format": "gpx",
                            "classification": "flight",
                            "trkpt_count": 6,
                            "hint_dep": "EBNM",
                            "hint_arr": "EBAW",
                            "device_id": None,
                        }
                    ],
                    "skipped_empty": 0,
                }
            resp = client.get("/pilot/gps-import/review")
            assert resp.status_code == 200

            with client.session_transaction() as sess:
                segs = _session_segments(sess, "pilot_gps_import")
            # The only close candidate: a match, not a doubt.
            assert segs[0]["matched_ambiguous"] is False
            assert segs[0]["matched_flight_id"] == imported_id

            confirm = client.post(
                "/pilot/gps-import/confirm-one",
                data={
                    "seg_idx": "0",
                    "pilot_role": "pic",
                    "matched_flight_id": str(imported_id),
                },
                follow_redirects=True,
            )
            assert confirm.status_code == 200
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

        with app.app_context():
            assert Flight.query.filter_by(aircraft_id=ac_id).count() == 1
            fe = db.session.get(Flight, imported_id)
            assert fe.gps_track_id is not None
            assert fe.pic_name == "Test Pilot"


def test_many_files_stay_out_of_the_session_cookie(app, client):
    """Dozens of files (a season of camera tracks) made the import's state
    too big for the session cookie: the browser dropped it and the review
    page said the session had expired. The lists live in a server file."""
    import io

    from tests.test_gps_import import _session_state

    uid, _tid, _ac_id = _make_user_and_aircraft(app)
    _login(client, uid)
    files = [
        (io.BytesIO(_gpx_bytes()), f"a-rather-long-camera-track-name-{i:03d}.gpx")
        for i in range(40)
    ]
    client.post(
        "/pilot/gps-import",
        data={"gps_files": files, "mode": "agnostic"},
        content_type="multipart/form-data",
    )
    with client.session_transaction() as sess:
        assert "files" not in sess["pilot_gps_import"]
        assert len(_session_state(sess, "pilot_gps_import")["files"]) == 40
    assert client.get("/pilot/gps-import/review").status_code == 200


class TestPilotAcceptAll:
    """ "Accept all best matches" on the pilot review: matched segments are
    linked as they are — the crew and logged data of the flight kept —
    ground-only ones without a match skipped, unmatched ones left."""

    def _flight(self, app, ac_id, **kw):
        with app.app_context():
            f = Flight(
                aircraft_id=ac_id,
                date=date(2024, 6, 1),
                departure_icao="EBNM",
                arrival_icao="EBAW",
                landings_day=3,
                notes="As logged",
                **kw,
            )
            db.session.add(f)
            db.session.commit()
            return f.id

    def test_links_matches_keeps_the_crew_leaves_the_rest(self, client, app):
        uid, _tid, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        # Flown as second crew: "PIC" selected must not move the user.
        mine = self._flight(app, ac_id, second_crew_user_id=uid, pic_name="Instructor")
        ground = dict(_seg_dict(1), is_ground_only=True)
        unmatched = _seg_dict(2)
        with client.session_transaction() as sess:
            sess["pilot_gps_import"] = {
                "user_id": uid,
                "files": [],
                "segments": [_seg_dict(0, matched_flight_id=mine), ground, unmatched],
                "skipped_empty": 0,
                "analysed": True,
            }
        page = client.get("/pilot/gps-import/review").data.decode()
        assert page.count("Accept all best matches") == 2
        assert page.count("/pilot/gps-import/confirm-all") == 2
        resp = client.post("/pilot/gps-import/confirm-all", data={"pilot_role": "pic"})
        assert resp.headers["Location"].endswith("/pilot/gps-import/review")
        with app.app_context():
            f = db.session.get(Flight, mine)
            assert f.gps_track_id is not None
            assert f.pic_user_id is None and f.second_crew_user_id == uid
            assert (f.landings_day, f.notes) == (3, "As logged")
        with client.session_transaction() as sess:
            confirmed = sess["pilot_gps_import"]["confirmed_segments"]
        assert (
            confirmed["0"] == mine and confirmed["1"] == "skip" and "2" not in confirmed
        )

        # Again: what's done stays done, the unmatched one still waits.
        resp = client.post("/pilot/gps-import/confirm-all", data={"pilot_role": "pic"})
        assert resp.headers["Location"].endswith("/pilot/gps-import/review")

        # Skipping the last one finishes the import.
        resp = client.post(
            "/pilot/gps-import/confirm-one", data={"seg_idx": "2", "skip": "1"}
        )
        assert "/pilot/logbook" in resp.headers["Location"]

    def test_all_matched_finishes_and_free_seat_gets_the_role(self, client, app):
        uid, _tid, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        free = self._flight(app, ac_id)  # in the aircraft log, nobody named
        with client.session_transaction() as sess:
            sess["pilot_gps_import"] = {
                "user_id": uid,
                "files": [],
                "segments": [_seg_dict(0, matched_flight_id=free)],
                "skipped_empty": 0,
            }
        resp = client.post(
            "/pilot/gps-import/confirm-all", data={"pilot_role": "bogus"}
        )
        assert "/pilot/logbook" in resp.headers["Location"]
        with app.app_context():
            assert db.session.get(Flight, free).pic_user_id == uid

    def test_session_expired(self, client, app):
        uid, _tid, _ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        resp = client.post("/pilot/gps-import/confirm-all")
        assert "/pilot/gps-import" in resp.headers["Location"]
        assert "review" not in resp.headers["Location"]


def test_int_or_none():
    from pilots.routes import _int_or_none

    assert (_int_or_none("12"), _int_or_none(""), _int_or_none("x")) == (12, None, None)


def test_candidate_registration_of_a_flight_on_another_aircraft(app):
    """A matched flight on an aircraft not managed here shows the
    registration recorded with it — not "?" — and none at all when no
    registration was recorded."""
    from aircraft.routes import _gps_candidate_dict

    with app.app_context():
        other = Flight(date=date(2025, 11, 23), other_aircraft_registration="OO-ABC")
        unknown = Flight(date=date(2025, 11, 23))
        db.session.add_all([other, unknown])
        db.session.flush()
        assert _gps_candidate_dict(other)["aircraft_reg"] == "OO-ABC"
        assert _gps_candidate_dict(unknown)["aircraft_reg"] == ""


def test_review_message_without_a_registration(client, app):
    uid, _tid, _ac_id = _make_user_and_aircraft(app)
    _login(client, uid)
    with app.app_context():
        f = Flight(date=date(2024, 6, 1), pic_user_id=uid, departure_icao="EBNM")
        db.session.add(f)
        db.session.commit()
        fid = f.id
    seg = dict(
        _seg_dict(0, matched_flight_id=fid),
        matched_flight_str=f"#{fid} — 2024-06-01 EBNM → EBNM",
        matched_aircraft_reg="",
    )
    with client.session_transaction() as sess:
        sess["pilot_gps_import"] = {
            "user_id": uid,
            "files": [],
            "segments": [seg, _seg_dict(1)],
            "skipped_empty": 0,
            "analysed": True,
        }
    page = client.get("/pilot/gps-import/review").data.decode()
    assert "2024-06-01 EBNM → EBNM — GPS track will be linked." in page
    assert "(?)" not in page
