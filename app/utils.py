"""Shared utilities available to all blueprints."""

import csv
import functools
import io
import logging
import math
import os
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

from flask import (  # pyright: ignore[reportMissingImports]
    abort,
    g,
    redirect,
    request,
    session,
    url_for,
)
from services.track_camera import (
    CameraFrame,
    camera_plan,
    kept_frames,
    regional_pauses,
    track_bounds,
)
from services.tracks_gif_cache import RenderedGif
from werkzeug.routing import (  # pyright: ignore[reportMissingImports]
    BaseConverter,
    IntegerConverter,
    ValidationError,
)

_log = logging.getLogger(__name__)

# The largest PostgreSQL INTEGER, the type of every id column. A larger
# number can never match a row, and PostgreSQL rejects it ("integer out of
# range") instead of finding nothing, so it is turned away before any query.
DB_INT_MAX = 2**31 - 1


def int_in(lo: int, hi: int) -> Callable[[str], int]:
    """A parser for a whole number from lo to hi, inclusive, raising
    ValueError otherwise. Pass it as `type=` to `request.args.get()` (or
    `.form` / `.values`), which then returns the default for a missing,
    malformed or out-of-range value, rather than a number too large for
    the database, a date or an offset.
    """

    def parse(value: str) -> int:
        number = int(value)
        if not lo <= number <= hi:
            raise ValueError(f"{number} is outside {lo}..{hi}")
        return number

    return parse


db_id = int_in(1, DB_INT_MAX)
"""Parser for a record id from the request: a positive database INTEGER."""

list_index = int_in(0, DB_INT_MAX)
"""Parser for a position in a list kept by the app (0 is the first)."""

page_number = int_in(1, DB_INT_MAX)
"""Parser for a list's page number (its offset stays within a bigint)."""

months_back = int_in(0, 1200)
"""Parser for a "last N months" period: 0 (all time) up to 100 years."""

calendar_year = int_in(2, 9998)
"""Parser for a calendar's year, leaving room for the month before and after
within what a date can hold (years 1 to 9999)."""

calendar_month = int_in(0, 13)
"""Parser for a calendar's month; 0 and 13 step into the year before/after."""


