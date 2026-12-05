"""Maps of many flights: track overviews and the map tile cache.

- services.track_overview: a track's light line (simplified, capped,
  rounded, no altitude), stored with it and refreshed when it changes;
- utils: map tiles kept on disk between requests (fresh / stale / not
  writable), and left out when they can't be had;
- backups leave the tile cache out.
"""

import os
import time
import zipfile
from unittest.mock import patch

from models import GpsTrack, db  # pyright: ignore[reportMissingImports]
from services.track_overview import (  # pyright: ignore[reportMissingImports]
    MAX_POINTS,
    overview_bounds,
    overview_coords,
    overview_geojson,
)


def _feature(coords, kind="LineString"):
    return {"type": "Feature", "geometry": {"type": kind, "coordinates": coords}}


class TestOverview:
    def test_straight_line_keeps_its_ends_rounded_without_altitude(self):
        line = [[4.0 + i * 0.001, 51.0 + i * 0.001, 300.0] for i in range(50)]
        line[10] = [4.0123456789, 51.0101, 300.0]  # a real bend
        got = overview_coords(_feature(line))
        assert got[0] == [4.0, 51.0] and got[-1] == [4.049, 51.049]
        assert [4.01235, 51.0101] in got  # the bend, rounded to ~1 m
        assert len(got) <= 6 and all(len(p) == 2 for p in got)  # no altitude

    def test_long_wiggly_track_is_capped(self):
        # A zigzag keeps every point at the first tolerance, so twice the cap
        # forces the tolerance up (simplifying it costs O(n²): 2000 took 2.5 s).
        line = [
            [4.0 + i * 0.001, 51.0 + (0.01 if i % 2 else 0.0)]
            for i in range(2 * MAX_POINTS)
        ]
        assert 2 <= len(overview_coords(_feature(line))) <= MAX_POINTS

    def test_shapes_it_reads(self):
        multi = _feature(
            [[[4.0, 51.0], [4.1, 51.1]], [[4.2, 51.2]], None], "MultiLineString"
        )
        assert overview_coords(multi) == [[4.0, 51.0], [4.2, 51.2]]
        # A bare geometry, a loop back to the start (zero-length baseline).
        loop = {"type": "LineString", "coordinates": [[4, 51], [4.5, 51.5], [4, 51]]}
        assert overview_coords(loop) == [[4, 51], [4.5, 51.5], [4, 51]]
        for nothing in (
            None,
            "x",
            {"type": "Feature", "geometry": "x"},
            _feature([4, 51], "Point"),
            _feature([[4, 51], "junk", [5]]),
        ):
            assert overview_coords(nothing) is None

    def test_stored_and_refreshed_with_the_track(self, app):
        with app.app_context():
            track = GpsTrack(geojson=_feature([[4, 51], [5, 52]]))
            db.session.add(track)
            db.session.commit()
            assert track.overview == [[4, 51], [5, 52]]
            track.geojson = _feature([[6, 50], [7, 49]])
            db.session.commit()
            assert track.overview == [[6, 50], [7, 49]]
            track.source_filename = "x.gpx"  # not the line: kept as is
            db.session.commit()
            assert track.overview == [[6, 50], [7, 49]]

            assert overview_geojson(None) is None
            assert overview_geojson(track)["geometry"]["coordinates"] == [
                [6, 50],
                [7, 49],
            ]
            track.overview = None  # e.g. not saved since overviews exist
            assert overview_geojson(track)["type"] == "Feature"
            track.geojson = None
            assert overview_geojson(track) is None


