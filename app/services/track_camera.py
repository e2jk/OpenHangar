"""A chronological camera plan shared by the web track animation and GIFs."""

from __future__ import annotations

import json
import math
import os
import tempfile
from collections.abc import Sequence
from contextlib import suppress
from itertools import pairwise
from typing import Any, NamedTuple

from services.upload_layout import TRACKS_GIF_CACHE_DIRNAME

Bounds = tuple[float, float, float, float]  # west, south, east, north
_PLAN_VERSION = 3
_RECENT_FLIGHTS = 8
_NEARBY_KM = 150
_BASE_VIEW_KM = 45
_MIN_VIEW_KM = 90
_KM_PER_DEGREE = 111.2
_REGIONAL_PAUSE_MS = 1200


_UNKNOWN: Any = object()


class CameraFrame(NamedTuple):
    track: Bounds | None
    view: Bounds | None
    excursion: bool


def track_bounds(points: Sequence[tuple[float, float]]) -> Bounds | None:
    if len(points) < 2:
        return None
    return (
        min(p[0] for p in points),
        min(p[1] for p in points),
        max(p[0] for p in points),
        max(p[1] for p in points),
    )


def _center(box: Bounds) -> tuple[float, float]:
    return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2


def _longitude_scale(latitude: float) -> float:
    return _KM_PER_DEGREE * max(0.087, math.cos(math.radians(latitude)))


def _span(box: Bounds) -> float:
    return max(
        (box[2] - box[0]) * _longitude_scale(_center(box)[1]),
        (box[3] - box[1]) * _KM_PER_DEGREE,
    )


def _distance(left: Bounds, right: Bounds) -> float:
    lon, lat = _center(left)
    other_lon, other_lat = _center(right)
    return math.hypot(
        (lon - other_lon) * _longitude_scale((lat + other_lat) / 2),
        (lat - other_lat) * _KM_PER_DEGREE,
    )


def _regional_view(track: Bounds, recent: Sequence[Bounds]) -> Bounds:
    size_limit = max(_NEARBY_KM, _span(track) * 1.5)
    nearby = [
        box
        for box in recent
        if _distance(track, box) <= _NEARBY_KM and _span(box) <= size_limit
    ]
    tracks = [track, *nearby]
    west = min(box[0] for box in tracks)
    south = min(box[1] for box in tracks)
    east = max(box[2] for box in tracks)
    north = max(box[3] for box in tracks)
    lon, lat = _center((west, south, east, north))
    lon_scale = _longitude_scale(lat)
    half_width = max((east - west) * 0.6, _BASE_VIEW_KM / (2 * lon_scale))
    half_height = max((north - south) * 0.6, _BASE_VIEW_KM / (2 * _KM_PER_DEGREE))
    # Enlarge close views on both axes. A regional route already spanning
    # enough ground keeps its previous view, even if its other axis is short.
    span_km = 2 * max(half_width * lon_scale, half_height * _KM_PER_DEGREE)
    zoom_out = max(1.0, _MIN_VIEW_KM / span_km)
    half_width *= zoom_out
    half_height *= zoom_out
    return lon - half_width, lat - half_height, lon + half_width, lat + half_height


def _stabilize_view(track: Bounds, previous: Bounds, desired: Bounds) -> Bounds:
    fits = (
        previous[0] <= track[0] <= track[2] <= previous[2]
        and previous[1] <= track[1] <= track[3] <= previous[3]
    )
    if fits and _span(previous) <= _span(desired) * 1.5:
        return previous

    # A modest change in scale often fits around the current centre.
    lon, lat = _center(previous)
    dx = max(lon - desired[0], desired[2] - lon)
    dy = max(lat - desired[1], desired[3] - lat)
    anchored = lon - dx, lat - dy, lon + dx, lat + dy
    if _span(anchored) <= _span(desired) * 1.3:
        desired = anchored
    if fits:
        # Both views contain this route. Closing part of the gap lets the
        # viewport settle over a few flights while keeping it visible.
        west, south, east, north = (
            old + (new - old) * 0.75 for old, new in zip(previous, desired, strict=True)
        )
        return west, south, east, north
    return desired