class DbIdConverter(IntegerConverter):
    """The app's `<int:...>` URL converter: a number above DB_INT_MAX is no
    id at all, so the URL matches no route (404) instead of failing the
    query with a server error."""

    def __init__(self, map: Any, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("max", DB_INT_MAX)
        super().__init__(map, *args, **kwargs)


def to_libpq_url(database_url: str) -> str:
    """Strip a SQLAlchemy dialect+driver suffix (e.g. postgresql+psycopg://)
    down to a plain postgresql:// URL, which is what libpq CLI tools
    (pg_dump, psql) expect — they don't understand the +driver suffix."""
    scheme, sep, rest = database_url.partition("://")
    return f"{scheme.split('+', 1)[0]}{sep}{rest}" if sep else database_url


def libpq_target(database_url: str) -> tuple[str, dict[str, str]]:
    """The libpq URL for pg_dump/psql without its password, and the
    environment variables that carry the password instead: on the command
    line, any user of the host could read it in the process list."""
    from sqlalchemy.engine import URL, make_url  # pyright: ignore[reportMissingImports]

    parsed = make_url(database_url)
    without_password = URL.create(
        parsed.drivername,
        username=parsed.username,
        host=parsed.host,
        port=parsed.port,
        database=parsed.database,
        query=parsed.query,
    )
    env = {"PGPASSWORD": str(parsed.password)} if parsed.password is not None else {}
    return to_libpq_url(without_password.render_as_string()), env


# ── Tracks GIF export ─────────────────────────────────────────────────────────

_GIF_W, _GIF_H = 800, 480
_GIF_PAD = 30  # pixel padding around the track area
_GIF_STEP_MS = 600  # ms per frame in the animated GIF
_GIF_HOLD_MS = 3000  # ms for the final "all tracks" frame
# Memory bounds for the tracks GIF: at most this many animated frames (a
# longer history keeps every n-th one; every track is still drawn), and one
# render at a time per worker — a high-resolution frame is ~4.6 MB in RGB.
_GIF_MAX_FRAMES = 150
_GIF_RENDER_LOCK = threading.Lock()
_TRACK_COLOUR = (180, 30, 200)  # current/newest track: vivid purple
_HISTORY_COLOUR = (
    130,
    20,
    150,
)  # earlier portions of a single-track GIF
_OVERVIEW_TRACK_COLOUR = (255, 253, 244)
_OVERVIEW_HISTORY_COLOUR = (174, 187, 203)
_OVERVIEW_TRACK_OUTLINE = (36, 39, 45)
_OVERVIEW_OPENAIP_OPACITY = 0.2
_BG_COLOUR = (248, 248, 252)  # near-white background


def _mercator_y(lat_deg: float) -> float:
    """Web-Mercator y value for a latitude (not clamped)."""
    lat = math.radians(max(-85.0, min(85.0, lat_deg)))
    return math.log(math.tan(math.pi / 4 + lat / 2))


def _build_gif_projection(
    all_coords: list[tuple[float, float]],
    canvas_w: int = _GIF_W,
    canvas_h: int = _GIF_H,
    pad: int = _GIF_PAD,
) -> "tuple[Any, Any] | None":
    """Return (project_fn, bbox) or None if there are fewer than 2 unique points."""
    if len(all_coords) < 2:
        return None
    lons = [c[0] for c in all_coords]
    lats = [c[1] for c in all_coords]
    min_lon, max_lon = min(lons), max(lons)
    min_lat, max_lat = min(lats), max(lats)
    # Add small margin so tracks don't touch the edge
    dlon = max(max_lon - min_lon, 0.1) * 0.1
    dlat = max(max_lat - min_lat, 0.1) * 0.1
    min_lon -= dlon
    max_lon += dlon
    min_lat -= dlat
    max_lat += dlat

    usable_w = canvas_w - 2 * pad
    usable_h = canvas_h - 2 * pad

    y_min = _mercator_y(min_lat)
    y_max = _mercator_y(max_lat)
    y_range = y_max - y_min or 1e-9  # Mercator log-tan units (NOT degrees)
    x_range = max_lon - min_lon or 1e-9  # degrees

    # Web Mercator geographic aspect: scale_y_mercator = scale_x * 180/π
    # (1 Mercator-y unit = 111 km at any latitude; 1° lon at centre = cos(φ)*111 km,
    # so equal-km scales satisfy scale_y = scale_x * 180/π).
    # Pick scale_x so BOTH axes fit: scale_x ≤ w/x_range AND scale_x * 180/π * y_range ≤ h.
    scale_x = min(
        usable_w / x_range,
        usable_h * math.pi / (180.0 * y_range),
    )
    scale_y = scale_x * 180.0 / math.pi  # pixels per Mercator-y unit

    off_x = pad + (usable_w - x_range * scale_x) / 2
    off_y = pad + (usable_h - y_range * scale_y) / 2

    def project(lon: float, lat: float) -> tuple[int, int]:
        px = off_x + (lon - min_lon) * scale_x
        py = off_y + (y_max - _mercator_y(lat)) * scale_y
        return int(px), int(py)

    return project, (min_lon, min_lat, max_lon, max_lat)


def _coords_from_geojson(geojson: dict[str, Any] | None) -> list[tuple[float, float]]:
    """Extract (lon, lat) pairs from a GeoJSON Feature or FeatureCollection.

    Silently skips a malformed coordinate entry (wrong shape, non-numeric,
    or non-finite) rather than raising — GpsTrack.geojson is a DB-stored
    JSON field with no enforced schema; a corrupted entry should degrade to
    "fewer points plotted", not crash track-image/GIF rendering with an
    unhandled 500. Non-finite is included because Python's json module
    accepts the non-standard "Infinity"/"NaN" tokens on load, and a NaN/inf
    "coordinate" isn't a valid lon/lat regardless — downstream Mercator
    projection math (_build_gif_projection) isn't finite-safe either.
    """
    if not geojson:
        return []
    if geojson.get("type") == "Feature":
        geom = geojson.get("geometry") or {}
        result = []
        for c in geom.get("coordinates", []):
            try:
                if len(c) < 2:
                    continue
                lon, lat = float(c[0]), float(c[1])
                if math.isfinite(lon) and math.isfinite(lat):
                    result.append((lon, lat))
            except (TypeError, ValueError):
                continue
        return result
    if geojson.get("type") == "FeatureCollection":
        result = []
        for feat in geojson.get("features", []):
            result.extend(_coords_from_geojson(feat))
        return result
    return []


_TILE_UA = "OpenHangar flight track images (https://github.com/e2jk/OpenHangar)"
# How long a downloaded tile is reused from the on-disk cache: OpenStreetMap
# asks for tiles to be cached (its tile usage policy), OpenAIP data changes
# more often.
_TILE_MAX_AGE_S = {"osm": 30 * 86400, "opi": 7 * 86400}
_TILE_FETCH_WORKERS = 4
_TILE_CACHE_MAX_BYTES = 128 * 1024 * 1024
_TILE_CACHE_MAX_FILES = 4096
_TILE_CACHE_SWEEP_S = 3600


def _tile_cache_dir() -> str | None:
    """Where downloaded map tiles are kept between requests
    (upload_layout.TILE_CACHE_DIRNAME), or None outside the app."""
    from flask import current_app, has_app_context
    from services.upload_layout import (  # pyright: ignore[reportMissingImports]
        TILE_CACHE_DIRNAME,
    )

    if not has_app_context():
        return None
    return os.path.join(
        current_app.config.get("UPLOAD_FOLDER", "/data/uploads"), TILE_CACHE_DIRNAME
    )


@functools.lru_cache(maxsize=16)
def _prune_tile_cache(cache_dir: str, _sweep_bucket: int) -> None:
    """Expire downloaded tiles and keep the newest files within the disk budget."""
    now = time.time()
    fresh: list[tuple[float, str, int]] = []
    directories: list[str] = []
    for source, max_age in _TILE_MAX_AGE_S.items():
        source_dir = os.path.join(cache_dir, source)
        if os.path.islink(source_dir):
            continue
        for directory, _, names in os.walk(source_dir):
            directories.append(directory)
            for name in names:
                if not name.endswith((".png", ".part")):
                    continue
                path = os.path.join(directory, name)
                if os.path.islink(path):
                    continue
                with suppress(OSError):
                    entry = os.stat(path)
                    if name.endswith(".part"):
                        if now - entry.st_mtime >= _TILE_CACHE_SWEEP_S:
                            os.unlink(path)
                    elif now - entry.st_mtime >= max_age:
                        os.unlink(path)
                    else:
                        fresh.append((entry.st_mtime, path, entry.st_size))
    remaining = _TILE_CACHE_MAX_BYTES
    for index, (_, path, size) in enumerate(sorted(fresh, reverse=True)):
        if index >= _TILE_CACHE_MAX_FILES or size > remaining:
            with suppress(OSError):
                os.unlink(path)
        else:
            remaining -= size
    for directory in reversed(directories):
        with suppress(OSError):
            os.rmdir(directory)


def _fetch_tile_bytes(
    source: str, z: int, x: int, y: int, url: str, cache_dir: str | None
) -> bytes:
    """One tile's PNG: from the on-disk cache when fresh enough, else
    downloaded (and kept there)."""
    import urllib.request

    path = (
        os.path.join(cache_dir, source, str(z), str(x), f"{y}.png")
        if cache_dir
        else None
    )
    if path:
        # Another process may prune or replace the file during this lookup.
        with suppress(OSError):
            if (
                os.path.isfile(path)
                and time.time() - os.path.getmtime(path) < _TILE_MAX_AGE_S[source]
            ):
                with open(path, "rb") as fh:
                    return fh.read()
    req = urllib.request.Request(url, headers={"User-Agent": _TILE_UA})
    with urllib.request.urlopen(req, timeout=5) as resp:  # nosec B310  # url has a hardcoded https:// prefix
        raw: bytes = resp.read()
    if path:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = f"{path}.{os.getpid()}.part"
            with open(tmp, "wb") as fh:
                fh.write(raw)
            os.replace(tmp, path)
        except OSError as exc:  # a full or read-only disk: just don't cache
            _log.debug("Could not cache map tile %s: %s", path, exc)
    return raw


def _ensure_tiles(
    z: int,
    tiles: list[tuple[int, int]],
    openaip_key: str | None,
    cache: dict[Any, Any],
    *,
    openaip_opacity: float = 1.0,
) -> None:
    """Put each of *tiles* (x, y at zoom *z*) in *cache* ready to paste, as
    ("img", z, x, y): the OpenStreetMap tile toned down (_tone_down), with
    the OpenAIP tile on top when there's a key (zoom ≤ 14). Missing ones are
    fetched in parallel; a tile that can't be had is left out."""
    from concurrent.futures import ThreadPoolExecutor

    from PIL import Image as _Img  # pyright: ignore[reportMissingImports]

    todo = [(x, y) for x, y in dict.fromkeys(tiles) if ("img", z, x, y) not in cache]
    if not todo:
        return
    cache_dir = _tile_cache_dir()
    with_opi = bool(openaip_key) and z <= 14

    def fetch(xy: tuple[int, int]) -> tuple[tuple[int, int], Any]:
        x, y = xy
        try:
            base = _fetch_tile_bytes(
                "osm",
                z,
                x,
                y,
                f"https://tile.openstreetmap.org/{z}/{x}/{y}.png",
                cache_dir,
            )
            img = _tone_down(_Img.open(io.BytesIO(base)))
            if with_opi:
                opi = _fetch_tile_bytes(
                    "opi",
                    z,
                    x,
                    y,
                    f"https://api.tiles.openaip.net/api/data/openaip/{z}/{x}/{y}.png?apiKey={openaip_key}",
                    cache_dir,
                )
                overlay = _Img.open(io.BytesIO(opi)).convert("RGBA")
                alpha = overlay.getchannel("A")
                if openaip_opacity != 1.0:
                    alpha = alpha.point(lambda value: round(value * openaip_opacity))
                img.paste(overlay.convert("RGB"), (0, 0), alpha)
            return xy, img
        except Exception as exc:  # noqa: BLE001 -- one bad tile must not fail the whole image
            _log.debug("Map tile %s/%s/%s unavailable: %s", z, x, y, exc)
            return xy, None

    with ThreadPoolExecutor(max_workers=_TILE_FETCH_WORKERS) as pool:
        for (x, y), img in pool.map(fetch, todo):
            if img is not None:
                cache[("img", z, x, y)] = img
    if cache_dir:
        _prune_tile_cache(cache_dir, int(time.monotonic() // _TILE_CACHE_SWEEP_S))


def _make_tile_background(
    project: Callable[[float, float], tuple[int, int]],
    min_lon: float,
    max_lon: float,
    min_lat: float,
    max_lat: float,
    canvas_w: int,
    canvas_h: int,
    openaip_key: str | None = None,
    tile_cache: dict[Any, Any] | None = None,
    max_tiles: int = 36,
    *,
    openaip_opacity: float = 1.0,
) -> Any:
    """Fetch OSM raster tiles and composite them into a background PIL Image.

    Returns a PIL Image, or None on failure (caller falls back to plain fill).
    Tiles are fetched from OpenStreetMap; zoom level is chosen automatically.
    Max 36 tiles are fetched to keep export time reasonable.

    tile_cache, if provided, is shared across the frames of one image: it holds
    each tile ready to paste (see _ensure_tiles), so a tile is fetched,
    decoded and toned once per request.
    """
    from PIL import Image as _Img  # pyright: ignore[reportMissingImports]

    # Compute pixels-per-degree-lon from the projection function
    mid_lat = (min_lat + max_lat) / 2.0
    px0x = project(min_lon, mid_lat)[0]
    px1x = project(min_lon + 1.0, mid_lat)[0]
    scale_x = float(px1x - px0x)  # canvas pixels per degree-lon
    if scale_x <= 0:
        return None

    # Choose zoom so each tile is ~256 canvas pixels wide (clamped 2–14)
    z = round(math.log2(max(scale_x * 360.0 / 256.0, 1.0)))
    z = max(2, min(z, 14))
    n = 2**z

    def _lon_to_tx(lon: float) -> int:
        return int(int((lon + 180.0) / 360.0 * n) % n)

    def _lat_to_ty(lat: float) -> int:
        lat_r = math.radians(max(-85.0, min(85.0, lat)))
        return int(
            (1.0 - math.log(math.tan(lat_r) + 1.0 / math.cos(lat_r)) / math.pi)
            / 2.0
            * n
        )

    def _tile_nw_lonlat(tx: int, ty: int) -> tuple[float, float]:
        lon = tx * 360.0 / n - 180.0
        lat = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * ty / n))))
        return lon, lat

    tx_min = _lon_to_tx(min_lon)
    tx_max = _lon_to_tx(max_lon)
    ty_min = _lat_to_ty(max_lat)
    ty_max = _lat_to_ty(min_lat)

    # Guard against tile count explosion
    if (tx_max - tx_min + 1) * (ty_max - ty_min + 1) > max_tiles:
        return None

    bg = _Img.new("RGB", (canvas_w, canvas_h), _BG_COLOUR)
    cache: dict[Any, Any] = tile_cache if tile_cache is not None else {}
    _ensure_tiles(
        z,
        [
            (tx % n, ty)
            for tx in range(tx_min, tx_max + 1)
            for ty in range(ty_min, ty_max + 1)
        ],
        openaip_key,
        cache,
        openaip_opacity=openaip_opacity,
    )

    for tx in range(tx_min, tx_max + 1):
        for ty in range(ty_min, ty_max + 1):
            tile = cache.get(("img", z, tx % n, ty))
            if tile is None:
                continue  # unavailable: that area stays plain background
            # Compute pixel bounds for this tile by projecting its NW corner
            # and the NW corner of the tile to its SE — then size the resize
            # to exactly span that gap plus 1 px overlap, eliminating seams
            # caused by integer rounding of adjacent corner coordinates.
            lon_nw, lat_nw = _tile_nw_lonlat(tx, ty)
            lon_se, lat_se = _tile_nw_lonlat(tx + 1, ty + 1)
            px, py = project(lon_nw, lat_nw)
            px_se, py_se = project(lon_se, lat_se)
            tile_w = max(1, px_se - px + 1)
            tile_h = max(1, py_se - py + 1)
            bg.paste(tile.resize((tile_w, tile_h), _Img.Resampling.LANCZOS), (px, py))

    return bg


# Leaflet's map background, which the web maps' faded base layer lets through.
_LEAFLET_BG = (221, 221, 221)


def _tone_down(tile: Any) -> Any:
    """A base-map tile toned down the way the web maps do it (base.css
    .oh-basemap: grayscale(.6) brightness(1.05) contrast(.85) opacity(.8)),
    so the airspace layer and the track stand out on the images too."""
    from PIL import Image as _Img  # pyright: ignore[reportMissingImports]
    from PIL import ImageEnhance  # pyright: ignore[reportMissingImports]

    rgb = tile.convert("RGB")
    rgb = _Img.blend(rgb, rgb.convert("L").convert("RGB"), 0.6)
    rgb = ImageEnhance.Brightness(rgb).enhance(1.05)
    rgb = ImageEnhance.Contrast(rgb).enhance(0.85)
    return _Img.blend(_Img.new("RGB", rgb.size, _LEAFLET_BG), rgb, 0.8)


