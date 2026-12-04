"""GPS log file parsing for aircraft logbook import — Phase 30.

Supported formats:
- GPX 1.1 (SkyDemon, ForeFlight): speed in m/s, UTC timestamps
- Garmin GTN/G1000 CSV: 3-row header, local time + UTC offset, GndSpd in kt
- KML with gx:Track (SkyDemon): lon/lat/alt order, speed derived from consecutive points
"""

from __future__ import annotations

import bisect
import csv
import functools
import io
import itertools
import math
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from xml.etree.ElementTree import ParseError as _ETParseError

import defusedxml.ElementTree as ET  # guards against XML bomb / entity expansion
from services.logbook_duration import round_hours, round_seconds

# ── Constants ─────────────────────────────────────────────────────────────────

_MS_TO_KT = 1.94384  # m/s → knots
_FT_TO_M = 0.3048  # ft → metres
_KM_PER_NM = 1.852  # km per nautical mile

_FLIGHT_SPEED_KT = 30.0  # sustained above this → airborne
_GROUND_MOVE_KT = 5.0  # above this (but not 30kt for 30s) → ground movement
_FLIGHT_SUSTAIN_S = 30.0  # seconds above 30kt required to classify as "flight"
_SEGMENT_GAP_S = 300.0  # 5 min of slow speed or time gap → segment break
_MAX_ICAO_DIST_KM = 5.0  # max distance for nearest-airport match
_MAX_TRACK_POINTS = 500  # downsample threshold for GeoJSON storage
# Points read from one file at most (S08): 10 hours at 10 points a second is
# 360 000. Checked while reading, so a crafted file never builds more.
_MAX_POINTS_PER_FILE = 500_000


def _check_point_budget(count: int) -> None:
    if count > _MAX_POINTS_PER_FILE:
        from flask_babel import (  # pyright: ignore[reportMissingImports]
            format_number,
            gettext,
        )

        raise ValueError(
            gettext(
                "This GPS file has too many points to import (more than "
                "%(n)s). Split the recording into several files.",
                n=format_number(_MAX_POINTS_PER_FILE),
            )
        )


# How many days from a GPS segment's date a hand-entered logbook date may be
# off (a typo) and the flight still be offered as its possible match.
NEAR_DATE_DAYS = 2
# How far a GPS segment may start before / end after a logbook flight's
# block times and still be part of what that flight records.
_LOGGED_WINDOW_TOLERANCE = timedelta(minutes=15)

# ── Data structures ───────────────────────────────────────────────────────────


@dataclass
class TrackPoint:
    lat: float
    lon: float
    alt_m: float
    speed_kt: float
    utc_dt: datetime  # always timezone-aware UTC


@dataclass
class FlightSegment:
    trackpoints: list[TrackPoint]
    block_off_utc: datetime
    takeoff_utc: datetime | None
    landing_utc: datetime | None
    block_on_utc: datetime
    departure_icao: str | None
    arrival_icao: str | None
    flight_time_raw_h: float  # block_on − block_off in decimal hours
    flight_time_rounded_h: float  # rounded to tenths of an hour
    track_geojson: dict[str, Any]  # GeoJSON Feature
    landing_count: int
    is_ground_only: bool  # True when no airborne portion detected
    hint_departure_icao: str | None
    hint_arrival_icao: str | None
    # Set when the segment joins several flights logged as one (see
    # merge_segments_logged_as_one): their summed airborne time, which the
    # takeoff-to-landing span would overstate by the time on the ground.
    airborne_raw_h: float | None = None


@dataclass
class LoggedFlightWindow:
    """A logbook flight's block span and route (UTC), used to recognise GPS
    segments that it records as a single flight."""

    start_utc: datetime
    end_utc: datetime
    departure_icao: str | None
    arrival_icao: str | None


@dataclass
class ParsedGpsFile:
    trackpoints: list[TrackPoint]
    format: str  # "gpx" | "kml" | "garmin_csv"
    source_filename: str
    classification: str  # "flight" | "ground_movement" | "empty"
    hint_departure_icao: str | None
    hint_arrival_icao: str | None
    device_id: str | None = None  # avionics unit identifier (e.g. Garmin system_id)


# ── Airport database ──────────────────────────────────────────────────────────


_NOT_FOR_AEROPLANES = {"heliport", "closed", "balloonport"}