class TestOverviewBounds:
    """The overview's box is stored with the track, so a map's camera plan
    doesn't walk every track's points on each page load."""

    def test_bounds_of_the_finite_points(self):
        assert overview_bounds([[4, 51], [6, 50], [5, 53]]) == [4.0, 50.0, 6.0, 53.0]
        assert overview_bounds([[4, 51], [float("nan"), 0], [5, 52]]) == [
            4.0,
            51.0,
            5.0,
            52.0,
        ]
        for nothing in (None, [], [[4, 51]], [[4, 51], [float("inf"), 2]]):
            assert overview_bounds(nothing) is None

    def test_stored_refreshed_and_carried_to_the_camera(self, app):
        from services.track_camera import (  # pyright: ignore[reportMissingImports]
            _row_bounds,
            track_bounds,
        )
        from utils import (  # pyright: ignore[reportMissingImports]
            _coords_from_geojson,
        )

        def walked(feature):
            return track_bounds(_coords_from_geojson(feature))

        with app.app_context():
            track = GpsTrack(geojson=_feature([[4, 51], [5, 52]]))
            db.session.add(track)
            db.session.commit()
            assert track.overview_bounds == [4, 51, 5, 52]
            track.geojson = _feature([[6, 50], [7, 49], [6.5, 48]])
            db.session.commit()
            assert track.overview_bounds == [6, 48, 7, 50]

            feature = overview_geojson(track)
            assert feature.bounds == walked(feature) == (6.0, 48.0, 7.0, 50.0)
            # The box stays out of the JSON sent to the browser.
            assert set(feature) == {"type", "geometry", "properties"}

            def boom(_geojson):
                raise AssertionError("points walked")

            assert _row_bounds({"geojson": feature}, boom) == feature.bounds
            assert _row_bounds({"geojson": None}, _coords_from_geojson) is None

            track.overview_bounds = None  # not saved since bounds exist
            assert overview_geojson(track).bounds == (6.0, 48.0, 7.0, 50.0)
            track.overview = None  # not saved since overviews exist
            assert overview_geojson(track).bounds == (6.0, 48.0, 7.0, 50.0)
            track.overview = [[4, 51], [float("nan"), 2]]
            assert overview_geojson(track).bounds is None

    def test_migration_fills_existing_tracks(self, app):
        import importlib.util
        from pathlib import Path

        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        from sqlalchemy import text

        path = next(Path("app/migrations/versions").glob("9ae538697bac_*.py"))
        spec = importlib.util.spec_from_file_location("overview_bounds_mig", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)  # type: ignore[union-attr]
        with app.app_context():
            track = GpsTrack(geojson=_feature([[4, 51], [5, 52]]))
            empty = GpsTrack(geojson=None)
            db.session.add_all([track, empty])
            db.session.commit()
            track_id, empty_id = track.id, empty.id
            db.session.close()
            for step in (module.downgrade, module.upgrade):
                with (
                    db.engine.begin() as conn,
                    Operations.context(MigrationContext.configure(conn)),
                ):
                    step()
            with db.engine.connect() as conn:
                rows = {
                    row[0]: row[1]
                    for row in conn.execute(
                        text("SELECT id, overview_bounds FROM gps_tracks")
                    )
                }
            assert rows[track_id] == "[4.0, 51.0, 5.0, 52.0]"
            assert rows[empty_id] in (None, "null")