def _canvas_geo_bounds(
    project_fn: Callable[[float, float], tuple[int, int]],
    canvas_w: int,
    canvas_h: int,
    min_lon: float,
    max_lon: float,
    min_lat: float,
    max_lat: float,
) -> tuple[float, float, float, float]:
    """Return (lon_min, lat_min, lon_max, lat_max) spanning the full canvas.

    Expands the geographic bbox beyond the track bounding box so the full
    canvas area is covered by map tiles, eliminating plain-background padding.
    Returns the original bbox if the inverse projection cannot be computed.
    """
    mid_lat = (min_lat + max_lat) / 2.0
    # Longitude is linear with pixel x in Mercator
    px0, _ = project_fn(min_lon, mid_lat)
    px1, _ = project_fn(min_lon + 1.0, mid_lat)
    scale_x = float(px1 - px0)
    if scale_x <= 0:
        return min_lon, min_lat, max_lon, max_lat
    c_lon_min = min_lon - float(px0) / scale_x
    c_lon_max = min_lon + float(canvas_w - px0) / scale_x

    # Latitude: derive Mercator scale from two known projection points
    _, py_bot = project_fn(min_lon, min_lat)  # larger py (bottom of canvas area)
    _, py_top = project_fn(min_lon, max_lat)  # smaller py (top of canvas area)
    merc_bot = _mercator_y(min_lat)
    merc_top = _mercator_y(max_lat)
    merc_range = merc_top - merc_bot
    py_range = float(py_bot - py_top)
    if merc_range <= 0 or py_range <= 0:
        return c_lon_min, min_lat, c_lon_max, max_lat
    scale_y = py_range / merc_range  # pixels per Mercator-y unit
    # Derived: merc_y at canvas row py = merc_top + (py_top - py) / scale_y
    merc_canvas_top = merc_top + float(py_top) / scale_y
    merc_canvas_bot = merc_top + float(py_top - canvas_h) / scale_y
    # Clamp to avoid math.atan overflow at extreme Mercator values
    merc_canvas_top = max(-10.0, min(10.0, merc_canvas_top))
    merc_canvas_bot = max(-10.0, min(10.0, merc_canvas_bot))
    c_lat_max = math.degrees(2.0 * math.atan(math.exp(merc_canvas_top)) - math.pi / 2.0)
    c_lat_min = math.degrees(2.0 * math.atan(math.exp(merc_canvas_bot)) - math.pi / 2.0)
    return c_lon_min, max(-85.0, c_lat_min), c_lon_max, min(85.0, c_lat_max)


def _canvas_tile_background(
    project_fn: Callable[[float, float], tuple[int, int]],
    min_lon: float,
    max_lon: float,
    min_lat: float,
    max_lat: float,
    canvas_w: int,
    canvas_h: int,
    *,
    openaip_key: str | None,
    tile_cache: dict[Any, Any],
    max_tiles_canvas: int,
    max_tiles: int,
    openaip_opacity: float = 1.0,
) -> Any:
    """The map background for a whole canvas showing the track bbox
    (*min_lon*…*max_lat*): tiles over the full canvas — not only the track's
    own extent, which left bands of plain background around a track whose
    shape doesn't fill the canvas — or, when that needs more than
    *max_tiles_canvas* tiles, over the track's extent with *max_tiles*.
    None when neither fits (caller falls back to a plain fill)."""
    c_min_lon, c_min_lat, c_max_lon, c_max_lat = _canvas_geo_bounds(
        project_fn, canvas_w, canvas_h, min_lon, max_lon, min_lat, max_lat
    )
    bg = _make_tile_background(
        project_fn,
        c_min_lon,
        c_max_lon,
        c_min_lat,
        c_max_lat,
        canvas_w,
        canvas_h,
        openaip_key=openaip_key,
        tile_cache=tile_cache,
        max_tiles=max_tiles_canvas,
        openaip_opacity=openaip_opacity,
    )
    if bg is None:
        bg = _make_tile_background(
            project_fn,
            min_lon,
            max_lon,
            min_lat,
            max_lat,
            canvas_w,
            canvas_h,
            openaip_key=openaip_key,
            tile_cache=tile_cache,
            max_tiles=max_tiles,
            openaip_opacity=openaip_opacity,
        )
    return bg


