"""Regional camera plans for aircraft and pilot track histories."""

from io import BytesIO
from math import isclose
from unittest.mock import patch

from PIL import Image
from services import track_camera
from services.upload_layout import TRACKS_GIF_CACHE_DIRNAME
from utils import _build_gif_projection, _ensure_tiles, generate_tracks_gif

BELGIUM = (4.15, 50.7, 4.65, 51.05)
BELGIUM_LOCAL = (4.2, 50.76, 4.35, 50.85)
ITALY = (15.3, 39.4, 16.2, 39.75)
ITALY_LOCAL = (15.65, 39.5, 15.8, 39.6)
MOROCCO = (-8.1, 31.6, -7.4, 32.05)


def _row(bounds: track_camera.Bounds) -> dict:
    west, south, east, north = bounds
    return {
        "geojson": {
            "type": "Feature",
            "geometry": {
                "type": "LineString",
                "coordinates": [[west, south], [east, north]],
            },
        }
    }


def test_camera_returns_to_belgium_after_italy_and_morocco():
    plan = track_camera.camera_plan(
        [BELGIUM, BELGIUM_LOCAL, ITALY, ITALY_LOCAL, MOROCCO, None, BELGIUM_LOCAL]
    )
    assert plan[0].view == plan[1].view == plan[-1].view
    assert plan[2].view == plan[3].view
    assert plan[3].view[0] > 14 and plan[4].view[2] < -6
    assert [index for index, frame in enumerate(plan) if frame.excursion] == [2, 4, 6]
    assert track_camera.kept_frames(plan, 4) == [0, 2, 4, 6]
    assert track_camera.kept_frames(plan, 3) == [0, 2, 6]
    assert track_camera.kept_frames(plan, 1) == [6]
    assert len(track_camera.kept_frames(plan, 5)) == 5
    assert track_camera.regional_pauses(plan, [0, 1, 2, 3, 4, 6]) == {
        1: 1200,
        3: 1200,
        4: 1200,
    }


def test_camera_settles_after_a_long_flight_in_the_same_region():
    transit = (2.0, 49.5, 6.5, 52.3)
    local = BELGIUM_LOCAL
    frames = track_camera.camera_plan([transit, local, local, local, local])
    spans = []
    for frame in frames:
        west, south, east, north = frame.view
        assert west <= local[0] <= local[2] <= east
        assert south <= local[1] <= local[3] <= north
        spans.append(east - west)
    assert spans[0] > spans[1] > spans[2] == spans[3] == spans[4]
    assert spans[-1] < 1.7


def test_modest_route_expansion_keeps_the_camera_centred():
    nearby = (3.7, 50.75, 5.15, 51.0)
    farther = (5.55, 51.2, 6.1, 51.45)
    initial, expanded, moved = track_camera.camera_plan([BELGIUM, nearby, farther])
    assert initial.view is not None and expanded.view is not None
    assert moved.view is not None and not moved.excursion
    assert isclose(
        initial.view[0] + initial.view[2], expanded.view[0] + expanded.view[2]
    )
    assert isclose(
        initial.view[1] + initial.view[3], expanded.view[1] + expanded.view[3]
    )
    assert expanded.view[2] > initial.view[2]
    assert moved.view[0] + moved.view[2] > expanded.view[0] + expanded.view[2]


def test_close_views_show_twice_the_extent_without_widening_regional_views():
    regional = (2.0, 49.5, 6.5, 52.3)
    east_west = (2.0, 50.75, 4.0, 50.8)
    with patch.object(track_camera, "_MIN_VIEW_KM", 45):
        previous_local = track_camera.camera_plan([BELGIUM_LOCAL])[0].view
        previous_regional = track_camera.camera_plan([regional])[0].view
        previous_east_west = track_camera.camera_plan([east_west])[0].view
    local = track_camera.camera_plan([BELGIUM_LOCAL])[0].view
    regional_view = track_camera.camera_plan([regional])[0].view
    assert local is not None and previous_local is not None
    assert isclose(local[2] - local[0], 2 * (previous_local[2] - previous_local[0]))
    assert isclose(local[3] - local[1], 2 * (previous_local[3] - previous_local[1]))
    assert regional_view == previous_regional
    assert track_camera.camera_plan([east_west])[0].view == previous_east_west


def test_projection_requires_two_points():
    assert _build_gif_projection([(4.15, 50.7)]) is None