class TestTileCache:
    def test_disk_cache_fresh_stale_and_unwritable(self, app, tmp_path):
        import utils

        calls = []

        class _Resp:
            def __init__(self, data):
                self.data = data

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def read(self):
                return self.data

        def fake_urlopen(req, timeout):
            calls.append(req.full_url)
            return _Resp(b"tile-%d" % len(calls))

        cache_dir = str(tmp_path)
        with patch("urllib.request.urlopen", fake_urlopen):
            first = utils._fetch_tile_bytes(
                "osm", 3, 1, 2, "https://t/3/1/2.png", cache_dir
            )
            again = utils._fetch_tile_bytes(
                "osm", 3, 1, 2, "https://t/3/1/2.png", cache_dir
            )
            assert first == again == b"tile-1" and len(calls) == 1
            path = os.path.join(cache_dir, "osm", "3", "1", "2.png")
            old = time.time() - utils._TILE_MAX_AGE_S["osm"] - 10
            os.utime(path, (old, old))
            assert (
                utils._fetch_tile_bytes(
                    "osm", 3, 1, 2, "https://t/3/1/2.png", cache_dir
                )
                == b"tile-2"
            )
            # Nowhere to keep it: still served.
            with patch("os.makedirs", side_effect=OSError("read-only")):
                assert (
                    utils._fetch_tile_bytes(
                        "osm", 4, 1, 2, "https://t/4/1/2.png", cache_dir
                    )
                    == b"tile-3"
                )
            assert (
                utils._fetch_tile_bytes("osm", 4, 1, 2, "https://t/4/1/2.png", None)
                == b"tile-4"
            )

    def test_cache_sweeps_expired_and_over_budget_tiles(self, tmp_path, monkeypatch):
        import os
        import time

        import utils

        now = time.time()

        def file(relative, age, size=1):
            path = tmp_path / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x" * size)
            os.utime(path, (now - age, now - age))
            return path

        current = file("osm/3/1/1.png", 1, 3)
        too_large = file("osm/3/1/2.png", 2, 4)
        beyond_count = file("osm/3/1/3.png", 3)
        expired = file("opi/3/1/1.png", 8 * 86400)
        stale_write = file("osm/3/1/4.png.123.part", 7200)
        active_write = file("osm/3/1/5.png.123.part", 5)
        other = file("osm/readme.txt", 86400)
        link = tmp_path / "osm" / "linked.png"
        link.symlink_to(other)
        monkeypatch.setattr(utils, "_TILE_CACHE_MAX_FILES", 2)
        monkeypatch.setattr(utils, "_TILE_CACHE_MAX_BYTES", 5)

        utils._prune_tile_cache(str(tmp_path), 0)
        assert all(path.exists() for path in (current, active_write, other, link))
        assert not any(
            path.exists() for path in (too_large, beyond_count, expired, stale_write)
        )
        assert not (tmp_path / "opi").exists()
        (tmp_path / "opi").symlink_to(tmp_path / "osm", target_is_directory=True)
        utils._prune_tile_cache(str(tmp_path), 1)
        assert current.exists()

    def test_cache_dir_only_inside_the_app(self, app):
        from concurrent.futures import ThreadPoolExecutor

        import utils

        # Checked in a fresh thread: Flask contexts do not carry over to it, so
        # an app context another test left pushed on this worker cannot leak in.
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(utils._tile_cache_dir).result() is None
        with app.app_context():
            assert utils._tile_cache_dir().endswith("tile_cache")

    def test_backup_leaves_the_tile_cache_out(self, app, tmp_path):
        from config.routes import (  # pyright: ignore[reportMissingImports]
            _add_uploads_to_zip,
        )

        up = tmp_path / "uploads"
        (up / "tile_cache" / "osm").mkdir(parents=True)
        (up / "tile_cache" / "osm" / "1.png").write_bytes(b"x")
        (up / "t").mkdir()
        (up / "t" / "doc.pdf").write_bytes(b"x")
        out = tmp_path / "b.zip"
        with zipfile.ZipFile(out, "w") as zf:
            _add_uploads_to_zip(zf, str(up))
        with zipfile.ZipFile(out) as zf:
            assert zf.namelist() == ["uploads/t/doc.pdf"]


def test_flights_in_the_order_they_were_flown():
    """Same-day flights by start time — GPS block-off, else logged departure
    (both UTC) — so an outbound flight is drawn before its return."""
    from datetime import UTC, date, datetime, time
    from types import SimpleNamespace

    from services.track_overview import (  # pyright: ignore[reportMissingImports]
        in_flight_order,
    )

    def f(fid, day, block_off=None, dep=None, takeoff=None):
        return SimpleNamespace(
            id=fid,
            date=day,
            block_off_utc=block_off,
            departure_time=dep,
            takeoff_time=takeoff,
        )

    d = date(2026, 6, 26)
    back = f(1, d, block_off=datetime(2026, 6, 26, 13, 34, tzinfo=UTC))
    out = f(2, d, block_off=datetime(2026, 6, 26, 6, 10))  # naive, as SQLite
    logged_only = f(3, d, dep=time(9, 0))
    takeoff_only = f(4, d, takeoff=time(15, 0))
    no_time = f(5, d)
    # A track whose GPS date is the day after its logged date (a logbook
    # date typo) stays on its logged day, after that day's flights.
    typo = f(6, date(2026, 6, 25), block_off=datetime(2026, 6, 26, 14, 8, tzinfo=UTC))
    earlier_day = f(7, date(2026, 6, 25), dep=time(16, 0))
    flights = [back, typo, takeoff_only, no_time, logged_only, out, earlier_day]
    assert [x.id for x in in_flight_order(flights)] == [7, 6, 5, 2, 3, 1, 4]