def sort_tracks_oldest_first(
    rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return rows sorted ascending by their 'date' string key (oldest first).

    Both the web animation and the GIF export use this ordering so that
    chronological playback and progressive opacity fading are consistent
    across rendering environments.  Call this once in the route handler and
    pass the result to both the template context and generate_tracks_gif().
    """
    return sorted(rows, key=lambda r: r.get("date", ""))


def generate_tracks_gif(
    track_rows: list[dict[str, Any]],
    _font_path: str = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    _openaip_key: str | None = None,
    canvas_w: int = _GIF_W,
    canvas_h: int = _GIF_H,
    high_res: bool = False,
    *,
    camera: list[CameraFrame] | None = None,
) -> bytes:
    """Render an animated GIF of the flight tracks, oldest-first (see
    _render_tracks_gif)."""
    rendered = render_tracks_gif(
        track_rows,
        _font_path=_font_path,
        _openaip_key=_openaip_key,
        canvas_w=canvas_w,
        canvas_h=canvas_h,
        high_res=high_res,
        camera=camera,
    )
    assert rendered is not None  # without resume, the whole GIF is drawn
    return rendered.data


def render_tracks_gif(
    track_rows: list[dict[str, Any]],
    _font_path: str = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    _openaip_key: str | None = None,
    canvas_w: int = _GIF_W,
    canvas_h: int = _GIF_H,
    high_res: bool = False,
    *,
    camera: list[CameraFrame] | None = None,
    resume: dict[str, Any] | None = None,
) -> RenderedGif | None:
    """The tracks GIF and what extending it later needs, or — given the
    *resume* state of one drawn from the first tracks — only its new frames
    (see _render_tracks_gif). One render runs at a time in this worker:
    the others wait their turn rather than all holding their frames at
    once."""
    with _GIF_RENDER_LOCK:
        return _render_tracks_gif(
            track_rows,
            _font_path=_font_path,
            _openaip_key=_openaip_key,
            canvas_w=canvas_w,
            canvas_h=canvas_h,
            high_res=high_res,
            camera=camera,
            resume=resume,
        )


def _render_tracks_gif(
    track_rows: list[dict[str, Any]],
    _font_path: str = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    _openaip_key: str | None = None,
    canvas_w: int = _GIF_W,
    canvas_h: int = _GIF_H,
    high_res: bool = False,
    *,
    camera: list[CameraFrame] | None = None,
    resume: dict[str, Any] | None = None,
) -> RenderedGif | None:
    """Render an animated GIF of the flight tracks, oldest-first.

    track_rows must already be sorted oldest-first; use sort_tracks_oldest_first().
    Each frame follows the current flight in its regional view, as in the web
    animation. Earlier tracks within the view remain visible. The final frame
    fits every track. Returns raw GIF bytes ready to stream to the browser.

    high_res=True doubles line widths, font sizes and padding, uses a 256-colour
    palette, and raises the tile-fetch cap to 64 — producing a sharper map with
    readable labels at the cost of a larger file.

    Memory stays bounded however long the history: at most _GIF_MAX_FRAMES
    animated frames are kept, prioritizing geographic jumps in longer
    histories. Each frame is reduced to the shared palette as it is drawn.

    Its state — the palette, the frames (track indices) and every track's
    camera view — lets it be extended when tracks are added after these
    (services.tracks_gif_cache), as long as every frame is kept. Given that
    *resume* state with "tracks", the number of tracks it was drawn from,
    only the frames after those and the final frame are drawn, in a GIF of
    their own (with "tracks" 0, the whole GIF in that palette); None when the GIF can't be extended that way (a frame
    budget exceeded, a camera view that changed).
    """
    from PIL import Image, ImageDraw, ImageFont  # pyright: ignore[reportMissingImports]

    _q_scale = 2 if high_res else 1
    _pad = _GIF_PAD * _q_scale
    _line_curr = 3 * _q_scale
    _line_hist = 2 * _q_scale
    _font_sz = 14 * _q_scale
    _font_sz_sm = 11 * _q_scale
    _txt_margin = 8 * _q_scale
    _q_colors = 256 if high_res else 128
    _max_tiles = 64 if high_res else 36
    # Canvas-extent calls cover the full 1600×960 canvas which can require
    # ~70–90 tiles at certain zoom levels (wide flat tracks at z=7), so use a
    # higher cap than the track-bbox call.  128 = 2× the high-res track cap.
    _max_tiles_canvas = _max_tiles * 2 if high_res else _max_tiles

    # Pre-compute per-track coordinates (avoids re-parsing GeoJSON in the inner loop)
    per_track_coords = [_coords_from_geojson(r.get("geojson")) for r in track_rows]
    all_coords: list[tuple[float, float]] = [c for tc in per_track_coords for c in tc]
    if camera is None:
        camera = camera_plan([track_bounds(coords) for coords in per_track_coords])

    if len(all_coords) < 2:
        if resume is not None:
            return None
        # Fallback: single blank frame
        img = Image.new("RGB", (canvas_w, canvas_h), _BG_COLOUR)
        buf = io.BytesIO()
        img.save(buf, format="GIF")
        return RenderedGif(buf.getvalue())

    frame_indices = kept_frames(camera, _GIF_MAX_FRAMES)
    pauses = regional_pauses(camera, frame_indices)
    views = [list(frame.view) if frame.view else None for frame in camera]
    every_frame = len(frame_indices) == sum(1 for view in views if view)
    start = 0
    if resume is not None:
        start = resume["tracks"]
        old_frames = [i for i in frame_indices if i < start]
        if (
            not every_frame
            or (start and not old_frames)
            or old_frames != resume["frames"]
            or views[:start] != resume["views"]
        ):
            return None

    font: Any  # PIL font type varies across Pillow versions
    font_sm: Any
    try:
        font = ImageFont.truetype(_font_path, _font_sz)
        font_sm = ImageFont.truetype(_font_path, _font_sz_sm)
    except OSError:
        font = font_sm = ImageFont.load_default()

    def draw_shadow_text(draw: Any, text: str, font: Any) -> None:
        draw.text(
            (_txt_margin + 1, _txt_margin + 1), text, fill=(255, 255, 255), font=font
        )
        draw.text((_txt_margin, _txt_margin), text, fill=(40, 40, 60), font=font)

    def draw_track(
        draw: Any,
        coords: list[tuple[float, float]],
        colour: tuple[int, int, int],
        width: int,
        project_fn: Callable[[float, float], tuple[int, int]],
    ) -> None:
        pts = [project_fn(lon, lat) for lon, lat in coords]
        if len(pts) >= 2:
            draw.line(pts, fill=_OVERVIEW_TRACK_OUTLINE, width=width + 2 * _q_scale)
            draw.line(pts, fill=colour, width=width)
            r = width + 2 * _q_scale
            sx, sy = pts[0]
            draw.ellipse([sx - r, sy - r, sx + r, sy + r], fill=(40, 160, 60))
            ex, ey = pts[-1]
            draw.ellipse([ex - r, ey - r, ex + r, ey + r], fill=(200, 40, 40))

    # Shared tile cache: (z, tx, ty) → raw PNG bytes; ("opi", z, tx, ty) for OpenAIP.
    # Avoids re-fetching tiles that appear in multiple frames at the same zoom level.
    tile_cache: dict[Any, Any] = {}

    def _frame_bg(
        project_fn: Callable[[float, float], tuple[int, int]],
        min_lon: float,
        max_lon: float,
        min_lat: float,
        max_lat: float,
    ) -> Any:
        bg = _canvas_tile_background(
            project_fn,
            min_lon,
            max_lon,
            min_lat,
            max_lat,
            canvas_w,
            canvas_h,
            openaip_key=_openaip_key,
            tile_cache=tile_cache,
            max_tiles_canvas=_max_tiles_canvas,
            max_tiles=_max_tiles,
            openaip_opacity=_OVERVIEW_OPENAIP_OPACITY,
        )
        return (
            bg.copy()
            if bg is not None
            else Image.new("RGB", (canvas_w, canvas_h), _BG_COLOUR)
        )

    # Final frame first: all tracks at equal weight using the full bounding
    # box. Its palette (widest view, most visually representative) is shared
    # by every frame — a single global palette means identical background
    # areas compress very well with GIF's LZW codec — so each frame can be
    # reduced to it as soon as it is drawn.
    proj_result_final = _build_gif_projection(
        all_coords, canvas_w=canvas_w, canvas_h=canvas_h, pad=_pad
    )
    # proj_result_final is guaranteed non-None: all_coords has ≥ 2 points (checked above)
    project_final, (f_min_lon, f_min_lat, f_max_lon, f_max_lat) = proj_result_final  # type: ignore[misc]
    final_img = _frame_bg(project_final, f_min_lon, f_max_lon, f_min_lat, f_max_lat)
    final_draw = ImageDraw.Draw(final_img)
    for tc in per_track_coords:
        draw_track(final_draw, tc, _OVERVIEW_TRACK_COLOUR, _line_hist, project_final)
    draw_shadow_text(final_draw, f"All {len(track_rows)} tracks", font)
    route_colours = (
        _OVERVIEW_TRACK_COLOUR,
        _OVERVIEW_HISTORY_COLOUR,
        _OVERVIEW_TRACK_OUTLINE,
    )
    # An extension keeps the palette of the GIF it extends.
    if resume is not None:
        palette = list(resume["palette"])
        palette_src = Image.new("P", (1, 1))
    else:
        # Reserve the route colours. Otherwise the adaptive palette can merge
        # a thin off-white line with pale map tiles and omit the
        # earlier-track tint.
        background_colours = _q_colors - len(route_colours)
        palette_src = final_img.quantize(
            colors=background_colours, dither=Image.Dither.NONE
        )
        palette = (palette_src.getpalette() or [])[: background_colours * 3]
        palette.extend(channel for colour in route_colours for channel in colour)
    palette_src.putpalette(palette)

    quantized: list[Any] = []
    durations: list[int] = []

    # The map with every earlier track drawn, for the view it was drawn in:
    # a frame whose view didn't change (the new track lies within the area
    # already shown — most frames once the first few flights are in) starts
    # from it instead of fetching the map and redrawing all earlier tracks.
    history_img: Any = None
    history_view = None
    next_history_track = 0

    # Extending starts like a change of view: from the map, with every
    # earlier track in view drawn on it.
    for frame_idx in frame_indices:
        if frame_idx < start:
            continue
        view = camera[frame_idx].view
        assert view is not None  # kept_frames only returns indices with a view
        proj_result = _build_gif_projection(
            [(view[0], view[1]), (view[2], view[3])],
            canvas_w=canvas_w,
            canvas_h=canvas_h,
            pad=_pad,
        )
        assert proj_result is not None  # a view supplies both corners
        project_fn, (min_lon, min_lat, max_lon, max_lat) = proj_result
        if view != history_view:
            history_img = _frame_bg(project_fn, min_lon, max_lon, min_lat, max_lat)
            history_view = view
            next_history_track = 0
        west, south, east, north = _canvas_geo_bounds(
            project_fn, canvas_w, canvas_h, min_lon, max_lon, min_lat, max_lat
        )
        history_draw = ImageDraw.Draw(history_img)
        for i in range(next_history_track, frame_idx):
            bounds = camera[i].track
            if bounds and (
                bounds[0] <= east
                and bounds[2] >= west
                and bounds[1] <= north
                and bounds[3] >= south
            ):
                draw_track(
                    history_draw,
                    per_track_coords[i],
                    _OVERVIEW_HISTORY_COLOUR,
                    _line_hist,
                    project_fn,
                )
        img = history_img.copy()
        draw = ImageDraw.Draw(img)
        draw_track(
            draw,
            per_track_coords[frame_idx],
            _OVERVIEW_TRACK_COLOUR,
            _line_curr,
            project_fn,
        )
        draw_track(
            history_draw,
            per_track_coords[frame_idx],
            _OVERVIEW_HISTORY_COLOUR,
            _line_hist,
            project_fn,
        )
        next_history_track = frame_idx + 1

        row = track_rows[frame_idx]
        label = f"{row.get('date', '')}  {row.get('dep', '')} → {row.get('arr', '')}"
        draw_shadow_text(draw, label, font)
        draw.text(
            (_txt_margin, canvas_h - _font_sz_sm - _txt_margin),
            str(frame_idx + 1),
            fill=(80, 80, 100),
            font=font_sm,
        )

        quantized.append(img.quantize(palette=palette_src, dither=Image.Dither.NONE))
        durations.append(_GIF_STEP_MS + pauses.get(frame_idx, 0))

    # The final frame, held longer.
    quantized.append(final_img.quantize(palette=palette_src, dither=Image.Dither.NONE))
    durations.append(_GIF_HOLD_MS)

    buf = io.BytesIO()
    quantized[0].save(
        buf,
        format="GIF",
        save_all=True,
        append_images=quantized[1:],
        loop=0,
        duration=durations,
        optimize=True,
    )
    state = (
        {"palette": palette, "frames": frame_indices, "views": views}
        if every_frame
        else None
    )
    if resume is None:
        return RenderedGif(buf.getvalue(), state)
    previous = max((i for i in frame_indices if i < start), default=None)
    delay = None if previous is None else _GIF_STEP_MS + pauses.get(previous, 0)
    return RenderedGif(buf.getvalue(), state, delay)


def generate_single_track_image(
    geojson: dict[str, Any] | None,
    date: str = "",
    dep: str = "",
    arr: str = "",
    _font_path: str = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    _openaip_key: str | None = None,
    canvas_w: int = _GIF_W,
    canvas_h: int = _GIF_H,
    high_res: bool = False,
) -> bytes:
    """Render a single GPS track as a static PNG.

    Returns raw PNG bytes.  If the track has fewer than 2 points a blank
    canvas is returned so the caller can always stream a valid image.
    """
    from PIL import Image, ImageDraw, ImageFont  # pyright: ignore[reportMissingImports]

    all_coords = _coords_from_geojson(geojson)

    _q_scale = 2 if high_res else 1
    _pad = _GIF_PAD * _q_scale
    _line_w = 3 * _q_scale
    _font_sz = 14 * _q_scale
    _txt_margin = 8 * _q_scale
    _max_tiles = 64 if high_res else 36
    _max_tiles_canvas = _max_tiles * 2 if high_res else _max_tiles

    def _blank_png() -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (canvas_w, canvas_h), _BG_COLOUR).save(buf, format="PNG")
        return buf.getvalue()

    if len(all_coords) < 2:
        return _blank_png()

    proj_result = _build_gif_projection(
        all_coords, canvas_w=canvas_w, canvas_h=canvas_h, pad=_pad
    )
    if proj_result is None:
        return _blank_png()

    project_fn, (f_min_lon, f_min_lat, f_max_lon, f_max_lat) = proj_result

    tile_cache: dict[Any, Any] = {}
    bg = _canvas_tile_background(
        project_fn,
        f_min_lon,
        f_max_lon,
        f_min_lat,
        f_max_lat,
        canvas_w,
        canvas_h,
        openaip_key=_openaip_key,
        tile_cache=tile_cache,
        max_tiles_canvas=_max_tiles_canvas,
        max_tiles=_max_tiles,
    )
    img = (
        bg.copy()
        if bg is not None
        else Image.new("RGB", (canvas_w, canvas_h), _BG_COLOUR)
    )

    draw = ImageDraw.Draw(img)
    pts = [project_fn(lon, lat) for lon, lat in all_coords]
    if len(pts) >= 2:
        draw.line(pts, fill=_TRACK_COLOUR, width=_line_w)
        r = _line_w + 2 * _q_scale
        sx, sy = pts[0]
        draw.ellipse([sx - r, sy - r, sx + r, sy + r], fill=(40, 160, 60))
        ex, ey = pts[-1]
        draw.ellipse([ex - r, ey - r, ex + r, ey + r], fill=(200, 40, 40))

    label = f"{date}  {dep} → {arr}".strip(" →").strip()
    if label:
        try:
            font: Any = ImageFont.truetype(_font_path, _font_sz)
        except OSError:
            font = ImageFont.load_default()
        draw.text(
            (_txt_margin + 1, _txt_margin + 1), label, fill=(255, 255, 255), font=font
        )
        draw.text((_txt_margin, _txt_margin), label, fill=(40, 40, 60), font=font)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def generate_single_track_gif(
    geojson: dict[str, Any] | None,
    date: str = "",
    dep: str = "",
    arr: str = "",
    _font_path: str = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    _openaip_key: str | None = None,
    canvas_w: int = _GIF_W,
    canvas_h: int = _GIF_H,
    high_res: bool = False,
) -> bytes:
    """Render an animated GIF of a single flight track drawn progressively.

    The track's coordinate array is split into N equal chunks (3–10 depending
    on track length).  Each frame draws all chunks revealed so far, fitting the
    map bounding box to the accumulated coords so the view zooms out as the
    route grows — mirroring the per-flight behaviour of the web Animate button.

    Falls back to a single-frame GIF wrapping the still PNG when the track has
    fewer than 20 GPS points (too sparse for meaningful animation).
    """
    from PIL import Image, ImageDraw, ImageFont  # pyright: ignore[reportMissingImports]

    all_coords = _coords_from_geojson(geojson)

    _q_scale = 2 if high_res else 1
    _pad = _GIF_PAD * _q_scale
    _line_curr = 3 * _q_scale
    _line_hist = 2 * _q_scale
    _font_sz = 14 * _q_scale
    _font_sz_sm = 11 * _q_scale
    _txt_margin = 8 * _q_scale
    _q_colors = 256 if high_res else 128
    _max_tiles = 64 if high_res else 36
    _max_tiles_canvas = _max_tiles * 2 if high_res else _max_tiles

    def _blank_gif() -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (canvas_w, canvas_h), _BG_COLOUR).save(buf, format="GIF")
        return buf.getvalue()

    if len(all_coords) < 2:
        return _blank_gif()

    # Sparse-track fallback: wrap the still image in a single-frame GIF
    if len(all_coords) < 20:
        png = generate_single_track_image(
            geojson,
            date=date,
            dep=dep,
            arr=arr,
            _font_path=_font_path,
            _openaip_key=_openaip_key,
            canvas_w=canvas_w,
            canvas_h=canvas_h,
            high_res=high_res,
        )
        img = Image.open(io.BytesIO(png)).convert("RGB")
        buf = io.BytesIO()
        img.quantize(colors=_q_colors, dither=Image.Dither.NONE).save(buf, format="GIF")
        return buf.getvalue()

    # Split coords into N equal chunks (3–10)
    n_chunks = max(3, min(10, len(all_coords) // 10))
    chunk_size = len(all_coords) // n_chunks
    chunks: list[list[tuple[float, float]]] = [
        list(all_coords[i * chunk_size : (i + 1) * chunk_size])
        for i in range(n_chunks - 1)
    ]
    chunks.append(
        list(all_coords[(n_chunks - 1) * chunk_size :])
    )  # last catches remainder

    try:
        font: Any = ImageFont.truetype(_font_path, _font_sz)
        font_sm: Any = ImageFont.truetype(_font_path, _font_sz_sm)
    except OSError:
        font = font_sm = ImageFont.load_default()

    def draw_shadow_text(draw: Any, text: str, fnt: Any) -> None:
        draw.text(
            (_txt_margin + 1, _txt_margin + 1), text, fill=(255, 255, 255), font=fnt
        )
        draw.text((_txt_margin, _txt_margin), text, fill=(40, 40, 60), font=fnt)

    def draw_track(
        draw: Any,
        coords: list[tuple[float, float]],
        colour: tuple[int, int, int],
        width: int,
        project_fn: Callable[[float, float], tuple[int, int]],
    ) -> None:
        pts = [project_fn(lon, lat) for lon, lat in coords]
        if len(pts) >= 2:
            draw.line(pts, fill=colour, width=width)
            r = width + 2 * _q_scale
            sx, sy = pts[0]
            draw.ellipse([sx - r, sy - r, sx + r, sy + r], fill=(40, 160, 60))
            ex, ey = pts[-1]
            draw.ellipse([ex - r, ey - r, ex + r, ey + r], fill=(200, 40, 40))

    tile_cache: dict[Any, Any] = {}

    def _frame_bg(
        project_fn: Callable[[float, float], tuple[int, int]],
        min_lon: float,
        max_lon: float,
        min_lat: float,
        max_lat: float,
    ) -> Any:
        bg = _canvas_tile_background(
            project_fn,
            min_lon,
            max_lon,
            min_lat,
            max_lat,
            canvas_w,
            canvas_h,
            openaip_key=_openaip_key,
            tile_cache=tile_cache,
            max_tiles_canvas=_max_tiles_canvas,
            max_tiles=_max_tiles,
        )
        return (
            bg.copy()
            if bg is not None
            else Image.new("RGB", (canvas_w, canvas_h), _BG_COLOUR)
        )

    label = f"{date}  {dep} → {arr}".strip(" →").strip()

    frames: list[Any] = []
    durations: list[int] = []
    accumulated: list[tuple[float, float]] = []

    for chunk_idx, chunk in enumerate(chunks):
        accumulated.extend(chunk)
        proj_result = _build_gif_projection(
            accumulated, canvas_w=canvas_w, canvas_h=canvas_h, pad=_pad
        )
        if proj_result is None:
            continue

        project_fn, (f_min_lon, f_min_lat, f_max_lon, f_max_lat) = proj_result
        img = _frame_bg(project_fn, f_min_lon, f_max_lon, f_min_lat, f_max_lat)
        draw = ImageDraw.Draw(img)

        for i in range(chunk_idx):
            draw_track(draw, chunks[i], _HISTORY_COLOUR, _line_hist, project_fn)
        draw_track(draw, chunk, _TRACK_COLOUR, _line_curr, project_fn)

        if label:
            draw_shadow_text(draw, label, font)
        draw.text(
            (_txt_margin, canvas_h - _font_sz_sm - _txt_margin),
            f"{chunk_idx + 1} / {n_chunks}",
            fill=(80, 80, 100),
            font=font_sm,
        )
        frames.append(img)
        durations.append(_GIF_STEP_MS)

    if not frames:
        return _blank_gif()

    # Final hold frame: full track, all chunks at equal weight
    proj_result_final = _build_gif_projection(
        list(all_coords), canvas_w=canvas_w, canvas_h=canvas_h, pad=_pad
    )
    # guaranteed non-None: all_coords has ≥ 20 points
    project_final, (f_min_lon, f_min_lat, f_max_lon, f_max_lat) = proj_result_final  # type: ignore[misc]
    img = _frame_bg(project_final, f_min_lon, f_max_lon, f_min_lat, f_max_lat)
    draw = ImageDraw.Draw(img)
    for chunk in chunks:
        draw_track(draw, chunk, _TRACK_COLOUR, _line_hist, project_final)
    if label:
        draw_shadow_text(draw, label, font)
    frames.append(img)
    durations.append(_GIF_HOLD_MS)

    palette_src = frames[-1].quantize(colors=_q_colors, dither=Image.Dither.NONE)
    quantized: list[Any] = [
        f.quantize(palette=palette_src, dither=Image.Dither.NONE) for f in frames
    ]
    buf = io.BytesIO()
    quantized[0].save(
        buf,
        format="GIF",
        save_all=True,
        append_images=quantized[1:],
        loop=0,
        duration=durations,
        optimize=True,
    )
    return buf.getvalue()


@functools.lru_cache(maxsize=1)
def _load_aircraft_types() -> dict[str, tuple[str, str]]:
    """Return {type_designator: (manufacturer, model)} from aircraft_types.csv."""
    path = os.path.join(os.path.dirname(__file__), "data", "aircraft_types.csv")
    result: dict[str, tuple[str, str]] = {}
    try:
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                des = row.get("type_designator", "").strip().upper()
                mfr = row.get("manufacturer", "").strip()
                model = row.get("model", "").strip()
                if des:
                    result[des] = (mfr, model)
    except OSError as exc:
        _log.warning("aircraft_types.csv not found: %s", exc)
    return result


def _load_aircraft_type_variants() -> list[tuple[str, str, str, str]]:
    """Return all (type_designator, full_name, manufacturer, model) tuples — one per CSV row.

    Unlike _load_aircraft_types(), duplicate designators are preserved so
    the search endpoint can surface every variant (e.g. all PA-28-181 models
    that share the P28A ICAO code). manufacturer and model are kept separate
    so callers can pre-fill form fields for the exact selected variant rather
    than an arbitrary one sharing the same ICAO code.
    """
    path = os.path.join(os.path.dirname(__file__), "data", "aircraft_types.csv")
    result: list[tuple[str, str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    try:
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                des = row.get("type_designator", "").strip().upper()
                mfr = row.get("manufacturer", "").strip()
                model = row.get("model", "").strip()
                name = f"{mfr} {model}".strip()
                if des and (des, name) not in seen:
                    result.append((des, name, mfr, model))
                    seen.add((des, name))
    except OSError as exc:
        _log.warning("aircraft_types.csv not found: %s", exc)
    return result


@functools.lru_cache(maxsize=1)
def _load_aircraft_type_engine_data() -> dict[str, tuple[int, str]]:
    """Return {type_designator: (engine_count, engine_type)} from aircraft_types.csv.

    For designators with multiple rows (variants), uses data from the first row.
    """
    path = os.path.join(os.path.dirname(__file__), "data", "aircraft_types.csv")
    result: dict[str, tuple[int, str]] = {}
    try:
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                des = row.get("type_designator", "").strip().upper()
                if not des or des in result:
                    continue
                try:
                    ec = int(row.get("engine_count", "1"))
                except ValueError:
                    ec = 1
                et = row.get("engine_type", "").strip()
                result[des] = (ec, et)
    except OSError as exc:
        _log.warning("aircraft_types.csv not found: %s", exc)
    return result


def get_aircraft_type_engine_info(icao_code: str) -> tuple[int, str] | None:
    """Return (engine_count, engine_type) for the given ICAO code, or None."""
    return _load_aircraft_type_engine_data().get(icao_code.strip().upper())


@functools.lru_cache(maxsize=1)
def _build_model_name_prefix_lookup() -> dict[str, str]:
    """Return {compact_first_word_of_model: icao_code} for resolve_aircraft_type_icao fallback.

    Enables matching pilot-logbook type strings like "DR401" or "PA28-161 TDI"
    against ICAO codes like "DR40" or "P28A" via the CSV model-name column.
    """
    path = os.path.join(os.path.dirname(__file__), "data", "aircraft_types.csv")
    result: dict[str, str] = {}
    try:
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                des = row.get("type_designator", "").strip().upper()
                model = row.get("model", "").strip()
                if not des or not model:
                    continue
                first_word = model.split()[0]
                key = first_word.replace("-", "").replace(" ", "").upper()
                if key and key not in result:
                    result[key] = des
    except OSError as exc:
        _log.warning("aircraft_types.csv not found: %s", exc)
    return result


@functools.lru_cache(maxsize=1)
def _sorted_model_prefix_keys() -> list[str]:
    """Keys of _build_model_name_prefix_lookup(), longest-first.

    Cached separately from the lookup dict itself: found by fuzzing that
    resolve_aircraft_type_icao() re-sorted these ~1-2k keys on *every* call
    that reaches the fallback branch (i.e. almost every call — an exact ICAO
    code is rarely what a user types or a logbook CSV column holds), even
    though the lookup dict underneath never changes between calls.
    """
    return sorted(_build_model_name_prefix_lookup(), key=len, reverse=True)


@functools.lru_cache(maxsize=4096)
def resolve_aircraft_type_icao(aircraft_type: str | None) -> str | None:
    """Return the matching ICAO type designator for *aircraft_type*, or None.

    Cached: a pure function of the text over static type data, and a
    "make model variant" text that only the word-by-word step below
    resolves walks every model-name key first (~2 ms) — the landing
    recency resolves each recent flight's type on every dashboard view."""
    if not aircraft_type:
        return None
    types = _load_aircraft_types()
    norm = aircraft_type.strip().upper()
    if norm in types:
        return norm
    # Try stripping hyphens and spaces (e.g. "PA-28" → "PA28")
    compact = norm.replace("-", "").replace(" ", "")
    if compact in types:
        return compact
    # Try matching against the first word of each CSV model name (longest key wins).
    # e.g. "DR401" startswith "DR401" (from "DR-401 135CDI") → DR40
    #      "PA28161TDI" startswith "PA28161" (from "PA-28-161 Cherokee…") → P28A
    # Guard: reject if the unmatched tail starts with a digit — that signals a
    # different model number (e.g. "C172RG" wrongly matching key "C17").
    prefix_lookup = _build_model_name_prefix_lookup()
    for key in _sorted_model_prefix_keys():
        if len(key) < 4:
            break  # keys are sorted longest-first; stop once they're too short
        if compact.startswith(key):
            tail = compact[len(key) :]
            if tail and tail[0].isdigit():
                continue  # "C172RG" matching "C17" — tail "2RG" starts with digit
            return prefix_lookup[key]
    # Word by word, for a "make model variant" text such as a managed
    # aircraft's "ROBIN DR-401 155CDI" (Flight.display_aircraft_type): the
    # manufacturer in front breaks the match above, and the engine variant
    # after the model ("155CDI") trips its digit guard. A word matching a
    # model name's first word exactly ("DR-401" → DR40) settles it. Only
    # words with a digit, so a manufacturer or a common word can't match.
    for word in norm.split():
        key = word.replace("-", "")
        if len(key) >= 4 and any(c.isdigit() for c in key) and key in prefix_lookup:
            return prefix_lookup[key]
    return None