@functools.lru_cache(maxsize=1)
def _load_airports() -> dict[str, tuple[float, float]]:
    """Load app/data/airports.csv once. Returns {icao: (lat, lon)}.

    Only 4-letter ICAO codes are included, and only places an aeroplane
    lands: not heliports, closed fields or balloon ports — a heliport's
    reference point can be closer to an airport's runway than the airport's
    own (Oostende Heliport EBNH, 1.6 km from EBOS), so it would name the
    wrong field. Returns an empty dict if the data file is missing (ICAO
    lookup will return None for all queries).
    """
    data_path = os.path.join(os.path.dirname(__file__), "..", "data", "airports.csv")
    airports: dict[str, tuple[float, float]] = {}

    if os.path.exists(data_path):
        with open(data_path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                ident = row.get("ident", "").strip()
                if not re.match(r"^[A-Z]{4}$", ident):
                    continue
                if row.get("type", "") in _NOT_FOR_AEROPLANES:
                    continue
                try:
                    lat = float(row["latitude_deg"])
                    lon = float(row["longitude_deg"])
                except (ValueError, KeyError):
                    continue
                airports[ident] = (lat, lon)

    return airports


def _reset_airports_cache() -> None:
    """Reset the airport cache (for testing)."""
    _load_airports.cache_clear()


# ── Haversine ─────────────────────────────────────────────────────────────────


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometres."""
    R = 6371.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    )
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


# ── Format detection ──────────────────────────────────────────────────────────


# File name extensions a GPS upload may have. ".bin": SkyDemon for Android
# exports its GPX and KML as "….gpx.bin" / "….kml.bin" — what's inside
# decides (detect_format).
GPS_UPLOAD_EXTENSIONS = (".gpx", ".kml", ".csv", ".bin")


def _xml_root_name(text: str) -> str:
    """The name of an XML document's first element, past its declaration,
    comments and doctype ("" when there's none). A plain left-to-right scan
    rather than a regular expression: one with nested repeats over those
    parts backtracks exponentially on crafted input (CodeQL py/redos)."""
    pos, end = 0, len(text)
    while True:
        while pos < end and text[pos].isspace():
            pos += 1
        if text.startswith("<?", pos):
            close = text.find("?>", pos + 2)
            skip = 2
        elif text.startswith("<!--", pos):
            close = text.find("-->", pos + 4)
            skip = 3
        elif text.startswith("<!", pos):
            close = text.find(">", pos + 2)
            skip = 1
        elif text.startswith("<", pos):
            start = pos = pos + 1
            while pos < end and (text[pos].isalnum() or text[pos] in "_:.-"):
                pos += 1
            return text[start:pos]
        else:
            return ""
        if close < 0:
            return ""
        pos = close + skip


def is_gps_upload_name(filename: str) -> bool:
    """Whether *filename*'s extension is one a GPS upload may have."""
    return os.path.splitext(filename.lower())[1] in GPS_UPLOAD_EXTENSIONS


# A Garmin data log row: "2026-05-18, 21:38:31,  +02:00, ...".
_GARMIN_ROW_RE = re.compile(r"\d{4}-\d{2}-\d{2},\s*\d{2}:\d{2}:\d{2},")


def detect_format(data: bytes, filename: str) -> str:
    """Return "gpx", "kml", or "garmin_csv". Raise ValueError for unknown format.

    By extension for .gpx / .kml / .csv; otherwise (e.g. SkyDemon's
    ".gpx.bin") by content — an XML document whose root element is <gpx>
    or <kml>."""
    ext = os.path.splitext(filename.lower())[1]
    if ext == ".gpx":
        return "gpx"
    if ext == ".kml":
        return "kml"
    if ext == ".csv":
        lines = data.decode("utf-8-sig", errors="replace").splitlines()
        if lines and lines[0].startswith("#airframe_info"):
            return "garmin_csv"
        if any(_GARMIN_ROW_RE.match(line) for line in lines[:10]):
            # Rows of a Garmin data log without its header: a fragment the
            # logger writes while powering up or down — seconds to a few
            # minutes, usually without a GPS position, never a flight.
            raise ValueError(
                f"{filename!r} is a fragment of a Garmin data log without its "
                "header (written while the logger was powering up or down) — "
                "nothing to import."
            )
    else:
        head = data[:4096].decode("utf-8-sig", errors="replace")
        root = _xml_root_name(head).rsplit(":", 1)[-1].lower()
        if root in ("gpx", "kml"):
            return root
    if filename.lower().endswith(".flightlog.bin"):
        raise ValueError(
            f"{filename!r} is SkyDemon's own log format — export the track "
            "as GPX (….gpx.bin) or KML from SkyDemon instead."
        )
    raise ValueError(f"Unsupported GPS file format: {filename!r}")


# ── File classification ───────────────────────────────────────────────────────


def classify_track(trackpoints: list[TrackPoint]) -> str:
    """Return "flight", "ground_movement", or "empty"."""
    if not trackpoints:
        return "empty"

    max_speed = max(tp.speed_kt for tp in trackpoints)
    if max_speed <= _GROUND_MOVE_KT:
        return "empty"

    # Check for sustained window above 30kt
    fast_window_s = 0.0
    for prev, tp in itertools.pairwise(trackpoints):
        if tp.speed_kt > _FLIGHT_SPEED_KT:
            dt = (tp.utc_dt - prev.utc_dt).total_seconds()
            fast_window_s += max(0.0, dt)
            if fast_window_s >= _FLIGHT_SUSTAIN_S:
                return "flight"
        else:
            fast_window_s = 0.0

    return "ground_movement"


# ── GPX parser ────────────────────────────────────────────────────────────────


def _extract_icao_hints(text: str) -> tuple[str | None, str | None]:
    """Extract departure and arrival ICAO codes from a track name string."""
    icao_matches = re.findall(r"\b([A-Z]{4})\b", text)
    dep = icao_matches[0] if len(icao_matches) >= 1 else None
    arr = icao_matches[-1] if len(icao_matches) >= 2 else None
    return dep, arr


def _parse_xml_up_to_error(text: str) -> Any:
    """The XML document's root element — or, when the document breaks off
    (seen on real GPX exports missing their closing </gpx> tag), what was
    read of it before the error. Raises the parse error when nothing was."""
    try:
        return ET.fromstring(text)
    except _ETParseError as exc:
        error = exc
    # Read again incrementally, keeping the root element as soon as it's
    # seen; the same error then ends the reading where the document breaks.
    root = None
    try:
        for _event, element in ET.iterparse(
            io.BytesIO(text.encode("utf-8")), events=("start",)
        ):
            if root is None:
                root = element
    except _ETParseError:
        if root is not None:
            return root
    raise error from None


# A jump between two consecutive points implying more than this is a bad
# fix, not flight — no light aircraft flies it, even across a recording gap.
_MAX_PLAUSIBLE_KT = 600.0
# …and covering at least this distance (a stale fix jumps tens of km).
_MIN_JUMP_NM = 0.5
# What's left between two such jumps, if shorter than this, is the bad fix.
_MIN_FIX_RUN_S = 60.0


def _drop_bad_fixes(
    points: list[tuple[float, float, float, float | None, datetime]],
) -> list[tuple[float, float, float, float | None, datetime]]:
    """Points (lat, lon, alt, speed, time) in time order, without the bad
    fixes cameras and phones record while acquiring the GPS signal: no fix
    at all (0°, 0° — often with an unset clock, e.g. a date in another
    month), or a stale last-known position the track then jumps away from
    (seen on GoPro exports: 41 km in one second). The track is cut at every
    implausible jump; pieces under _MIN_FIX_RUN_S are then dropped."""
    ordered = sorted(
        (p for p in points if not (p[0] == 0.0 and p[1] == 0.0)),
        key=lambda p: p[4],
    )
    runs: list[list[tuple[float, float, float, float | None, datetime]]] = []
    for point in ordered:
        if runs:
            prev = runs[-1][-1]
            dt_s = (point[4] - prev[4]).total_seconds()
            dist_nm = _haversine_km(prev[0], prev[1], point[0], point[1]) / _KM_PER_NM
            # Both far and fast: a few metres of jitter between two
            # timestamps a fraction of a second apart (GoPro exports have
            # those) computes as hundreds of knots too.
            jump = dist_nm > _MIN_JUMP_NM and (
                dt_s <= 0 or dist_nm * 3600.0 / dt_s > _MAX_PLAUSIBLE_KT
            )
            if not jump:
                runs[-1].append(point)
                continue
        runs.append([point])
    if len(runs) <= 1:  # no implausible jump: nothing to tell apart
        return ordered
    return [
        p
        for run in runs
        if (run[-1][4] - run[0][4]).total_seconds() >= _MIN_FIX_RUN_S
        for p in run
    ]


# Speed from positions is measured over at least this long: GPS positions
# jitter by a few metres, so point-to-point at 1 Hz turns a parked aircraft's
# noise — or one bad fix — into spurious knots.
_DERIVED_SPEED_SPAN_S = 5.0


def _optional_float(el: Any) -> float | None:
    """The element's number, None when absent, empty or not a finite number."""
    if el is None or not el.text:
        return None
    try:
        value = float(el.text)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _speeds_from_positions(points: list[tuple[float, float, datetime]]) -> list[float]:
    """Ground speed in knots at each (lat, lon, time) point, from the
    distance covered since the latest point at least _DERIVED_SPEED_SPAN_S
    earlier (the previous point when none is that old yet)."""
    speeds: list[float] = []
    j = 0
    for i, (lat, lon, when) in enumerate(points):
        if i == 0:
            speeds.append(0.0)
            continue
        while (
            j + 1 < i
            and (when - points[j + 1][2]).total_seconds() >= _DERIVED_SPEED_SPAN_S
        ):
            j += 1
        k = (
            j
            if (when - points[j][2]).total_seconds() >= _DERIVED_SPEED_SPAN_S
            else i - 1
        )
        dt_s = (when - points[k][2]).total_seconds()
        dist_km = _haversine_km(points[k][0], points[k][1], lat, lon)
        speeds.append(dist_km / _KM_PER_NM * 3600.0 / dt_s if dt_s > 0 else 0.0)
    return speeds


def _parse_gpx(data: bytes, filename: str) -> ParsedGpsFile:
    """Parse GPX 1.1 track. Speed field is in m/s; converted to kt — or,
    when the file has none, derived from the positions."""
    try:
        root = _parse_xml_up_to_error(data.decode("utf-8-sig", errors="replace"))
    except _ETParseError as exc:
        raise ValueError(f"Invalid GPX XML in {filename!r}: {exc}") from exc

    # The namespace the file declares: GPX 1.1, GPX 1.0 (same structure, e.g.
    # ExifTool exports) — or none at all.
    ns = root.tag[1 : root.tag.index("}")] if root.tag.startswith("{") else ""

    def q(name: str) -> str:
        return f"{{{ns}}}{name}" if ns else name

    hint_dep: str | None = None
    hint_arr: str | None = None
    name_el = root.find(f".//{q('name')}")
    if name_el is not None and name_el.text:
        hint_dep, hint_arr = _extract_icao_hints(name_el.text)

    points: list[tuple[float, float, float, float | None, datetime]] = []
    for seen, trkpt in enumerate(root.findall(f".//{q('trkpt')}"), start=1):
        # Every point element counts, kept or not: points without a usable
        # time are still read and checked one by one.
        _check_point_budget(seen)
        try:
            lat = float(trkpt.get("lat", ""))
            lon = float(trkpt.get("lon", ""))
        except (ValueError, TypeError):
            continue

        # A malformed altitude or speed drops that value, not the file (one
        # bad point in a real export used to reject the whole import).
        ele_el = trkpt.find(q("ele"))
        alt_m = _optional_float(ele_el) or 0.0

        speed = _optional_float(trkpt.find(q("speed")))
        speed_kt = speed * _MS_TO_KT if speed is not None else None

        time_el = trkpt.find(q("time"))
        if time_el is None or not time_el.text:
            continue
        try:
            utc_dt = datetime.fromisoformat(time_el.text)
        except ValueError:
            continue

        points.append((lat, lon, alt_m, speed_kt, utc_dt))

    points = _drop_bad_fixes(points)
    # GPX 1.1 has no speed element: many writers (e.g. ExifTool exporting
    # a GoPro's GPS) leave it out — derive it from the positions then.
    if points and all(p[3] is None for p in points):
        speeds = _speeds_from_positions([(p[0], p[1], p[4]) for p in points])
    else:
        speeds = [p[3] or 0.0 for p in points]
    trackpoints = [
        TrackPoint(lat=lat, lon=lon, alt_m=alt_m, speed_kt=kt, utc_dt=when)
        for (lat, lon, alt_m, _speed, when), kt in zip(points, speeds, strict=True)
    ]

    return ParsedGpsFile(
        trackpoints=trackpoints,
        format="gpx",
        source_filename=filename,
        classification=classify_track(trackpoints),
        hint_departure_icao=hint_dep,
        hint_arrival_icao=hint_arr,
    )


# ── Garmin CSV parser ─────────────────────────────────────────────────────────

_VALID_GPS_FIX = {"3D", "3DDiff"}


def _parse_garmin_csv(data: bytes, filename: str) -> ParsedGpsFile:
    """Parse Garmin GTN/G1000 CSV with 3-row header.

    Row 0: #airframe_info metadata
    Row 1: unit labels
    Row 2: column names (Lcl Date, Lcl Time, UTCOfst, Latitude, Longitude, AltMSL, GndSpd, …, GPSfix, …)
    Only rows with GPSfix in {"3D", "3DDiff"} are used.
    Departure ICAO hint is extracted from filename: log_YYMMDD_HHMMSS_ICAO.csv
    """
    text = data.decode("utf-8-sig", errors="replace")
    lines = text.splitlines()

    if len(lines) < 4:
        raise ValueError(f"Garmin CSV too short: {filename!r}")

    # Device ID from #airframe_info header line
    device_id: str | None = None
    _did_match = re.search(r'system_id="([^"]+)"', lines[0])
    if _did_match:
        device_id = _did_match.group(1)

    # Departure ICAO from filename pattern
    hint_dep: str | None = None
    base = os.path.splitext(os.path.basename(filename))[0]
    parts = base.split("_")
    if len(parts) >= 4:
        candidate = parts[-1].strip()
        if re.match(r"^[A-Z]{4}$", candidate):
            hint_dep = candidate

    # Skip rows 0–1 (metadata + units), use row 2 as header
    csv_text = "\n".join(lines[2:])
    reader = csv.DictReader(io.StringIO(csv_text))
    if reader.fieldnames:
        reader.fieldnames = [f.strip() for f in reader.fieldnames]

    trackpoints: list[TrackPoint] = []
    for row in reader:
        gpsfx = row.get("GPSfix", "").strip()
        if gpsfx not in _VALID_GPS_FIX:
            continue

        try:
            lat = float(row["Latitude"].strip())
            lon = float(row["Longitude"].strip())
        except (ValueError, KeyError):
            continue

        try:
            alt_m = float(row["AltMSL"].strip()) * _FT_TO_M
        except (ValueError, KeyError):
            alt_m = 0.0

        try:
            speed_kt = float(row["GndSpd"].strip())
        except (ValueError, KeyError):
            speed_kt = 0.0

        try:
            date_str = row["Lcl Date"].strip()
            time_str = row["Lcl Time"].strip()
            utc_off = row["UTCOfst"].strip()
            local_dt = datetime.fromisoformat(f"{date_str}T{time_str}{utc_off}")
            utc_dt = local_dt.astimezone(UTC)
        except (ValueError, KeyError):
            continue

        trackpoints.append(
            TrackPoint(lat=lat, lon=lon, alt_m=alt_m, speed_kt=speed_kt, utc_dt=utc_dt)
        )
        _check_point_budget(len(trackpoints))

    return ParsedGpsFile(
        trackpoints=trackpoints,
        format="garmin_csv",
        source_filename=filename,
        classification=classify_track(trackpoints),
        hint_departure_icao=hint_dep,
        hint_arrival_icao=None,
        device_id=device_id,
    )


# ── KML parser ────────────────────────────────────────────────────────────────

_KML_NS = "http://www.opengis.net/kml/2.2"
_GX_NS = "http://www.google.com/kml/ext/2.2"


def _parse_kml(data: bytes, filename: str) -> ParsedGpsFile:
    """Parse SkyDemon KML with gx:Track.

    Coordinate order is lon/lat/alt (note: reversed from GPX).
    Speed is derived from consecutive point distance / time delta.
    """
    try:
        root = ET.fromstring(data.decode("utf-8-sig", errors="replace"))
    except _ETParseError as exc:
        raise ValueError(f"Invalid KML XML in {filename!r}: {exc}") from exc

    hint_dep: str | None = None
    hint_arr: str | None = None
    for pm in root.findall(f".//{{{_KML_NS}}}Placemark"):
        name_el = pm.find(f"{{{_KML_NS}}}name")
        if name_el is not None and name_el.text:
            dep, arr = _extract_icao_hints(name_el.text)
            if dep and arr:
                hint_dep, hint_arr = dep, arr
                break

    track_el = root.find(f".//{{{_GX_NS}}}Track")
    if track_el is None:
        raise ValueError(f"No gx:Track element in KML: {filename!r}")

    whens: list[datetime | None] = []
    coords: list[tuple[float, float, float]] = []

    for child in track_el:
        _check_point_budget(max(len(whens), len(coords)))
        if child.tag == f"{{{_KML_NS}}}when":
            if child.text:
                try:
                    dt = datetime.fromisoformat(child.text)
                    whens.append(dt.astimezone(UTC))
                except ValueError:
                    whens.append(None)
            else:
                whens.append(None)
        elif child.tag == f"{{{_GX_NS}}}coord":
            if child.text:
                parts = child.text.strip().split()
                if len(parts) >= 3:
                    try:
                        lon_c = float(parts[0])
                        lat_c = float(parts[1])
                        alt_c = float(parts[2])
                    except ValueError:
                        lon_c, lat_c, alt_c = 0.0, 0.0, 0.0
                    coords.append((lon_c, lat_c, alt_c))
                    continue
            coords.append((0.0, 0.0, 0.0))

    if len(whens) != len(coords):
        raise ValueError(
            f"KML when/coord count mismatch in {filename!r}: "
            f"{len(whens)} vs {len(coords)}"
        )

    # KML carries no speed: derived from the positions, like a GPX file
    # without one — with the same bad-fix filtering and smoothing.
    points = _drop_bad_fixes(
        [
            (lat, lon, alt_m, None, when)
            for when, (lon, lat, alt_m) in zip(whens, coords, strict=True)
            if when is not None
        ]
    )
    speeds = _speeds_from_positions([(p[0], p[1], p[4]) for p in points])
    trackpoints = [
        TrackPoint(lat=lat, lon=lon, alt_m=alt_m, speed_kt=kt, utc_dt=when)
        for (lat, lon, alt_m, _speed, when), kt in zip(points, speeds, strict=True)
    ]

    return ParsedGpsFile(
        trackpoints=trackpoints,
        format="kml",
        source_filename=filename,
        classification=classify_track(trackpoints),
        hint_departure_icao=hint_dep,
        hint_arrival_icao=hint_arr,
    )


# ── Entry point ───────────────────────────────────────────────────────────────


def parse_gps_file(data: bytes, filename: str) -> ParsedGpsFile:
    """Detect format and parse. Raises ValueError on unsupported or invalid data."""
    fmt = detect_format(data, filename)
    if fmt == "gpx":
        return _parse_gpx(data, filename)
    if fmt == "kml":
        return _parse_kml(data, filename)
    return _parse_garmin_csv(data, filename)


# ── Track merge ───────────────────────────────────────────────────────────────


def merge_and_sort(files: list[ParsedGpsFile]) -> list[TrackPoint]:
    """Merge non-empty trackpoints from all files, sorted chronologically."""
    all_pts: list[TrackPoint] = []
    for f in files:
        if f.classification != "empty":
            all_pts.extend(f.trackpoints)
    all_pts.sort(key=lambda tp: tp.utc_dt)
    return all_pts


# ── Segment detection ─────────────────────────────────────────────────────────


def _split_into_raw_groups(trackpoints: list[TrackPoint]) -> list[list[TrackPoint]]:
    """Split merged trackpoints into groups at slow/time gaps ≥ 5 min.

    Only looks for breaks between the first and last fast (≥ 30kt) points, so
    pre-flight taxi and post-landing taxi are preserved in the enclosing
    segment — and at a break between two flights, each keeps its own taxi
    (see _break_points).
    """
    n = len(trackpoints)
    if n == 0:
        return []

    fast_indices = [
        i for i, tp in enumerate(trackpoints) if tp.speed_kt >= _FLIGHT_SPEED_KT
    ]
    if not fast_indices:
        # Ground runs only: still one group per recording session.
        sessions: list[list[TrackPoint]] = []
        start = 0
        for k in range(n - 1):
            if _recording_gap(trackpoints, k):
                sessions.append(trackpoints[start : k + 1])
                start = k + 1
        sessions.append(trackpoints[start:])
        return sessions

    first_fast = fast_indices[0]
    last_fast = fast_indices[-1]

    groups: list[list[TrackPoint]] = []
    current_start = 0
    # Before the first flight and after the last one, a recording gap still
    # separates sessions — a ground-only file from days earlier or later
    # (e.g. engine run at the parking spot) isn't that flight's taxi.
    for k in range(first_fast):
        if _recording_gap(trackpoints, k):
            groups.append(trackpoints[current_start : k + 1])
            current_start = k + 1
    i = first_fast

    while i < last_fast:
        # Large time gap between consecutive points (gap between uploaded files)
        time_gap = (trackpoints[i + 1].utc_dt - trackpoints[i].utc_dt).total_seconds()
        if time_gap >= _SEGMENT_GAP_S:
            groups.append(trackpoints[current_start : i + 1])
            current_start = i + 1
            i += 1
            continue

        # Slow run starting at i+1
        if trackpoints[i + 1].speed_kt < _FLIGHT_SPEED_KT:
            j = i + 2
            while j <= last_fast and trackpoints[j].speed_kt < _FLIGHT_SPEED_KT:
                j += 1
            # Elapsed from the last fast point to the next one, so a
            # recording gap at either end of the slow run counts too.
            slow_dur = (trackpoints[j].utc_dt - trackpoints[i].utc_dt).total_seconds()
            if slow_dur >= _SEGMENT_GAP_S:
                # Real segment break between two flights — the taxi-in
                # stays with the first, the taxi-out with the second.
                end_prev, start_next = _break_points(trackpoints, i, j)
                groups.append(trackpoints[current_start : end_prev + 1])
                # Recording sessions in between, with no flight in them (a
                # taxi to the fuel station, an engine run on another day):
                # each its own ground-only group.
                if _recording_gap(trackpoints, end_prev):
                    session_start = end_prev + 1
                    for k in range(end_prev + 1, start_next):
                        if _recording_gap(trackpoints, k):
                            groups.append(trackpoints[session_start : k + 1])
                            session_start = k + 1
                current_start = start_next
                i = j
            else:
                i = j  # short slow run — keep in current segment
        else:
            i += 1

    for k in range(last_fast, n - 1):
        if _recording_gap(trackpoints, k):
            groups.append(trackpoints[current_start : k + 1])
            current_start = k + 1
    groups.append(trackpoints[current_start:])
    return [g for g in groups if g]


def _recording_gap(trackpoints: list[TrackPoint], k: int) -> bool:
    """Whether the recording stopped for _SEGMENT_GAP_S or more after point k."""
    gap = (trackpoints[k + 1].utc_dt - trackpoints[k].utc_dt).total_seconds()
    return gap >= _SEGMENT_GAP_S


def _break_points(
    trackpoints: list[TrackPoint], last_fast: int, next_fast: int
) -> tuple[int, int]:
    """Where to split the slow stretch between two flights — the points
    strictly between *last_fast* (the first flight's landing roll) and
    *next_fast* (the second's takeoff roll). Returns (end of the first
    segment, start of the second), both indices into *trackpoints*.

    Splitting must keep each flight's taxi with it: the taxi-in carries the
    first flight's landing (fast-to-slow transition, see _count_landings)
    and its block-on, the taxi-out the second flight's block-off. In order:
      - a recording gap (the GPS was off, e.g. one data-log file per
        flight): the first flight ends at the first gap, the second starts
        after the last one;
      - otherwise the longest stop (below _GROUND_MOVE_KT — the aircraft
        parked): the first flight ends where it came to rest, the second
        starts where it moved off;
      - otherwise (slow movement throughout, nothing to go by) the whole
        slow stretch is left out of both.
    """
    gaps = [
        k
        for k in range(last_fast, next_fast)
        if (trackpoints[k + 1].utc_dt - trackpoints[k].utc_dt).total_seconds()
        >= _SEGMENT_GAP_S
    ]
    if gaps:
        # Anything between the first and last gap is recording sessions
        # with no flight in them (e.g. an engine ground run on another day)
        # — _split_into_raw_groups keeps each as a ground-only group.
        return gaps[0], gaps[-1] + 1

    best: tuple[float, int, int] | None = None
    k = last_fast + 1
    while k < next_fast:
        if trackpoints[k].speed_kt >= _GROUND_MOVE_KT:
            k += 1
            continue
        stop_start = k
        while k + 1 < next_fast and trackpoints[k + 1].speed_kt < _GROUND_MOVE_KT:
            k += 1
        stop_s = (
            trackpoints[k].utc_dt - trackpoints[stop_start].utc_dt
        ).total_seconds()
        if best is None or stop_s > best[0]:
            best = (stop_s, stop_start, k)
        k += 1
    if best is not None:
        return best[1], best[2]
    return last_fast, next_fast


# A segment whose flying starts (ends) this close to its first (last)
# point, and that high above its lowest part (≈ the airfield), was recorded
# from (until) the air — not from a takeoff roll (until a landing roll),
# which is fast too but on the ground (SkyDemon may start logging mid-roll).
_IN_FLIGHT_EDGE_S = 10.0
_IN_FLIGHT_HEIGHT_M = 150.0
_EDGE_POINTS = 10


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[len(ordered) // 2]


def _high_above_ground(pts: list[TrackPoint], edge: list[TrackPoint]) -> bool:
    """Whether the *edge* points (a segment's first or last few) are well
    above the segment's low part (its 10th percentile altitude — robust to
    the noisy altitudes of cameras and phones)."""
    altitudes = sorted(p.alt_m for p in pts)
    low = altitudes[len(altitudes) // 10]
    return _median([p.alt_m for p in edge]) - low > _IN_FLIGHT_HEIGHT_M


# Above _FLIGHT_SPEED_KT for at least this long is flying, below it for at
# least this long after flying is a landing: a noisy GPS (a camera's, a
# phone's) briefly crosses the threshold while taxiing or in flight.
_SUSTAIN_S = 30.0


def _airborne_periods(pts: list[TrackPoint]) -> list[tuple[int, int]]:
    """(first, last) point indices of each stretch flown above
    _FLIGHT_SPEED_KT for at least _SUSTAIN_S, merging stretches separated
    by less than _SUSTAIN_S below it (noise, not a landing)."""
    runs: list[tuple[int, int]] = []
    i = 0
    while i < len(pts):
        if pts[i].speed_kt < _FLIGHT_SPEED_KT:
            i += 1
            continue
        j = i
        while j + 1 < len(pts) and pts[j + 1].speed_kt >= _FLIGHT_SPEED_KT:
            j += 1
        if (pts[j].utc_dt - pts[i].utc_dt).total_seconds() >= _SUSTAIN_S:
            runs.append((i, j))
        i = j + 1
    periods: list[tuple[int, int]] = []
    for first, last in runs:
        if (
            periods
            and (pts[first].utc_dt - pts[periods[-1][1]].utc_dt).total_seconds()
            < _SUSTAIN_S
        ):
            periods[-1] = (periods[-1][0], last)
        else:
            periods.append((first, last))
    return periods


# Touch-and-goes: a touchdown that doesn't slow below _FLIGHT_SPEED_KT for
# _SUSTAIN_S stays inside one airborne period. It is told apart from a low
# pass or a go-around by its height above the field, measured
# conservatively — a touch-and-go missed only leaves the count as it was,
# one invented would flag a correctly logged flight:
# - the field: the nearest airfield of the catalogue within
#   _TOUCH_GO_FIELD_KM, at its published elevation, corrected by this
#   recording's own GPS altitude offset (its altitude on the ground near
#   airfields, less theirs). Away from any listed field, the altitude the
#   same recording had on the ground within the neighbouring
#   _TOUCH_GO_CELL_DEG grid cells (≈ 2–4 km), when it stood there;
# - on the runway: at most _TOUCH_GO_HEIGHT_M above it (GPS noise — on
#   real recordings a takeoff roll itself reads up to ~10 m off; a low
#   pass flies higher), and level there — within _TOUCH_GO_LEVEL_M of its
#   lowest point for at least _TOUCH_GO_ROLL_S: the wheels run along the
#   runway, where a go-around or a low approach turns back up at the
#   bottom of a V, and one noisy fix lasts no time at all. Ground speed
#   doesn't tell: on real training flights a touch-and-go rolls at
#   50-60 kt, little below the circuit's;
# - between two flights: at least _TOUCH_GO_CLIMB_M (≈ 200 ft) above the
#   field before and after it. A bounce, which never climbs that high in
#   between, is one landing. Neither the circuit's loop nor its spacing
#   in time is needed on top of that: a climb back to circuit height
#   already separates two landings, and a touch-and-go at another field
#   on a cross-country flight has no loop around it.
# Measured on 29 real training flights logged with 2-11 landings: 19 the
# same as logged; the others are mostly tracks that disagree with the
# logbook (a partial recording, circuits logged as one landing) or a low
# approach that still levels off just above the runway — GPS altitude
# can't tell those from a touch-and-go.
_TOUCH_GO_FIELD_KM = 3.0
_TOUCH_GO_CELL_DEG = 0.02
_TOUCH_GO_HEIGHT_M = 15.0
_TOUCH_GO_ROLL_S = 4.0
_TOUCH_GO_LEVEL_M = 5.0
_TOUCH_GO_CLIMB_M = 60.0


@functools.lru_cache(maxsize=1)
def _airfield_elevations() -> tuple[tuple[float, float, float], ...]:
    """(latitude, longitude, elevation in metres) of each catalogue airfield
    an aeroplane lands at (as _load_airports) with a published elevation."""
    data_path = os.path.join(os.path.dirname(__file__), "..", "data", "airports.csv")
    fields: list[tuple[float, float, float]] = []
    if os.path.exists(data_path):
        with open(data_path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if row.get("type", "") in _NOT_FOR_AEROPLANES:
                    continue
                try:
                    fields.append(
                        (
                            float(row["latitude_deg"]),
                            float(row["longitude_deg"]),
                            float(row["elevation_ft"]) * 0.3048,
                        )
                    )
                except (ValueError, KeyError, TypeError):
                    continue
    return tuple(fields)


def _field_elevation(p: TrackPoint) -> float | None:
    """The elevation of the catalogue airfield nearest *p*, within
    _TOUCH_GO_FIELD_KM; None when there is none."""
    box = _TOUCH_GO_FIELD_KM / 111.0  # degrees of latitude, a bound for both
    near = [
        (_haversine_km(p.lat, p.lon, lat, lon), elev)
        for lat, lon, elev in _airfield_elevations()
        if abs(lat - p.lat) <= box
        and abs(lon - p.lon) <= box / max(0.1, math.cos(math.radians(p.lat)))
    ]
    best = min(near, default=None)
    return best[1] if best is not None and best[0] <= _TOUCH_GO_FIELD_KM else None


def _cell(p: TrackPoint) -> tuple[int, int]:
    return (
        math.floor(p.lat / _TOUCH_GO_CELL_DEG),
        math.floor(p.lon / _TOUCH_GO_CELL_DEG),
    )


def _touch_and_goes(pts: list[TrackPoint], periods: list[tuple[int, int]]) -> int:
    """Touch-and-goes within the airborne *periods* of *pts* (see above)."""
    airborne = {k for first, last in periods for k in range(first, last + 1)}
    on_ground: dict[tuple[int, int], list[float]] = {}
    offsets: list[float] = []
    elevations: dict[tuple[int, int], float | None] = {}

    def elevation(p: TrackPoint) -> float | None:
        key = (round(p.lat * 200), round(p.lon * 200))  # ≈ 500 m cells
        if key not in elevations:
            elevations[key] = _field_elevation(p)
        return elevations[key]

    for k, p in enumerate(pts):
        if k not in airborne:
            on_ground.setdefault(_cell(p), []).append(p.alt_m)
            elev = elevation(p)
            if elev is not None:
                offsets.append(p.alt_m - elev)
    offset = _median(offsets) if offsets else 0.0
    field_alt: dict[tuple[int, int], float | None] = {}

    def height(p: TrackPoint) -> float | None:
        elev = elevation(p)
        if elev is not None:
            return p.alt_m - offset - elev
        cell = _cell(p)
        if cell not in field_alt:
            near = [
                alt
                for dy in (-1, 0, 1)
                for dx in (-1, 0, 1)
                for alt in on_ground.get((cell[0] + dy, cell[1] + dx), [])
            ]
            field_alt[cell] = _median(near) if near else None
        alt = field_alt[cell]
        return None if alt is None else p.alt_m - alt

    count = 0
    for first, last in periods:
        climbed = False  # high above a field since the takeoff or last touchdown
        rolled = 0.0  # longest level stretch on the runway since then, seconds
        low: list[TrackPoint] = []  # the points in a row on the runway
        for p in pts[first : last + 1]:
            h = height(p)
            if h is None:
                continue
            if h <= _TOUCH_GO_HEIGHT_M and climbed:
                low.append(p)
                continue
            rolled = max(rolled, _level_seconds(low))
            low = []
            if h >= _TOUCH_GO_CLIMB_M:
                if rolled >= _TOUCH_GO_ROLL_S:
                    count += 1
                rolled = 0.0
                climbed = True
        # A touchdown still open at the period's end is its final landing
        # roll — a full-stop landing, counted by _count_landings.
    return count


def _level_seconds(points: list[TrackPoint]) -> float:
    """The longest time *points* (in a row) stay within _TOUCH_GO_LEVEL_M
    of their lowest altitude: a wheel run along the runway is level, the
    bottom of a go-around isn't."""
    if not points:
        return 0.0
    floor = min(p.alt_m for p in points)
    best = 0.0
    start: TrackPoint | None = None
    for p in points:
        if p.alt_m - floor > _TOUCH_GO_LEVEL_M:
            start = None
            continue
        if start is None:
            start = p
        best = max(best, (p.utc_dt - start.utc_dt).total_seconds())
    return best


def _count_landings(pts: list[TrackPoint]) -> int:
    """Full-stop landings — airborne periods (see _airborne_periods) the
    recording carries on after, i.e. followed by slow points — plus the
    touch-and-goes within them (_touch_and_goes)."""
    periods = _airborne_periods(pts)
    full_stops = sum(1 for _first, last in periods if last + 1 < len(pts))
    return full_stops + _touch_and_goes(pts, periods)


def detect_segments(
    trackpoints: list[TrackPoint],
    *,
    hint_dep: str | None = None,
    hint_arr: str | None = None,
    airports: dict[str, tuple[float, float]] | None = None,
) -> list[FlightSegment]:
    """Build FlightSegment objects from merged trackpoints.

    hint_dep / hint_arr are optional ICAO codes from GPX/KML track names or
    Garmin filename patterns, used as fallback when GPS-proximity lookup fails.
    *airports* names each end: the airfield list by default; pass
    services.airfields.airfields_for(tenant_id) to name a hangar's own
    fields too.
    """
    return _segments_from_groups(
        _split_into_raw_groups(trackpoints), hint_dep, hint_arr, airports
    )


def _segments_from_groups(
    raw_groups: list[list[TrackPoint]],
    hint_dep: str | None,
    hint_arr: str | None,
    airports: dict[str, tuple[float, float]] | None = None,
) -> list[FlightSegment]:
    if airports is None:
        airports = _load_airports()
    segments: list[FlightSegment] = []

    for idx, pts in enumerate(raw_groups):
        block_off = pts[0].utc_dt
        block_on = pts[-1].utc_dt

        periods = _airborne_periods(pts)
        takeoff_utc: datetime | None = pts[periods[0][0]].utc_dt if periods else None
        landing_utc: datetime | None = pts[periods[-1][1]].utc_dt if periods else None

        is_ground_only = takeoff_utc is None
        landing_count = _count_landings(pts)

        block_seconds = (block_on - block_off).total_seconds()

        # A recording that starts (or ends) already flying — the camera or
        # logger switched on in flight — has no departure (arrival) airfield
        # to tell: whatever it's flying over isn't one.
        started_flying = bool(
            periods
            and (pts[periods[0][0]].utc_dt - pts[0].utc_dt).total_seconds()
            < _IN_FLIGHT_EDGE_S
            and _high_above_ground(pts, pts[:_EDGE_POINTS])
        )
        ended_flying = bool(
            periods
            and (pts[-1].utc_dt - pts[periods[-1][1]].utc_dt).total_seconds()
            < _IN_FLIGHT_EDGE_S
            and _high_above_ground(pts, pts[-_EDGE_POINTS:])
        )
        # (The file's own hint — a Garmin file name, a GPX track name —
        # still counts: it's the recorder's own record of the field.)
        dep_icao = (
            None if started_flying else resolve_icao(pts[0].lat, pts[0].lon, airports)
        ) or (hint_dep if idx == 0 else None)
        arr_icao = (
            None if ended_flying else resolve_icao(pts[-1].lat, pts[-1].lon, airports)
        ) or (hint_arr if idx == len(raw_groups) - 1 else None)

        # The landings the stored track vouches for (GpsTrack.landing_count,
        # compared with the logbook by the data checks): none when the
        # recording starts or ends in flight, or ends still rolling fast —
        # the landings it missed can't be told.
        complete = not (
            started_flying
            or ended_flying
            or (periods and periods[-1][1] == len(pts) - 1)
        )
        geojson = _track_geojson(pts, landing_count if complete else None)

        segments.append(
            FlightSegment(
                trackpoints=pts,
                block_off_utc=block_off,
                takeoff_utc=takeoff_utc,
                landing_utc=landing_utc,
                block_on_utc=block_on,
                departure_icao=dep_icao,
                arrival_icao=arr_icao,
                flight_time_raw_h=block_seconds / 3600,
                flight_time_rounded_h=round_seconds(block_seconds),
                track_geojson=geojson,
                landing_count=landing_count,
                is_ground_only=is_ground_only,
                hint_departure_icao=hint_dep if idx == 0 else None,
                hint_arrival_icao=hint_arr if idx == len(raw_groups) - 1 else None,
            )
        )

    return segments


class InvalidReviewCut(ValueError):
    """The requested cut cannot produce two review segments."""


def split_review_segment(
    segment: FlightSegment,
    cut: datetime,
    airports: dict[str, tuple[float, float]] | None = None,
) -> tuple[FlightSegment, FlightSegment]:
    """Build two review segments from the original points around a UTC cut
    (*airports* as for detect_segments)."""
    points = segment.trackpoints
    index = bisect.bisect_left(points, cut, key=lambda point: point.utc_dt)
    if index < 2 or len(points) - index < 2:
        raise InvalidReviewCut("The cut must leave at least two points on each side.")
    first, second = _segments_from_groups(
        [points[:index], points[index:]],
        segment.hint_departure_icao,
        segment.hint_arrival_icao,
        airports,
    )
    return first, second


def apply_review_cuts(
    segments: list[FlightSegment],
    cuts: list[str],
    airports: dict[str, tuple[float, float]] | None = None,
) -> list[FlightSegment]:
    """Apply confirmed cuts after automatic logbook-based merging
    (*airports* as for detect_segments)."""
    for value in cuts:
        cut = datetime.fromisoformat(value)
        for index, segment in enumerate(segments):
            if segment.block_off_utc < cut < segment.block_on_utc:
                segments[index : index + 1] = split_review_segment(
                    segment, cut, airports
                )
                break
        else:
            raise InvalidReviewCut("The cut is outside the GPS segment.")
    return segments


def logged_flight_windows(flights: list[Any]) -> list[LoggedFlightWindow]:
    """LoggedFlightWindow for each Flight-like object whose block times
    (departure/arrival, else takeoff/landing — all UTC times of day) are
    both known; flights without them can't vouch for anything."""
    windows: list[LoggedFlightWindow] = []
    for f in flights:
        start_t = f.departure_time or f.takeoff_time
        end_t = f.arrival_time or f.landing_time
        if f.date is None or start_t is None or end_t is None:
            continue
        start = datetime.combine(f.date, start_t, tzinfo=UTC)
        end = datetime.combine(f.date, end_t, tzinfo=UTC)
        if end < start:  # past midnight UTC
            end += timedelta(days=1)
        windows.append(LoggedFlightWindow(start, end, f.departure_icao, f.arrival_icao))
    return windows


def _same_place(a: str | None, b: str | None) -> bool:
    """Equal, or unknown on either side (nothing to contradict)."""
    return not a or not b or a == b


def _recorded_throughout(times: list[datetime], start: datetime, end: datetime) -> bool:
    """True when the recording has no gap of _SEGMENT_GAP_S or more between
    *start* and *end* — the avionics stayed on (one data-log file), so the
    engine most likely kept running too."""
    lo = bisect.bisect_left(times, start)
    hi = bisect.bisect_right(times, end)
    return all(
        (times[k + 1] - times[k]).total_seconds() < _SEGMENT_GAP_S
        for k in range(lo, hi - 1)
    )


def _logged_run_end(
    segments: list[FlightSegment],
    times: list[datetime],
    windows: list[LoggedFlightWindow],
    i: int,
) -> int:
    """Index of the last segment of the longest run starting at *i* that a
    single logbook flight records as one, or *i* when there is none."""
    best = i
    for w in windows:
        lo = w.start_utc - _LOGGED_WINDOW_TOLERANCE
        hi = w.end_utc + _LOGGED_WINDOW_TOLERANCE
        first = segments[i]
        if (
            first.is_ground_only
            or first.block_off_utc < lo
            or not _same_place(first.departure_icao, w.departure_icao)
        ):
            continue
        k = i
        while k + 1 < len(segments):
            prev, nxt = segments[k], segments[k + 1]
            if (
                nxt.is_ground_only
                or nxt.block_on_utc > hi
                or not _same_place(prev.arrival_icao, nxt.departure_icao)
                or not _recorded_throughout(times, prev.block_on_utc, nxt.block_off_utc)
            ):
                break
            k += 1
            if k > best and _same_place(nxt.arrival_icao, w.arrival_icao):
                best = k
    return best


def _summed_landings(run: list[FlightSegment]) -> int | None:
    """The landings the segments of *run* vouch for together (None when one
    of them can't tell)."""
    counts = [s.track_geojson.get("properties", {}).get("landings") for s in run]
    return None if None in counts else sum(counts)


def _merge_run(
    run: list[FlightSegment], trackpoints: list[TrackPoint]
) -> FlightSegment:
    """One FlightSegment spanning *run*, including the ground stops between
    its legs."""
    times = [tp.utc_dt for tp in trackpoints]
    lo = bisect.bisect_left(times, run[0].trackpoints[0].utc_dt)
    hi = bisect.bisect_right(times, run[-1].trackpoints[-1].utc_dt)
    pts = trackpoints[lo:hi]
    block_off = run[0].block_off_utc
    block_on = run[-1].block_on_utc
    block_seconds = (block_on - block_off).total_seconds()
    airborne_seconds = sum(
        (s.landing_utc - s.takeoff_utc).total_seconds()
        for s in run
        if s.takeoff_utc and s.landing_utc
    )
    return FlightSegment(
        trackpoints=pts,
        block_off_utc=block_off,
        takeoff_utc=run[0].takeoff_utc,
        landing_utc=run[-1].landing_utc,
        block_on_utc=block_on,
        departure_icao=run[0].departure_icao,
        arrival_icao=run[-1].arrival_icao,
        flight_time_raw_h=block_seconds / 3600,
        flight_time_rounded_h=round_seconds(block_seconds),
        track_geojson=_track_geojson(pts, _summed_landings(run)),
        landing_count=sum(s.landing_count for s in run),
        is_ground_only=False,
        hint_departure_icao=run[0].hint_departure_icao,
        hint_arrival_icao=run[-1].hint_arrival_icao,
        airborne_raw_h=airborne_seconds / 3600,
    )


def merge_segments_logged_as_one(
    segments: list[FlightSegment],
    trackpoints: list[TrackPoint],
    windows: list[LoggedFlightWindow],
) -> list[FlightSegment]:
    """Join consecutive segments that one logbook flight records as a single
    flight — e.g. a landing to check something with the engine running,
    then on to the destination, logged as one flight with two landings.

    Segment detection alone splits at any 5-minute stop; only the logbook
    can say the pilot counted it as one flight. Segments are joined when
    they all fall within that flight's block times, chain from its
    departure to its arrival, and the recording never stopped in between
    (a gap means the avionics, and most likely the engine, were switched
    off — a separate flight whatever the logbook says).
    """
    if len(segments) < 2 or not windows:
        return segments
    times = [tp.utc_dt for tp in trackpoints]
    out: list[FlightSegment] = []
    i = 0
    while i < len(segments):
        k = _logged_run_end(segments, times, windows, i)
        out.append(
            segments[i] if k == i else _merge_run(segments[i : k + 1], trackpoints)
        )
        i = k + 1
    return out


# ── ICAO resolution ───────────────────────────────────────────────────────────


def resolve_icao(
    lat: float,
    lon: float,
    airports: dict[str, tuple[float, float]] | None = None,
) -> str | None:
    """Return the nearest ICAO code within 5 km, or None if none is close enough.

    *airports*: the airfield list by default (pass
    services.airfields.airfields_for to include a hangar's own fields)."""
    if airports is None:
        airports = _load_airports()

    best_code: str | None = None
    best_dist = _MAX_ICAO_DIST_KM

    for code, (ap_lat, ap_lon) in airports.items():
        d = _haversine_km(lat, lon, ap_lat, ap_lon)
        if d < best_dist:
            best_dist = d
            best_code = code

    return best_code


# ── GeoJSON / downsampling ────────────────────────────────────────────────────


@dataclass
class SegmentTimes:
    """A confirmed GPS segment's two duration tracks (see models.Flight's
    docstring): block-off to block-on is the engine side (block time,
    feeds the pilot logbook), the detected takeoff-to-landing span is the
    airborne side the airframe log's flight_time tracks."""

    block_time: Decimal
    airborne_time: Decimal | None
    takeoff_time: time | None
    landing_time: time | None


def segment_times(seg: dict[str, Any]) -> SegmentTimes:
    """SegmentTimes for a serialised segment dict (as kept between the
    review and confirm steps), rounded to tenths of an hour."""
    takeoff = (
        datetime.fromisoformat(seg["takeoff_utc"]) if seg.get("takeoff_utc") else None
    )
    landing = (
        datetime.fromisoformat(seg["landing_utc"]) if seg.get("landing_utc") else None
    )
    airborne: Decimal | None = None
    if seg.get("airborne_raw_h") is not None:
        airborne = Decimal(str(round_hours(max(0, seg["airborne_raw_h"]))))
    elif takeoff is not None and landing is not None:
        airborne_seconds = max(0, (landing - takeoff).total_seconds())
        airborne = Decimal(str(round_seconds(airborne_seconds)))
    return SegmentTimes(
        block_time=Decimal(str(round_hours(max(0, seg.get("flight_time_raw_h", 0))))),
        airborne_time=airborne,
        takeoff_time=takeoff.time().replace(tzinfo=None) if takeoff else None,
        landing_time=landing.time().replace(tzinfo=None) if landing else None,
    )


def downsample_track(
    trackpoints: list[TrackPoint], max_points: int = _MAX_TRACK_POINTS
) -> list[TrackPoint]:
    """Return ≤ max_points trackpoints using uniform stride; first and last preserved."""
    n = len(trackpoints)
    if n <= max_points:
        return trackpoints

    stride = n / max_points
    indices: set[int] = {round(i * stride) for i in range(max_points)}
    indices.add(0)
    indices.add(n - 1)
    return [trackpoints[i] for i in sorted(indices) if i < n]


def build_geojson(trackpoints: list[TrackPoint]) -> dict[str, Any]:
    """Return a GeoJSON Feature with a LineString geometry.

    Coordinates: [lon, lat, alt_m] per GeoJSON spec (RFC 7946).
    Properties carry parallel arrays of altitudes_m and speeds_kt for
    colour-gradient rendering in Leaflet.
    """
    coords = [
        [round(tp.lon, 6), round(tp.lat, 6), round(tp.alt_m, 1)] for tp in trackpoints
    ]
    return {
        "type": "Feature",
        "geometry": {"type": "LineString", "coordinates": coords},
        "properties": {
            "altitudes_m": [round(tp.alt_m, 1) for tp in trackpoints],
            "speeds_kt": [round(tp.speed_kt, 1) for tp in trackpoints],
        },
    }


def _track_geojson(
    trackpoints: list[TrackPoint], landings: int | None
) -> dict[str, Any]:
    """The GeoJSON stored for a segment (build_geojson of its downsampled
    points), recording the landings it vouches for — None when it can't
    tell (see _segments_from_groups). Read back by
    services.gps_link.track_landings."""
    geojson = build_geojson(downsample_track(trackpoints))
    geojson["properties"]["landings"] = landings
    return geojson


# ── Near-match scoring against existing Flight rows without GPS block data ───


def score_gps_candidates(
    fields: dict[str, Any],
    candidates: list[Any],
    scorer: Callable[[dict[str, Any], Any], float],
    min_score: int,
) -> list[Any]:
    """Rank *candidates* (Flight rows) against a parsed GPS segment's
    *fields* dict using *scorer*, best match first.

    A GPS segment's block_off_utc/block_on_utc only ever exists on rows
    that themselves came from a GPS import — a flight logged manually or
    via CSV import (airframe or pilot logbook) has neither, so the exact
    block-time overlap check the review routes try first can never find
    it. This is the fallback: reuse the exact same near-match scorers the
    CSV-import review flows already use where possible
    (_score_gps_candidate below, built on
    flights.airframe_import._score_airframe_non_time_signals, for
    aircraft-linked rows; pilots.logbook_import._score_candidate directly
    for standalone ones) so a previously-imported flight is recognised
    instead of silently duplicated — rather than inventing a second scoring
    implementation that could drift from the first.
    """
    scored = [
        (score, c) for c in candidates if (score := scorer(fields, c)) >= min_score
    ]
    scored.sort(key=lambda t: -t[0])
    return [c for _score, c in scored]


def near_date_range(gps_date: date) -> tuple[date, date]:
    """First and last logbook date a near-date match may carry."""
    span = timedelta(days=NEAR_DATE_DAYS)
    return gps_date - span, gps_date + span


def rank_near_date_candidates(
    fields: dict[str, Any],
    gps_date: date,
    candidates: list[Any],
    scorer: Callable[[dict[str, Any], Any], float],
    min_score: int,
) -> list[Any]:
    """Flights logged on another date close to a GPS segment's — a typo in
    a hand-entered logbook date — ranked closest date first, then by score.

    The GPS date is the reliable one, so this is only a fallback for a
    segment nothing matched on its own date, and stricter than a same-day
    match: the route must be known and identical at both ends, and the
    date at most NEAR_DATE_DAYS days off. A flight years away never
    qualifies, whatever else it shares.
    """
    dep = fields.get("departure_icao")
    arr = fields.get("arrival_icao")
    if not dep or not arr:
        return []
    pool = [
        c
        for c in candidates
        if c.date != gps_date
        and abs((c.date - gps_date).days) <= NEAR_DATE_DAYS
        and c.departure_icao == dep
        and c.arrival_icao == arr
    ]
    ranked = score_gps_candidates(fields, pool, scorer, min_score)
    return sorted(ranked, key=lambda c: abs((c.date - gps_date).days))


def _score_gps_candidate(
    fields: dict[str, Any], existing: Any, offset_hours: float
) -> float:
    """Score how likely *existing* (a Flight row) is the same real-world
    flight as *fields* (a parsed GPS segment) — the 5 non-time signals from
    flights.airframe_import._score_airframe_non_time_signals, plus a
    GPS-specific comparison for the other 2.

    A GPS track's block_off/block_on record a single observed instant per
    end, and — unlike a same-source CSV re-import — there's no guarantee it
    lines up tightly with either departure_time (engine start) or
    takeoff_time (wheels-up): recording can start before the engine does
    (setting up a flight plan on a tablet) and keep running a little after
    landing. So instead of preferring one time field over the other, the
    full-credit window spans whichever of departure_time/takeoff_time (and
    landing_time/arrival_time) the existing row has, widened further on
    each side — see services.time_band_matching.widened_span_score.
    """
    from flights.airframe_import import (  # pyright: ignore[reportMissingImports]
        _score_airframe_non_time_signals,
    )
    from services.time_band_matching import (  # pyright: ignore[reportMissingImports]
        offset_ring_step_minutes,
        widened_span_score,
    )

    score = _score_airframe_non_time_signals(fields, existing)
    widen_minutes = offset_ring_step_minutes(offset_hours)

    takeoff_edges = tuple(
        t for t in (existing.departure_time, existing.takeoff_time) if t is not None
    )
    score += widened_span_score(
        fields.get("takeoff_time"), takeoff_edges, widen_minutes
    )

    landing_edges = tuple(
        t for t in (existing.landing_time, existing.arrival_time) if t is not None
    )
    score += widened_span_score(
        fields.get("landing_time"), landing_edges, widen_minutes
    )

    return score