def camera_plan(
    tracks: Sequence[Bounds | None], previous: Sequence[CameraFrame] = ()
) -> list[CameraFrame]:
    """Reuse the unchanged prefix and plan from the first affected track onward."""
    frames = []
    for track, frame in zip(tracks, previous, strict=False):
        if track != frame.track:
            break
        frames.append(frame)
    recent = [frame.track for frame in frames if frame.track is not None][
        -_RECENT_FLIGHTS:
    ]
    last_view = next((frame.view for frame in reversed(frames) if frame.view), None)
    for track in tracks[len(frames) :]:
        if track is None:
            frames.append(CameraFrame(None, None, False))
            continue
        desired = _regional_view(track, recent)
        excursion = bool(recent and _distance(track, recent[-1]) > _NEARBY_KM)
        if last_view is not None and not excursion:
            desired = _stabilize_view(track, last_view, desired)
        frames.append(CameraFrame(track, desired, excursion))
        last_view = desired
        recent = (recent + [track])[-_RECENT_FLIGHTS:]
    return frames


def kept_frames(plan: Sequence[CameraFrame], limit: int) -> list[int]:
    """Sample long histories, giving geographic jumps priority over routine flights."""
    valid = [i for i, frame in enumerate(plan) if frame.view is not None]
    if len(valid) <= limit:
        return valid
    if limit <= 1:
        return valid[-1:]
    jumps = [i for i in valid[1:-1] if plan[i].excursion]
    room = limit - 2
    if len(jumps) > room:
        jumps = [jumps[i * len(jumps) // room] for i in range(room)]
    chosen = {valid[0], *jumps, valid[-1]}
    remaining = [i for i in valid if i not in chosen]
    room = limit - len(chosen)
    chosen.update(
        remaining[(i + 1) * len(remaining) // (room + 1)] for i in range(room)
    )
    return sorted(chosen)


def regional_pauses(
    plan: Sequence[CameraFrame], indices: Sequence[int]
) -> dict[int, int]:
    """Hold the end of a regional sequence before showing the next one."""
    return {
        current: _REGIONAL_PAUSE_MS
        for current, following in pairwise(indices)
        if plan[following].excursion
    }


def _decode_bounds(raw: Any) -> Bounds | None:
    if raw is None:
        return None
    west, south, east, north = (float(value) for value in raw)
    if not all(math.isfinite(value) for value in (west, south, east, north)):
        raise ValueError("Non-finite camera bounds")
    return west, south, east, north


def _row_bounds(row: dict[str, Any], coords: Any) -> Bounds | None:
    """A row's track box: the one its overview carries (stored with the
    track), else found by walking the line's points."""
    geojson = row.get("geojson")
    bounds: Bounds | None = getattr(geojson, "bounds", _UNKNOWN)
    if bounds is not _UNKNOWN:
        return bounds
    return track_bounds(coords(geojson))


def camera_for_rows(
    rows: list[dict[str, Any]], owner: str, *, refresh: bool = False
) -> list[CameraFrame]:
    """Keep one derived plan per authorized aircraft or pilot, across formats."""
    from flask import current_app
    from utils import _coords_from_geojson

    boxes = [_row_bounds(row, _coords_from_geojson) for row in rows]
    folder = os.path.join(
        current_app.config.get("UPLOAD_FOLDER", "/data/uploads"),
        TRACKS_GIF_CACHE_DIRNAME,
        owner,
    )
    path = os.path.join(folder, f"camera-{_PLAN_VERSION}.json")
    previous = []
    if not refresh:
        with (
            suppress(OSError, ValueError, TypeError),
            open(path, encoding="utf-8") as source,
        ):
            previous = [
                CameraFrame(_decode_bounds(track), _decode_bounds(view), bool(jump))
                for track, view, jump in json.load(source)
            ]
    frames = camera_plan(boxes, previous)
    if frames != previous or refresh:
        with suppress(OSError):
            os.makedirs(folder, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=folder, suffix=".part", delete=False
            ) as destination:
                try:
                    json.dump(frames, destination, separators=(",", ":"))
                    destination.close()
                    os.replace(destination.name, path)
                finally:
                    with suppress(FileNotFoundError):
                        os.unlink(destination.name)
    return frames


def camera_playback(rows: list[dict[str, Any]], owner: str) -> dict[str, Any]:
    """Send viewports and pauses to the browser, reusing the saved plan."""
    plan = camera_for_rows(rows, owner)
    valid = [i for i, frame in enumerate(plan) if frame.view is not None]
    return {
        "views": [frame.view for frame in plan],
        "pauses": {str(i): ms for i, ms in regional_pauses(plan, valid).items()},
    }