# EASA aeroplane class ratings that landing recency (FCL.060(b)) counts by
# class rather than by type. Anything else — turboprops, jets, helicopters,
# gyrocopters, electric — is counted per ICAO type, the stricter reading.
AIRCRAFT_CLASS_SEP_LAND = "sep_land"
AIRCRAFT_CLASS_SEP_SEA = "sep_sea"
AIRCRAFT_CLASS_MEP_LAND = "mep_land"
AIRCRAFT_CLASS_MEP_SEA = "mep_sea"


@functools.lru_cache(maxsize=1)
def _load_aircraft_classes() -> dict[str, str]:
    """{type_designator: class} for the piston aeroplanes rated by class.

    From the ICAO data's description and engines: one piston engine is SEP,
    two are MEP; a seaplane is the "sea" class, a landplane or an amphibian
    (flown mostly from land) the "land" one. The data can't tell a touring
    motor glider from an aeroplane, so a TMG is counted as SEP (land)."""
    path = os.path.join(os.path.dirname(__file__), "data", "aircraft_types.csv")
    result: dict[str, str] = {}
    try:
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                des = row.get("type_designator", "").strip().upper()
                if not des or des in result or row.get("engine_type") != "Piston":
                    continue
                sea = row.get("description") == "SeaPlane"
                if row.get("description") not in ("LandPlane", "Amphibian", "SeaPlane"):
                    continue
                engines = row.get("engine_count", "").strip()
                if engines == "1":
                    result[des] = (
                        AIRCRAFT_CLASS_SEP_SEA if sea else AIRCRAFT_CLASS_SEP_LAND
                    )
                elif engines == "2":
                    result[des] = (
                        AIRCRAFT_CLASS_MEP_SEA if sea else AIRCRAFT_CLASS_MEP_LAND
                    )
    except OSError as exc:
        _log.warning("aircraft_types.csv not found: %s", exc)
    return result