def test_camera_cache_reuses_the_unchanged_prefix(app, tmp_path, monkeypatch):
    monkeypatch.setitem(app.config, "UPLOAD_FOLDER", str(tmp_path))
    rows = [_row(box) for box in (BELGIUM, ITALY, MOROCCO)]
    with (
        app.app_context(),
        patch.object(
            track_camera, "_regional_view", wraps=track_camera._regional_view
        ) as calculate,
    ):
        owner = "pilot-42"
        first = track_camera.camera_for_rows(rows, owner)
        assert calculate.call_count == 3
        path = next((tmp_path / TRACKS_GIF_CACHE_DIRNAME / owner).glob("camera-*.json"))
        calculate.reset_mock()
        playback = track_camera.camera_playback(rows, owner)
        assert playback["views"] == [frame.view for frame in first]
        assert playback["pauses"] == {"0": 1200, "1": 1200}
        calculate.assert_not_called()

        appended = [*rows, _row(BELGIUM_LOCAL)]
        updated = track_camera.camera_for_rows(appended, owner)
        assert updated[:3] == first
        assert calculate.call_count == 1

        backfill = [rows[0], _row(BELGIUM_LOCAL), *appended[1:]]
        calculate.reset_mock()
        assert track_camera.camera_for_rows(backfill, owner)[0] == first[0]
        assert calculate.call_count == 4

        calculate.reset_mock()
        assert (
            track_camera.camera_for_rows(backfill, owner, refresh=True)[0] == first[0]
        )
        assert calculate.call_count == 5

        path.write_text('[[["inf",0,1,2],null,false]]')
        assert track_camera.camera_for_rows(rows, owner) == first

        missing_track = [*rows, {"geojson": None}]
        assert track_camera.camera_for_rows(missing_track, owner)[-1].view is None
        calculate.reset_mock()
        assert track_camera.camera_playback(missing_track, owner)["views"][-1] is None
        calculate.assert_not_called()


def test_gif_uses_regional_frames_and_finishes_with_every_track(app):
    rows = [_row(box) for box in (BELGIUM, ITALY, MOROCCO, BELGIUM_LOCAL)]
    rendered_views = []

    def background(_project, west, east, south, north, width, height, **_kwargs):
        rendered_views.append((west, south, east, north))
        return Image.new("RGB", (width, height), "white")

    with (
        app.app_context(),
        patch("utils._canvas_tile_background", side_effect=background),
    ):
        gif = generate_tracks_gif(rows, canvas_w=240, canvas_h=160)

    # The renderer draws the final overview first to obtain its shared palette.
    overview, belgium, italy, morocco, back_home = rendered_views
    assert overview[0] < -8.1 and overview[2] > 16.2
    assert belgium == back_home
    assert italy[0] > 14 and morocco[2] < -6
    image = Image.open(BytesIO(gif))
    assert image.n_frames == 5
    durations = []
    for index in range(image.n_frames):
        image.seek(index)
        durations.append(image.info["duration"])
    assert durations == [1800, 1800, 1800, 600, 3000]


def test_gif_keeps_the_track_colours_and_outline_in_its_palette(app):
    rows = [_row(BELGIUM), _row(BELGIUM_LOCAL)]
    with app.app_context(), patch("utils._canvas_tile_background", return_value=None):
        gif = generate_tracks_gif(rows, canvas_w=300, canvas_h=240)
    with Image.open(BytesIO(gif)) as image:
        image.seek(1)
        colours = {colour for _, colour in image.convert("RGB").getcolors(256)}
    assert {(255, 253, 244), (174, 187, 203), (36, 39, 45)} <= colours


def test_history_tiles_preserve_openaip_transparency_at_twenty_percent():
    def png(image: Image.Image) -> bytes:
        out = BytesIO()
        image.save(out, format="PNG")
        return out.getvalue()

    base = Image.new("RGB", (2, 1), "black")
    overlay = Image.new("RGBA", (2, 1), (255, 255, 255, 255))
    overlay.putpixel((1, 0), (255, 255, 255, 128))
    cache: dict = {}
    with (
        patch("utils._tile_cache_dir", return_value=None),
        patch("utils._tone_down", side_effect=lambda image: image),
        patch("utils._fetch_tile_bytes", side_effect=[png(base), png(overlay)]),
    ):
        _ensure_tiles(8, [(1, 2)], "test-key", cache, openaip_opacity=0.2)
    tile = cache[("img", 8, 1, 2)]
    assert tile.getpixel((0, 0)) == (51, 51, 51)
    assert tile.getpixel((1, 0)) == (26, 26, 26)