def aircraft_class_for_icao(icao: str | None) -> str | None:
    """The EASA class (AIRCRAFT_CLASS_*) recency counts *icao* under, or
    None when it is counted per type."""
    return _load_aircraft_classes().get((icao or "").strip().upper())


@functools.lru_cache(maxsize=1)
def _load_airport_names() -> dict[str, str]:
    """Return {ICAO ident: airport name} for all airports in airports.csv."""
    path = os.path.join(os.path.dirname(__file__), "data", "airports.csv")
    result: dict[str, str] = {}
    try:
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                ident = row.get("ident", "").strip()
                name = row.get("name", "").strip()
                if ident and name:
                    result[ident] = name
    except OSError as exc:
        _log.warning("airports.csv not found: %s", exc)
    return result


@functools.lru_cache(maxsize=1)
def _load_airport_geo() -> dict[str, dict[str, Any]]:
    """Return {ICAO ident: {lat, lon, elevation_ft, country, region, name}}
    for all airports in airports.csv that have coordinates. Used by the
    pilot flight-statistics report (distance, farthest points, elevation
    extremes) — kept separate from _load_airport_names() since most callers
    only need the name."""
    path = os.path.join(os.path.dirname(__file__), "data", "airports.csv")
    result: dict[str, dict[str, Any]] = {}
    try:
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                ident = row.get("ident", "").strip()
                lat_raw = row.get("latitude_deg", "").strip()
                lon_raw = row.get("longitude_deg", "").strip()
                if not ident or not lat_raw or not lon_raw:
                    continue
                try:
                    lat = float(lat_raw)
                    lon = float(lon_raw)
                except ValueError:
                    continue
                elev_raw = row.get("elevation_ft", "").strip()
                result[ident] = {
                    "lat": lat,
                    "lon": lon,
                    "elevation_ft": float(elev_raw) if elev_raw else None,
                    "country": row.get("iso_country", "").strip(),
                    "region": row.get("iso_region", "").strip(),
                    "name": row.get("name", "").strip(),
                }
    except OSError as exc:
        _log.warning("airports.csv not found: %s", exc)
    return result


_EARTH_RADIUS_NM = 3440.065


def haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two points, in nautical miles."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(dlambda / 2) ** 2
    )
    return _EARTH_RADIUS_NM * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


_alog = logging.getLogger("openhangar.activity")


def as_utc(value: datetime) -> datetime:
    """A stored timestamp as an aware UTC datetime.

    SQLite returns naive values for timezone-aware columns; PostgreSQL returns
    aware ones. Comparing the two would raise, so normalise before comparing.
    """
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _sl(value: object) -> str:
    """Sanitize a value for log output — strips CR/LF to prevent log injection (CWE-117)."""
    return str(value).replace("\r\n", "").replace("\n", "").replace("\r", "")


def activity(event: str, **fields: object) -> None:
    """Emit a structured [ACTIVITY] log entry with user_id and ip automatically included."""
    from flask import request, session

    uid = session.get("user_id", "")
    ip = request.remote_addr or ""
    parts = [f"[ACTIVITY] {event}", f"user_id={_sl(uid)}", f"ip={_sl(ip)}"]
    parts.extend(f"{k}={_sl(v)}" for k, v in fields.items())
    _alog.info(" ".join(parts))


def _converter_tenant_id() -> int | None:
    """The signed-in user's hangar while URLs are matched (None otherwise)."""
    membership = current_membership() if session.get("user_id") else None
    return int(membership.tenant_id) if membership is not None else None


# Name of the per-request cache of AircraftRefConverter.to_url results on g.
AIRCRAFT_URL_REFS = "_aircraft_url_refs"


class AircraftRefConverter(BaseConverter):
    """URL converter for the ``aircraft_id`` slot: accepts either the numeric
    primary key (unchanged, always works) or the aircraft's registration
    (e.g. ``OO-GRN``), so routes like ``/aircraft/<aircraft_id>/flights``
    also resolve ``/aircraft/OO-GRN/flights``.

    Authorization is unaffected: this only resolves the URL segment to a
    primary key (or the reverse, for link generation) — every view still
    does its own tenant-scoped lookup exactly as before, so a registration
    belonging to another tenant 404s the same way a wrong numeric id does.

    Registrations containing '/' or spaces (rare, but not forbidden by the
    model) are sanitized the same way upload filenames already are
    elsewhere in this blueprint; such an aircraft simply isn't reachable via
    its pretty URL (only via the numeric id, which always works).
    """

    regex = r"[^/]+"

    def to_python(self, value: str) -> int:
        if value.isdigit():
            if int(value) > DB_INT_MAX:
                raise ValidationError()
            return int(value)

        from models import Aircraft, db

        needle = value.upper()
        ac = (
            Aircraft.query.filter(
                db.func.upper(
                    db.func.replace(
                        db.func.replace(Aircraft.registration, "/", "-"), " ", "-"
                    )
                )
                == needle
            )
            # The same registration can exist in several hangars (each demo
            # slot has OO-PNH): the signed-in user's own hangar comes first.
            .order_by(
                db.case((Aircraft.tenant_id == _converter_tenant_id(), 0), else_=1),
                Aircraft.id,
            )
            .first()
        )
        if ac is None:
            raise ValidationError()
        return int(ac.id)

    def to_url(self, value: Any) -> str:
        if isinstance(value, str) and not value.isdigit():
            return super().to_url(value)

        # A page links to the same few aircraft hundreds of times (the fleet
        # log: several links per flight), so each id's URL segment is built
        # once per request. models drops this cache whenever a registration
        # changes, so a link made after a rename uses the new one.
        cache: dict[int, str] = g.setdefault(AIRCRAFT_URL_REFS, {})
        key = int(value)
        if key not in cache:
            from models import Aircraft, db

            ac = db.session.get(Aircraft, key)
            reg = ac.registration if ac and ac.registration else str(value)
            cache[key] = super().to_url(reg.replace("/", "-").replace(" ", "-"))
        return cache[key]


def login_required(f: Callable[..., Any]) -> Callable[..., Any]:
    """Redirect unauthenticated users to the login page."""

    @functools.wraps(f)
    def decorated(*args: Any, **kwargs: Any) -> Any:
        if not session.get("user_id"):
            return redirect(url_for("auth.login"))
        return f(*args, **kwargs)

    return decorated


def require_instance_admin(f: Callable[..., Any]) -> Callable[..., Any]:
    """Abort 403 unless the current user is the instance admin."""

    @functools.wraps(f)
    def decorated(*args: Any, **kwargs: Any) -> Any:
        from models import User, db

        user_id = session.get("user_id")
        if not user_id:
            return redirect(url_for("auth.login"))
        user = db.session.get(User, user_id)
        if not user or not user.is_instance_admin:
            abort(403)
        return f(*args, **kwargs)

    return decorated


def current_membership() -> Any:
    """The signed-in user's TenantUser row (or None), looked up once per request.

    Role, grant and tenant checks run many times in one request (decorators,
    helpers, the template context): this keeps them to one query. The cache
    lives on flask.g, so every new request reads the current row — a role or
    grant change applies from the next request on, never later.
    """
    from flask import g
    from models import TenantUser

    user_id = session.get("user_id")
    if not user_id:
        return None
    tenant_id = g.get("authenticated_tenant_id")
    cache_key = (user_id, tenant_id)
    cached = g.get("_oh_membership")
    if cached is not None and cached[0] == cache_key:
        return cached[1]
    query = TenantUser.query.filter_by(user_id=user_id)
    if tenant_id is not None:
        query = query.filter_by(tenant_id=tenant_id)
    tu = query.order_by(
        (TenantUser.access_scope != "full").asc(), TenantUser.tenant_id
    ).first()
    g._oh_membership = (cache_key, tu)
    return tu


def current_user_role() -> str | None:
    """Return the Role of the current user in their tenant, or None."""
    tu = current_membership()
    return tu.role if tu else None


def read_setting(key: str, prefetched: dict[str, Any] | None = None) -> Any:
    """The AppSetting *key* (None when absent) — from *prefetched* (the
    settings a caller loaded together, absent ones simply not in it) when
    given."""
    from models import AppSetting, db  # pyright: ignore[reportMissingImports]

    if prefetched is not None:
        return prefetched.get(key)
    return db.session.get(AppSetting, key)


def prefetch_settings(keys: list[str]) -> dict[str, Any]:
    """These AppSettings by key, in one query (absent ones left out)."""
    from models import AppSetting  # pyright: ignore[reportMissingImports]

    return {s.key: s for s in AppSetting.query.filter(AppSetting.key.in_(keys))}


def check_update_available(prefetched: dict[str, Any] | None = None) -> bool:
    """Return True when a newer release is available than the running instance.

    Reads the ``update_available`` AppSetting written by the background
    version-check service (computed once per check cycle, not per request).
    Falls back to a live comparison against ``latest_version`` if the flag has
    not been written yet (fresh install before the first background check).
    Returns False on any error.  Must be called inside a request (or
    application) context. *prefetched*: see read_setting.
    """
    try:
        flag = read_setting("update_available", prefetched)
        if flag is not None:
            return bool(flag.value == "true")

        # Fallback for fresh installs: compute from latest_version directly.
        from packaging.version import Version  # pyright: ignore[reportMissingImports]

        current = os.environ.get("OPENHANGAR_VERSION", "development")
        if current == "development":
            return False
        latest_s = read_setting("latest_version", prefetched)
        latest = latest_s.value if latest_s else None
        return bool(latest and Version(latest) > Version(current))
    except Exception:  # noqa: BLE001 -- cosmetic nav-badge hint, degrade to "no update" on any error
        return False


def check_legacy_logbook_data(prefetched: dict[str, Any] | None = None) -> bool:
    """Return True when pre-unification logbook/crew data was preserved
    but not migrated during the ``flight_crew``/``pilot_logbook_entries``
    table removal.

    Reads the ``legacy_logbook_data_present`` AppSetting written by the
    Alembic migration that dropped those two tables — set only when either
    table still had rows at upgrade time (both tables are dropped outright,
    with no flag set, when they were already empty). Returns False on any
    error. Must be called inside a request (or application) context.
    *prefetched*: see read_setting.
    """
    try:
        flag = read_setting("legacy_logbook_data_present", prefetched)
        return bool(flag is not None and flag.value == "true")
    except Exception:  # noqa: BLE001 -- cosmetic nav-badge hint, degrade to "no legacy data" on any error
        return False


# "Show all" on the logbook lists: at most this many rows in one page (a
# lifetime of flights rendered at once froze browsers and the worker); the
# export has them all.
SHOW_ALL_LIMIT = 2000


def capped_rows(query: Any) -> tuple[list[Any], bool]:
    """The query's rows up to SHOW_ALL_LIMIT, and whether there were more."""
    rows = query.limit(SHOW_ALL_LIMIT + 1).all()
    return rows[:SHOW_ALL_LIMIT], len(rows) > SHOW_ALL_LIMIT


def cross_site_request() -> bool:
    """Whether the browser says this request comes from another site
    (Sec-Fetch-Site). Sign-out, language and theme are links (GET), so they
    ignore such requests: another site could otherwise trigger them."""
    return request.headers.get("Sec-Fetch-Site") == "cross-site"


def absolute_url(endpoint: str, **values: Any) -> str:
    """An absolute link to `endpoint`, for e-mails and links people copy.
    Built from OPENHANGAR_INSTANCE_URL when set: the request's own host
    comes from its Host / X-Forwarded-Host headers, which a client can set
    when the app is reachable without a proxy that overwrites them, and the
    link would then point to another site."""
    instance_url = os.environ.get("OPENHANGAR_INSTANCE_URL", "").strip().rstrip("/")
    if instance_url:
        return instance_url + url_for(endpoint, **values)
    return url_for(endpoint, _external=True, **values)


def attachment_disposition(filename: str) -> str:
    """A Content-Disposition header for downloading `filename` as is: an
    ASCII fallback (quotes, backslashes and control characters dropped) and
    the exact name in RFC 5987 form. A registration in a file name used to
    go in raw, so a quote or a non-Latin-1 character broke the header."""
    from urllib.parse import quote

    fallback = (
        "".join(
            c for c in filename.encode("ascii", "ignore").decode() if c.isprintable()
        ).translate({ord('"'): None, ord("\\"): None})
        or "download"
    )
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename)}"


def flag_arg(name: str) -> bool:
    """An on/off query parameter: absent, "" or "0" is off, "1" is on, and
    anything else is a bad request (400) rather than silently "off" — the
    page then never answers a tampered value as if it were valid."""
    value = request.args.get(name)
    if value in (None, "", "0"):
        return False
    if value == "1":
        return True
    return abort(400)


def require_role(*roles: str) -> Callable[..., Any]:
    """Decorator: abort 403 if the current user's role is not in *roles*."""

    def decorator(f: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(f)
        def decorated(*args: Any, **kwargs: Any) -> Any:
            if current_user_role() not in roles:
                abort(403)
            return f(*args, **kwargs)

        return decorated

    return decorator


def require_pilot_access(f: Callable[..., Any]) -> Callable[..., Any]:
    """Decorator: abort 403 unless the user has pilot access.

    Pilot access is granted by ADMIN/OWNER/PILOT/STUDENT/INSTRUCTOR role,
    or by the per-user is_pilot capability flag.
    """

    @functools.wraps(f)
    def decorated(*args: Any, **kwargs: Any) -> Any:
        if has_pilot_access():
            return f(*args, **kwargs)
        return abort(403)

    return decorated


def has_pilot_access() -> bool:
    """Whether the signed-in user has pilot access (see require_pilot_access)."""
    from models import Role

    role = current_user_role()
    if role in (Role.ADMIN, Role.OWNER, Role.PILOT, Role.STUDENT, Role.INSTRUCTOR):
        return True
    membership = current_membership()
    if membership is None:
        return False
    if membership.access_scope != "full":
        # Restricted accounts never get the is_pilot flag's access; a
        # personal logbook grants only its allowlisted own-entry pages.
        return bool(membership.access_scope == "logbook")
    return bool(membership.is_pilot)


def is_view_only(user_id: int, tenant_id: int) -> bool:
    """Whether this hangar's admins made the user read-only in it.

    The flag belongs to the membership: another hangar the account belongs to
    neither sets it nor inherits it. No membership there: not read-only.
    """
    from models import TenantUser, db

    membership = db.session.get(TenantUser, (user_id, tenant_id))
    return bool(membership is not None and membership.view_only)


def require_maint_access(f: Callable[..., Any]) -> Callable[..., Any]:
    """Decorator: abort 403 unless the user has maintenance access.

    Maintenance access is granted by ADMIN/OWNER/MAINTENANCE/INSTRUCTOR role,
    or by the per-user is_maintenance capability flag.
    """

    @functools.wraps(f)
    def decorated(*args: Any, **kwargs: Any) -> Any:
        from models import Role

        role = current_user_role()
        if role in (Role.ADMIN, Role.OWNER, Role.MAINTENANCE, Role.INSTRUCTOR):
            return f(*args, **kwargs)
        membership = current_membership()
        if (
            membership is not None
            and membership.access_scope == "full"
            and membership.is_maintenance
        ):
            return f(*args, **kwargs)
        return abort(403)

    return decorated


def tenant_pilots(tenant_id: int) -> list[tuple[int, str]]:
    """``(user_id, label)`` for the active users in *tenant_id* with pilot
    access (same rule as ``require_pilot_access``: a pilot-capable role or
    the ``is_pilot`` flag), sorted case-insensitively by label.

    The label is the user's display name; when two pilots share one, both
    get their e-mail local part appended so every label is unique and a
    picked suggestion maps back to exactly one account.
    """
    from models import Role, TenantUser, User, db
    from sqlalchemy import or_  # pyright: ignore[reportMissingImports]

    pilot_roles = (Role.ADMIN, Role.OWNER, Role.PILOT, Role.STUDENT, Role.INSTRUCTOR)
    users = (
        db.session.query(User)
        .join(TenantUser, TenantUser.user_id == User.id)
        .filter(TenantUser.tenant_id == tenant_id, TenantUser.access_scope == "full")
        .filter(User.is_active.is_(True))
        .filter(or_(TenantUser.role.in_(pilot_roles), TenantUser.is_pilot.is_(True)))
        .all()
    )
    name_counts: dict[str, int] = defaultdict(int)
    for u in users:
        name_counts[u.display_name.casefold()] += 1
    labelled = [
        (
            u.id,
            f"{u.display_name} ({u.email.split('@')[0]})"
            if name_counts[u.display_name.casefold()] > 1
            else u.display_name,
        )
        for u in users
    ]
    return sorted(labelled, key=lambda p: p[1].casefold())


def tenant_pilot_names(tenant_id: int) -> list[str]:
    """Plain display names of ``tenant_pilots`` — type-ahead suggestions for
    free-text crew name fields that never link to an account (e.g. the
    standalone pilot-logbook entry form's PIC name)."""
    return sorted({label for _uid, label in tenant_pilots(tenant_id)}, key=str.casefold)


def user_can_access_aircraft(aircraft_id: int) -> bool:
    """Return True when the current user may access this aircraft.

    ADMIN and OWNER bypass the check entirely.  Other roles need either a
    UserAllAircraftAccess row (all-planes grant) or a per-aircraft
    UserAircraftAccess row.
    """
    from models import Aircraft, Role, UserAircraftAccess, UserAllAircraftAccess, db

    tu = current_membership()
    aircraft = db.session.get(Aircraft, aircraft_id)
    if (
        tu is None
        or tu.access_scope != "full"
        or aircraft is None
        or aircraft.tenant_id != tu.tenant_id
    ):
        return False
    role = tu.role
    if role in (Role.ADMIN, Role.OWNER):
        return True
    uid = tu.user_id
    if (
        tu
        and UserAllAircraftAccess.query.filter_by(
            user_id=uid, tenant_id=tu.tenant_id
        ).first()
    ):
        return True
    return (
        UserAircraftAccess.query.filter_by(user_id=uid, aircraft_id=aircraft_id).first()
        is not None
    )


def accessible_aircraft(
    tenant_id: int, include_archived: bool = False, *, preload_status: bool = False
) -> Any:
    """Return a query of Aircraft the current user is allowed to see.

    ADMIN and OWNER see every aircraft in the tenant.  A user with a
    UserAllAircraftAccess row for the tenant also sees all aircraft.
    Other roles see only aircraft granted via UserAircraftAccess.

    Archived aircraft are excluded unless include_archived is True — pass it
    for views that must keep showing an archived aircraft's history.
    """
    from models import Aircraft, Role, UserAircraftAccess, UserAllAircraftAccess

    base = Aircraft.query.filter_by(tenant_id=tenant_id).order_by(Aircraft.registration)
    if preload_status:
        from sqlalchemy.orm import selectinload

        base = base.options(
            selectinload(Aircraft.components),  # type: ignore[arg-type]
            selectinload(Aircraft.snags),  # type: ignore[arg-type]
        )
    membership = current_membership()
    if (
        membership is None
        or membership.access_scope != "full"
        or membership.tenant_id != tenant_id
    ):
        from sqlalchemy import false

        return base.filter(false())
    if not include_archived:
        base = base.filter(Aircraft.archived_at.is_(None))
    role = membership.role
    if role in (Role.ADMIN, Role.OWNER):
        return base
    uid = membership.user_id
    if UserAllAircraftAccess.query.filter_by(user_id=uid, tenant_id=tenant_id).first():
        return base
    ids = [
        row.aircraft_id
        for row in (
            UserAircraftAccess.query.filter_by(user_id=uid)
            .with_entities(UserAircraftAccess.aircraft_id)
            .all()
        )
    ]
    if not ids:
        from sqlalchemy import false

        return base.filter(false())
    return base.filter(Aircraft.id.in_(ids))


def compute_aircraft_statuses(
    aircraft_list: Any,
    triggers: Any,
    hobbs_by_id: Any,
    landings_by_id: Any = None,
    flight_hours_by_id: Any = None,
    *,
    component_infos: dict[int, list[dict[str, Any]]] | None = None,
) -> dict[int, str]:
    """Return {aircraft_id: 'grounded'|'overdue'|'due_soon'|'ok'} for every aircraft.

    Grounded (expired insurance or unresolved grounding snag) takes priority.
    Among maintenance: overdue > due_soon > ok — maintenance triggers,
    component TBO / calendar life limits, and expiring insurance all count.

    ``landings_by_id``/``flight_hours_by_id`` default to an empty mapping —
    callers that don't (yet) pass them just get 'ok' from any landings- or
    flight-hours-basis trigger, same as passing no ``hobbs_by_id`` entry
    does for engine-hours-basis ones.
    """
    from services.component_limits import fleet_limit_statuses

    if landings_by_id is None:
        landings_by_id = {}
    if flight_hours_by_id is None:
        flight_hours_by_id = {}

    by_aircraft = defaultdict(list)
    for t in triggers:
        by_aircraft[t.aircraft_id].append(t)
    limit_status_by_ac = fleet_limit_statuses(aircraft_list, infos=component_infos)

    result = {}
    for ac in aircraft_list:
        if ac.is_grounded:
            result[ac.id] = "grounded"
            continue
        hobbs = hobbs_by_id.get(ac.id)
        landings = landings_by_id.get(ac.id)
        flight_hours = flight_hours_by_id.get(ac.id)
        statuses = [
            t.status(
                current_engine_hours=hobbs,
                current_landings=landings,
                current_flight_hours=flight_hours,
            )
            for t in by_aircraft.get(ac.id, [])
        ]
        statuses.append(limit_status_by_ac.get(ac.id, "ok"))
        ins = ac.insurance_status
        if ins == "expiring_soon":
            statuses.append("due_soon")
        if "overdue" in statuses:
            result[ac.id] = "overdue"
        elif "due_soon" in statuses:
            result[ac.id] = "due_soon"
        else:
            result[ac.id] = "ok"
    return result
