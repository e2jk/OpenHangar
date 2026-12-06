"""Pilot logbook import — parsing, normalisation, mapping, and execution."""

from __future__ import annotations

import contextlib
import copy
import csv
import hashlib
import io
import json
import math
import re
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal
from typing import Any

import openpyxl  # pyright: ignore[reportMissingImports]
from flask_babel import gettext as _  # pyright: ignore[reportMissingImports]
from flask_babel import pgettext  # pyright: ignore[reportMissingImports]
from services.logbook_duration import round_hours, round_seconds
from services.spreadsheet_limits import (  # pyright: ignore[reportMissingImports]
    MAX_COLUMNS,
    MAX_SHEETS_SCANNED,
    bounded_csv_rows,
    bounded_rows,
    check_xlsx_archive,
)

# ── Constants ─────────────────────────────────────────────────────────────────

OPENING_BALANCE_NOTE = "Opening balance (imported)"


TARGET_FIELDS: list[str] = [
    "date",
    "aircraft_type",
    "aircraft_registration",
    "departure_place",
    "departure_time",
    "arrival_place",
    "arrival_time",
    "pic_name",
    "night_time",
    "instrument_time",
    "cross_country",
    "landings_day",
    "landings_night",
    "single_pilot_se",
    "single_pilot_me",
    "multi_pilot",
    "function_pic",
    "function_copilot",
    "function_dual",
    "function_instructor",
    "remarks",
    # virtual target — used for import validation only, not stored
    "total_flight_time_check",
]

# Normalised source column name → target field.
# Positional disambiguation suffixes (_2, _3 …) are applied before lookup,
# so "time" is the first TIME column (departure) and "time_2" is the second (arrival).
_ALIASES: dict[str, str] = {
    # EASA standard logbook column names (normalised)
    "date dd/mm/yy": "date",
    "date": "date",
    "aircraft type": "aircraft_type",
    "type": "aircraft_type",
    "aircraft registration number": "aircraft_registration",
    "registration": "aircraft_registration",
    "reg": "aircraft_registration",
    "from": "departure_place",
    "departure": "departure_place",
    "dep": "departure_place",
    "time": "departure_time",  # first TIME → departure
    "time_2": "arrival_time",  # second TIME → arrival
    "departure time": "departure_time",
    "arrival time": "arrival_time",
    "to": "arrival_place",
    "arrival": "arrival_place",
    "arr": "arrival_place",
    "pic name": "pic_name",
    "pic name (if not student pilot)": "pic_name",
    "captain": "pic_name",
    # Landings group — first DAY / NIGHT pair
    "day": "landings_day",
    "night": "landings_night",
    # Operational conditions group — second DAY / NIGHT pair (positional suffix)
    "day_2": "ignore",  # cross-country day — not a logbook field
    "night_2": "night_time",  # night flying time
    # Aircraft category
    "se": "single_pilot_se",
    "single engine": "single_pilot_se",
    "single pilot se": "single_pilot_se",
    "me": "single_pilot_me",
    "multi engine": "single_pilot_me",
    "single pilot me": "single_pilot_me",
    "multi pilot": "multi_pilot",
    "mp": "multi_pilot",
    # Pilot function
    "pic": "function_pic",
    "p1": "function_pic",
    "co-pic": "function_copilot",
    "co-pilot": "function_copilot",
    "copilot": "function_copilot",
    "p2": "function_copilot",
    "dual received": "function_dual",
    "dual": "function_dual",
    "student": "function_dual",
    "instructor": "function_instructor",
    "fi": "function_instructor",
    # Cross-country time
    "cross-country": "cross_country",
    "cross country": "cross_country",
    "x-country": "cross_country",
    "xc": "cross_country",
    # Total flight time — imported only to validate against computed sum
    "total flight time": "total_flight_time_check",
    # Catch-all
    "total": "ignore",
    "no. istr. appr.": "ignore",
    "ifr approaches": "ignore",
    "page": "ignore",
    "line": "ignore",
    "remarks": "remarks",
    "notes": "remarks",
    "comments": "remarks",
    "instrument time": "instrument_time",
    "ifr": "instrument_time",
    "instrument": "instrument_time",
    "night time": "night_time",
    # Group-prefixed column names (e.g. Belgian EASA logbook with a span header row)
    "departure & arrival from": "departure_place",
    "departure & arrival time": "departure_time",
    "departure & arrival time_2": "arrival_time",
    "departure & arrival to": "arrival_place",
    "aircraft category se": "single_pilot_se",
    "aircraft category me": "single_pilot_me",
    "operational conditions cross-country": "cross_country",
    "operational conditions day": "ignore",
    "operational conditions night": "night_time",
    "pilot function pic": "function_pic",
    "pilot function co-pic": "function_copilot",
    "pilot function dual received": "function_dual",
    "page subtotals total flight time": "ignore",
    "page subtotals total flight time_2": "ignore",
    "page subtotals pic": "ignore",
    "page subtotals dual": "ignore",
    "page subtotals night": "ignore",
    "page subtotals landings – day": "ignore",
    "page subtotals landings – night": "ignore",
    "page subtotals formated date": "ignore",
    "page subtotals formated type": "ignore",
    "page subtotals days since flight": "ignore",
    "page subtotals daytime duration": "ignore",
    "page subtotals non pic or dual": "ignore",
    "formated date": "ignore",
    "formated type": "ignore",
    "days since flight": "ignore",
    "daytime duration": "ignore",
    "non pic or dual": "ignore",
    # Landings group (group-prefixed)
    "landings day": "landings_day",
    "landings night": "landings_night",
    # Aircraft type (multiline cell name normalised to single space)
    "aircraft type name, model, variant": "aircraft_type",
}

# ── Data structures ───────────────────────────────────────────────────────────


@dataclass
class ParsedFile:
    """Result of parsing an uploaded logbook file."""

    norm_cols: list[str]  # normalised + disambiguated column keys
    raw_cols: list[str]  # original column labels (for display)
    header_row_index: int  # 0-based row index of the detected header
    data_rows: list[list[Any]]  # all rows after the header (including subtotals)
    fingerprint: str  # SHA-256 of norm_cols


@dataclass
class MappingProposal:
    """Proposed column mapping and how it was derived."""

    mapping: dict[str, str]  # norm_col_key → target_field or "ignore"
    match_type: str  # "exact", "fuzzy", "alias"
    fuzzy_score: float = 0.0  # 0.0–1.0, only meaningful for "fuzzy"
    matched_mapping_id: int | None = None


@dataclass
class ImportResult:
    """Summary returned after executing an import."""

    imported: int = 0
    subtotals: int = 0
    skipped: list[tuple[int, str]] = field(default_factory=list)  # (row_num, reason)
    # (row_num, reason) — rows that matched an entry already in the pilot's logbook
    duplicates: list[tuple[int, str]] = field(default_factory=list)
    # (row_num, source_col, target_field, repr(raw)) — non-empty cells that couldn't parse
    parse_warnings: list[tuple[int, str, str, str]] = field(default_factory=list)
    # (row_num, source_total, computed_total) — rows where total ≠ sum of components
    total_mismatch_warnings: list[tuple[int, float, float]] = field(
        default_factory=list
    )
    has_opening_balance: bool = False


# ── Normalisation ─────────────────────────────────────────────────────────────


def _norm(text: str) -> str:
    """Strip, collapse whitespace, lower-case."""
    return re.sub(r"\s+", " ", str(text).strip().lower())


def _disambiguate(names: list[str]) -> list[str]:
    """Append _2, _3 … to duplicate names to make them unique."""
    seen: dict[str, int] = {}
    result: list[str] = []
    for n in names:
        if n in seen:
            seen[n] += 1
            result.append(f"{n}_{seen[n]}")
        else:
            seen[n] = 1
            result.append(n)
    return result


def _fingerprint(norm_cols: list[str]) -> str:
    payload = json.dumps(norm_cols, ensure_ascii=False, sort_keys=False)
    return hashlib.sha256(payload.encode()).hexdigest()


# ── Header detection ──────────────────────────────────────────────────────────


def _is_header_row(row: list[Any]) -> bool:
    """True if ≥ 50 % of non-empty cells are non-numeric strings and ≥ 4 non-empty."""
    non_empty = [c for c in row if c is not None and str(c).strip()]
    if len(non_empty) < 4:
        return False
    string_like = [
        c for c in non_empty if isinstance(c, str) and not _is_numeric_str(str(c))
    ]
    return len(string_like) / len(non_empty) >= 0.5


def _is_numeric_str(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


def _header_alias_score(row: list[Any]) -> int:
    """Count how many cells in *row* match a known alias."""
    return sum(1 for c in row if c is not None and _norm(str(c)) in _ALIASES)


# Rows searched for the column header (and so the only ones whose merged
# group labels matter), and merged ranges read at most.
_HEADER_SCAN_ROWS = 20
_MAX_MERGED_RANGES = 1000


def _find_header_row(
    rows: list[list[Any]], max_scan: int = _HEADER_SCAN_ROWS
) -> int | None:
    """Return 0-based index of the best header row within the first max_scan rows.

    Many logbook templates have a group-label row (e.g. "DEPARTURE & ARRIVAL",
    "LANDINGS") above the actual column-header row.  Both pass _is_header_row,
    but the actual header row has far more alias matches.  We score every
    candidate and return the one with the highest score; ties go to the earlier
    row.  If no alias matches are found we fall back to the first text-like row.
    """
    best_idx: int | None = None
    best_score = -1
    first_text_row: int | None = None

    for i, row in enumerate(rows[:max_scan]):
        if not _is_header_row(row):
            continue
        if first_text_row is None:
            first_text_row = i
        score = _header_alias_score(row)
        if score > best_score:
            best_score = score
            best_idx = i

    return best_idx if (best_idx is not None and best_score > 0) else first_text_row


def _trim_trailing_empty_cols(
    all_rows: list[list[Any]], max_scan: int = 50
) -> list[list[Any]]:
    """Trim columns beyond the rightmost non-empty value in the first max_scan rows.

    Excel templates often declare thousands of formatted-but-empty columns.
    Without trimming, every empty cell becomes a separate mapping entry.
    """
    max_col = 0
    for row in all_rows[:max_scan]:
        for j in range(len(row) - 1, -1, -1):
            if row[j] is not None and str(row[j]).strip():
                max_col = max(max_col, j + 1)
                break
    if max_col == 0:
        return (
            all_rows  # pragma: no cover — blank file rejected by header detection first
        )
    return [row[:max_col] for row in all_rows]


# ── Group-header detection ────────────────────────────────────────────────────


def _merge_label_map(
    ranges: list[tuple[int, int, int, int]], rows: list[list[Any]]
) -> dict[tuple[int, int], str]:
    """Return {(0-based row, 0-based col): group_label} for every merged region.

    `ranges` are (min_col, min_row, max_col, max_row), 1-based as in Excel.
    The label is the value of the top-left cell of each merged range, read
    from the already-loaded `rows`. Every cell in the range gets the same
    label so downstream code can do a simple lookup without forward-fill.
    Only the group-label row above the header is ever looked up, and the
    header is searched for in the first _HEADER_SCAN_ROWS rows: ranges are
    clipped to those rows and to each row's own width, and at most
    _MAX_MERGED_RANGES are read, so ranges declared over a whole sheet (or
    thousands of them) cost a bounded amount of work.
    """
    result: dict[tuple[int, int], str] = {}
    band = rows[:_HEADER_SCAN_ROWS]
    for min_col, min_row, max_col, max_row in ranges[:_MAX_MERGED_RANGES]:
        if min_row > len(band) or min_col > len(band[min_row - 1]):
            continue
        val = band[min_row - 1][min_col - 1]
        if val is None or not str(val).strip():
            continue
        label = str(val).strip()
        for r in range(min_row - 1, min(max_row, len(band))):
            for c in range(min_col - 1, min(max_col, len(band[r]), MAX_COLUMNS)):
                result[(r, c)] = label
    return result


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _merged_ranges(data: bytes, sheet_name: str) -> list[tuple[int, int, int, int]]:
    """The merged-cell ranges of one worksheet, read from its XML directly.

    openpyxl only exposes merged cells after loading the whole workbook
    again in full (not read-only) mode — every cell of every sheet in
    memory. The ranges are a short list in the sheet's XML, read here with
    defusedxml (safe against entity expansion), streaming past the cells.
    """
    import posixpath
    import zipfile

    import defusedxml.ElementTree as SafeET  # pyright: ignore[reportMissingImports]
    from openpyxl.utils.cell import (  # pyright: ignore[reportMissingImports]
        range_boundaries,
    )

    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        workbook = SafeET.fromstring(archive.read("xl/workbook.xml"))
        rel_id = next(
            value
            for sheet in workbook.iter()
            if _local(sheet.tag) == "sheet" and sheet.get("name") == sheet_name
            for key, value in sheet.attrib.items()
            if _local(key) == "id"
        )
        rels = SafeET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        target = next(
            rel.get("Target", "")
            for rel in rels.iter()
            if _local(rel.tag) == "Relationship" and rel.get("Id") == rel_id
        )
        path = (
            target.lstrip("/")
            if target.startswith("/")
            else posixpath.normpath(posixpath.join("xl", target))
        )
        ranges: list[tuple[int, int, int, int]] = []
        with archive.open(path) as sheet_xml:
            for _event, element in SafeET.iterparse(sheet_xml):
                if _local(element.tag) == "mergeCell":
                    min_col, min_row, max_col, max_row = range_boundaries(
                        element.get("ref", "")
                    )
                    ranges.append((min_col, min_row, max_col, max_row))
                element.clear()
        return ranges


def _group_labels_from_map(
    merge_map: dict[tuple[int, int], str], row_idx: int, width: int
) -> list[str]:
    """Return per-column group labels for *row_idx* using exact merge metadata."""
    return [merge_map.get((row_idx, c), "") for c in range(width)]


def _group_labels_heuristic(row: list[Any], width: int) -> list[str] | None:
    """Fallback for CSV: forward-fill a sparse row to infer group labels.

    Requires at least two non-empty values with a gap between them (so a single
    spanning title cell does not fire).  Returns None if the pattern is absent.
    """
    padded: list[Any] = list(row[:width]) + [None] * max(0, width - len(row))

    prev_nonempty_idx: int | None = None
    has_span = False
    for i, val in enumerate(padded):
        if val is not None and str(val).strip():
            if prev_nonempty_idx is not None and i > prev_nonempty_idx + 1:
                has_span = True
                break
            prev_nonempty_idx = i
    if not has_span:
        return None

    result: list[str] = []
    current = ""
    for val in padded:
        if val is not None and str(val).strip():
            current = str(val).strip()
        result.append(current)
    return result


def _apply_group_labels(group_labels: list[str], raw_header: list[str]) -> list[str]:
    """Prepend each non-empty group label to the corresponding column header."""
    result = []
    for i, col in enumerate(raw_header):
        label = group_labels[i] if i < len(group_labels) else ""
        if label and col:
            result.append(f"{label} {col}")
        elif label:
            result.append(label)
        else:
            result.append(col)
    return result


# ── File parsing ──────────────────────────────────────────────────────────────


def parse_file(data: bytes, filename: str) -> ParsedFile:
    """Parse bytes from an uploaded file into a ParsedFile.

    Raises ValueError with a user-friendly message on format errors.
    """
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext in ("xlsx", "xls"):
        return _parse_excel_cached(data, filename)
    if ext == "csv":
        return _parse_csv(data, filename)
    raise ValueError(
        f"Unsupported file format: .{ext} — please upload a .csv or .xlsx file."
    )


# The import flow re-parses the same uploaded workbook on every step — the
# mapping page, execute, and twice per resolved row on the review page (the
# resolve POST, then the review page it redirects to). openpyxl needs ~1 s
# for a few hundred logbook rows (it loads the workbook twice, see
# _parse_excel), so each review click used to cost seconds of server time.
# A small per-process cache keyed on the file's content hash makes the
# repeats free. Keyed on the active locale's preferred sheet names too,
# since they decide which sheet gets picked. Entries are deep-copied in
# and out so a caller mutating its ParsedFile can never affect another's.
_EXCEL_PARSE_CACHE_SIZE = 4
# Size bound as well as entry count: a workbook with more cells than this is
# not cached, so the cache holds at most 4 x 500k cells.
_EXCEL_PARSE_CACHE_MAX_CELLS = 500_000
_excel_parse_cache: OrderedDict[tuple[str, str, frozenset[str]], ParsedFile] = (
    OrderedDict()
)
_excel_parse_cache_lock = threading.Lock()


def _parse_excel_cached(data: bytes, filename: str) -> ParsedFile:
    key = (hashlib.sha256(data).hexdigest(), filename, _preferred_sheet_names())
    with _excel_parse_cache_lock:
        cached = _excel_parse_cache.get(key)
        if cached is not None:
            _excel_parse_cache.move_to_end(key)
            return copy.deepcopy(cached)
    parsed = _parse_excel(data, filename)
    if sum(len(row) for row in parsed.data_rows) > _EXCEL_PARSE_CACHE_MAX_CELLS:
        return parsed  # too big to keep a copy of (S08): parsed again if needed
    with _excel_parse_cache_lock:
        _excel_parse_cache[key] = copy.deepcopy(parsed)
        while len(_excel_parse_cache) > _EXCEL_PARSE_CACHE_SIZE:
            _excel_parse_cache.popitem(last=False)
    return parsed


# English-only Excel tab names used to identify the logbook sheet.
# Locale-specific equivalents live in the translation catalogue, keyed under
# the "excel tab name" pgettext context (see _preferred_sheet_names below).
_PREFERRED_SHEET_NAMES_EN: frozenset[str] = frozenset(
    {
        "logbook",
        "log",
        "flights",
        "flight log",
        "flights log",
        "journal",
    }
)


def _preferred_sheet_names() -> frozenset[str]:
    """Return preferred sheet names merged with their active-locale translations.

    Uses pgettext with a dedicated context rather than plain _() — these
    keywords are matched against user-supplied Excel tab names, not
    displayed anywhere in the UI, and several of them (logbook/flight log,
    log/journal) intentionally translate to the same word in French. A
    context keeps that expected collision scoped to this lookup, so it can
    never silently mask a real duplicate-translation issue if the same
    English word is ever used as an actual UI label elsewhere.

    The context string is repeated as a literal at each call site (not a
    shared constant) because pybabel's extractor is a static source scanner —
    it can only resolve literal string arguments, not a variable reference.
    """
    t_logbook = pgettext("excel tab name", "logbook")
    t_log = pgettext("excel tab name", "log")
    t_flights = pgettext("excel tab name", "flights")
    t_flight_log = pgettext("excel tab name", "flight log")
    t_flights_log = pgettext("excel tab name", "flights log")
    t_journal = pgettext("excel tab name", "journal")
    translated = frozenset(
        {t_logbook, t_log, t_flights, t_flight_log, t_flights_log, t_journal}
    )
    return _PREFERRED_SHEET_NAMES_EN | frozenset(s.strip().lower() for s in translated)


def _pick_best_excel_sheet(wb: Any) -> tuple[str, list[list[Any]]]:
    """Return (sheet_name, all_rows) for the most likely logbook sheet.

    Prefers sheets whose name matches a known logbook keyword (fast path, reads
    only the chosen sheet).  When no name matches, reads every sheet and scores
    by alias matches in the detected header, returning the highest-scoring sheet
    together with its rows.  Falls back to the first sheet when scoring is
    inconclusive.

    Rows are returned here because openpyxl read-only worksheets use a one-shot
    generator — calling iter_rows() twice on the same worksheet yields nothing on
    the second call.
    """
    preferred = _preferred_sheet_names()
    for ws in wb.worksheets:
        if ws.title.strip().lower() in preferred:
            return ws.title, _read_rows(ws)

    best_name = wb.worksheets[0].title if wb.worksheets else ""
    best_score = -1
    best_rows: list[list[Any]] = []
    for ws in wb.worksheets[:MAX_SHEETS_SCANNED]:
        rows = _read_rows(ws)
        trimmed = _trim_trailing_empty_cols(list(rows))
        hi = _find_header_row(trimmed)
        score = _header_alias_score(trimmed[hi]) if hi is not None else 0
        if score > best_score:
            best_score = score
            best_name = ws.title
            best_rows = rows
    return best_name, best_rows


def _read_rows(ws: Any) -> list[list[Any]]:
    """A read-only worksheet's rows, within the import budgets (S08)."""
    return bounded_rows(ws.iter_rows(values_only=True, max_col=MAX_COLUMNS))


def _parse_excel(data: bytes, filename: str) -> ParsedFile:
    check_xlsx_archive(data)  # before openpyxl expands anything
    try:
        wb_ro = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise ValueError(f"Could not open Excel file: {exc}") from exc
    try:
        sheet_name, all_rows = _pick_best_excel_sheet(wb_ro)
    finally:
        wb_ro.close()

    # Merged cell ranges give exact group labels (e.g. "Single pilot" over
    # its SE/ME columns).
    excel_merge_map: dict[tuple[int, int], str] | None = None
    # Any problem reading them: fall back to the heuristic in _build_parsed_file.
    with contextlib.suppress(Exception):
        excel_merge_map = _merge_label_map(_merged_ranges(data, sheet_name), all_rows)

    return _build_parsed_file(all_rows, filename, excel_merge_map=excel_merge_map)


def _parse_csv(data: bytes, filename: str) -> ParsedFile:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1")

    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample)
    except csv.Error:
        dialect = csv.excel

    reader = csv.reader(io.StringIO(text), dialect)
    try:
        all_rows: list[list[Any]] = bounded_csv_rows(reader)
    except csv.Error as exc:
        raise ValueError(f"Could not parse CSV file: {exc}") from exc
    return _build_parsed_file(all_rows, filename)


def _build_parsed_file(
    all_rows: list[list[Any]],
    filename: str,
    excel_merge_map: dict[tuple[int, int], str] | None = None,
) -> ParsedFile:
    all_rows = _trim_trailing_empty_cols(all_rows)
    header_idx = _find_header_row(all_rows)
    if header_idx is None:
        raise ValueError(
            "Could not detect a header row in this file. "
            "Make sure the file contains column names."
        )

    raw_header = [str(c).strip() if c is not None else "" for c in all_rows[header_idx]]

    # Prepend group labels from the row above the header, if one exists
    if header_idx > 0:
        width = len(raw_header)
        if excel_merge_map is not None:
            # Excel: exact boundaries from merged cell metadata
            _gl = _group_labels_from_map(excel_merge_map, header_idx - 1, width)
            group_labels: list[str] | None = _gl if any(_gl) else None
        else:
            # CSV: heuristic forward-fill (merged cell info unavailable)
            group_labels = _group_labels_heuristic(all_rows[header_idx - 1], width)
        if group_labels is not None:
            raw_header = _apply_group_labels(group_labels, raw_header)

    norm_raw = [_norm(c) for c in raw_header]
    norm_cols = _disambiguate(norm_raw)
    data_rows = all_rows[header_idx + 1 :]
    # Spreadsheets often carry a tail of formatted-but-empty rows; they'd
    # otherwise each be reported as an ignored "subtotal" row. Only the
    # trailing run is dropped, so row numbers stay those of the file.
    while data_rows and not any(_is_nonempty(v) for v in data_rows[-1]):
        data_rows.pop()

    return ParsedFile(
        norm_cols=norm_cols,
        raw_cols=raw_header,
        header_row_index=header_idx,
        data_rows=data_rows,
        fingerprint=_fingerprint(norm_cols),
    )


# ── Mapping proposal ──────────────────────────────────────────────────────────


def propose_mapping(
    parsed: ParsedFile,
    existing_mappings: list[Any],  # list[LogbookImportMapping]
) -> MappingProposal:
    """Return the best mapping proposal for *parsed*, checking saved mappings first."""
    # 1. Exact fingerprint match
    for m in existing_mappings:
        if m.source_fingerprint == parsed.fingerprint:
            return MappingProposal(
                mapping=json.loads(m.column_mapping),
                match_type="exact",
                matched_mapping_id=m.id,
            )

    # 2. Fuzzy match — best overlap among saved mappings
    best_score = 0.0
    best_m = None
    new_set = set(parsed.norm_cols)
    for m in existing_mappings:
        saved_cols: list[str] = json.loads(m.source_columns)
        saved_set = set(saved_cols)
        if not saved_set:
            continue
        overlap = len(new_set & saved_set)
        score = overlap / max(len(new_set), len(saved_set))
        if score > best_score:
            best_score = score
            best_m = m

    if best_m is not None and best_score >= 0.6:
        saved_map: dict[str, str] = json.loads(best_m.column_mapping)
        # Build a mapping for the new columns, falling back to alias for unmatched ones
        merged = _alias_mapping(parsed.norm_cols)
        for col in parsed.norm_cols:
            if col in saved_map:
                merged[col] = saved_map[col]
        return MappingProposal(
            mapping=merged,
            match_type="fuzzy",
            fuzzy_score=best_score,
            matched_mapping_id=best_m.id,
        )

    # 3. Alias-only auto-mapping
    return MappingProposal(
        mapping=_alias_mapping(parsed.norm_cols),
        match_type="alias",
    )


def _alias_mapping(norm_cols: list[str]) -> dict[str, str]:
    """Apply the built-in alias table; unknown columns default to 'ignore'."""
    result: dict[str, str] = {}
    for col in norm_cols:
        result[col] = _ALIASES.get(col, "ignore")
    return result


# ── Subtotal detection ────────────────────────────────────────────────────────


def _is_subtotal_row(row: list[Any], date_col_idx: int | None) -> bool:
    if date_col_idx is None:
        return False
    if date_col_idx >= len(row):
        return True
    val = row[date_col_idx]
    if isinstance(val, timedelta):
        return True
    if val is None or (isinstance(val, str) and not val.strip()):
        return True
    return bool(isinstance(val, str) and "total" in val.lower())


# ── Value parsing ─────────────────────────────────────────────────────────────


def parse_date_value(val: Any) -> date | None:
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    if isinstance(val, (int, float)):
        # Excel serial date number — openpyxl returns datetime; guard anyway
        return None
    if not isinstance(val, str):
        return None
    s = val.strip()
    if not s:
        return None
    for fmt in ("%d/%m/%y", "%d/%m/%Y", "%Y-%m-%d", "%m/%d/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass  # not this format: try the next one
    return None


def parse_time_value(val: Any) -> time | None:
    """Parse a time-of-day value (HH:MM or Python time)."""
    if isinstance(val, time):
        return val
    if isinstance(val, datetime):
        return val.time()
    if not isinstance(val, str):
        return None
    s = val.strip()
    if not s:
        return None
    m = re.match(r"^(\d{1,2}):(\d{2})$", s)
    if m:
        try:
            return time(int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
    return None


def parse_duration_value(val: Any) -> float | None:
    """Parse a duration into decimal hours (e.g. time(0,42) → 0.7, '1:24' → 1.4)."""
    if isinstance(val, timedelta):
        seconds = val.total_seconds()
        return round_seconds(seconds) if seconds >= 0 else None
    if isinstance(val, datetime):
        # Excel sometimes returns a dummy date + the time-of-day.
        val = val.time()
    if isinstance(val, time):
        seconds = (val.hour * 60 + val.minute) * 60 + val.second
        return round_seconds(seconds + val.microsecond / 1_000_000)
    if isinstance(val, (int, float)):
        if not math.isfinite(val) or val < 0:
            return None
        return round_hours(float(val))
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        m = re.match(r"^(\d+):(\d{2})$", s)
        if m:
            return round_seconds((int(m.group(1)) * 60 + int(m.group(2))) * 60)
        try:
            v = float(s)
            return round_hours(v) if math.isfinite(v) and v >= 0 else None
        except ValueError:
            return None
    return None


def parse_int_value(val: Any) -> int | None:
    if isinstance(val, int):
        return val if val >= 0 else None
    if isinstance(val, float):
        try:
            return int(val) if val >= 0 else None
        except (ValueError, OverflowError):
            return None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            n = int(float(s))
        except (ValueError, OverflowError):
            return None
        return n if n >= 0 else None
    return None


# Transcribed logbooks (paper → spreadsheet) mark a cell deliberately left
# blank on paper with this literal placeholder rather than a truly empty
# cell, to tell "known blank" apart from "the transcription missed it" —
# e.g. an airframe log's intermediate counter on a two-leg engine run, or a
# pilot log's block times on a flight cancelled before takeoff. It is read
# as a blank cell everywhere a mapped cell is read, by both the pilot and
# the airframe import: no value, no parse warning, no "[empty]" text stored.
# (The subtotal check on the date column deliberately sees the raw marker,
# so a row whose date is "[empty]" is reported as an unparseable date
# rather than silently dropped as a subtotal line.)
BLANK_CELL_MARKER = "[empty]"


def is_blank_cell(raw: Any) -> bool:
    """True for None, a whitespace-only string, or the BLANK_CELL_MARKER."""
    if raw is None:
        return True
    s = str(raw).strip()
    return not s or s.casefold() == BLANK_CELL_MARKER


def _is_nonempty(val: Any) -> bool:
    """Return True when val carries a real value (not blank, see is_blank_cell)."""
    return not is_blank_cell(val)


# Map target field → (human-readable type name, parser function)
_FIELD_TYPE: dict[str, tuple[str, Callable[[Any], Any]]] = {
    "date": ("date", parse_date_value),
    "departure_time": ("time", parse_time_value),
    "arrival_time": ("time", parse_time_value),
    "night_time": ("duration", parse_duration_value),
    "instrument_time": ("duration", parse_duration_value),
    "cross_country": ("duration", parse_duration_value),
    "total_flight_time_check": ("duration", parse_duration_value),
    "single_pilot_se": ("duration", parse_duration_value),
    "single_pilot_me": ("duration", parse_duration_value),
    "multi_pilot": ("duration", parse_duration_value),
    "function_pic": ("duration", parse_duration_value),
    "function_copilot": ("duration", parse_duration_value),
    "function_dual": ("duration", parse_duration_value),
    "function_instructor": ("duration", parse_duration_value),
    "landings_day": ("integer", parse_int_value),
    "landings_night": ("integer", parse_int_value),
}

_HINT_SAMPLE_ROWS = 5


def type_hints(parsed: ParsedFile, mapping: dict[str, str]) -> dict[str, str]:
    """Return {col: hint_text} for columns where sample data doesn't match the proposed type.

    Samples up to _HINT_SAMPLE_ROWS rows. Returns a hint when non-empty values are
    present but any of them fail to parse — indicating a likely mapping mismatch.
    """
    col_index = {col: i for i, col in enumerate(parsed.norm_cols)}
    hints: dict[str, str] = {}
    for col, target in mapping.items():
        if target not in _FIELD_TYPE:
            continue
        type_name, parser = _FIELD_TYPE[target]
        idx = col_index.get(col)
        if idx is None:
            continue
        sample = [
            row[idx]
            for row in parsed.data_rows[:_HINT_SAMPLE_ROWS]
            if idx < len(row) and _is_nonempty(row[idx])
        ]
        if not sample:
            continue
        failed = [v for v in sample if parser(v) is None]
        if failed:
            example = str(failed[0])[:30]
            hints[col] = (
                f"Sample data doesn't look like a {type_name} (e.g. {example!r})"
            )
    return hints


# ── Preview rows ──────────────────────────────────────────────────────────────


def preview_rows(
    parsed: ParsedFile,
    mapping: dict[str, str],
    n: int = 5,
) -> list[dict[str, Any]]:
    """Return up to *n* non-subtotal data rows mapped to target field names."""
    date_idx = _date_col_index(parsed.norm_cols, mapping)
    result: list[dict[str, Any]] = []
    for row in parsed.data_rows:
        if _is_subtotal_row(row, date_idx):
            continue
        mapped: dict[str, Any] = {}
        for i, col in enumerate(parsed.norm_cols):
            target = mapping.get(col, "ignore")
            if target == "ignore":
                continue
            val = row[i] if i < len(row) else None
            mapped[target] = None if is_blank_cell(val) else val
        result.append(mapped)
        if len(result) >= n:
            break
    return result


# Mapped fields holding a duration (pilot import, plus the airframe
# import's flight_time): a time-of-day cell mapped to one is a duration
# typed into an Excel time cell (e.g. 2:54 of SE time), so the preview
# shows it as hours:minutes ("2:54"), not as a clock time ("02:54").
_PREVIEW_DURATION_TARGETS = frozenset(
    {t for t, (type_name, _parser) in _FIELD_TYPE.items() if type_name == "duration"}
    | {"flight_time"}
)


def review_values_differ(old: Any, new: Any, places: int = 2) -> bool:
    """For the import review pages' side-by-side comparison: do an existing
    value and the file's value differ as shown? Numbers are compared as
    numbers rounded to *places* — the database gives Decimal('1493.3') and
    the file 1493.3 (float), which are not == to each other — and text
    ignoring surrounding whitespace."""
    if old is None or new is None:
        return old is not new
    numbers = (int, float, Decimal)
    if isinstance(old, numbers) and isinstance(new, numbers):
        return round(float(old), places) != round(float(new), places)
    if isinstance(old, str) and isinstance(new, str):
        return old.strip() != new.strip()
    return bool(old != new)


def format_preview_cell(val: Any, target: str | None = None) -> str:
    """A raw spreadsheet cell as the mapping-page preview shows it — the way
    the spreadsheet displays it rather than Python's repr: an Excel date
    cell (read back as a midnight datetime) as just the date, a time
    without its ":00" seconds, a duration as hours:minutes — including a
    duration typed into a time cell, when *target* (the field the column
    is mapped to) is a duration. Display only; the import itself parses
    the raw value (see _FIELD_TYPE)."""
    if val is None:
        return ""
    if isinstance(val, time) and target in _PREVIEW_DURATION_TARGETS:
        return f"{val.hour}:{val.minute:02d}"
    if isinstance(val, datetime):
        if val.time() == time(0, 0):
            return val.date().isoformat()
        return val.strftime(
            "%Y-%m-%d %H:%M" if val.second == 0 else "%Y-%m-%d %H:%M:%S"
        )
    if isinstance(val, date):
        return val.isoformat()
    if isinstance(val, time):
        return val.strftime("%H:%M" if val.second == 0 else "%H:%M:%S")
    if isinstance(val, timedelta):
        total_minutes = round(val.total_seconds() / 60)
        sign = "-" if total_minutes < 0 else ""
        hours, minutes = divmod(abs(total_minutes), 60)
        return f"{sign}{hours}:{minutes:02d}"
    return str(val)


def _date_col_index(norm_cols: list[str], mapping: dict[str, str]) -> int | None:
    for i, col in enumerate(norm_cols):
        if mapping.get(col) == "date":
            return i
    return None


# ── Import execution ──────────────────────────────────────────────────────────


def _row_get(row: list[Any], col_index: dict[str, int], col: str) -> Any:
    i = col_index.get(col)
    val = row[i] if i is not None and i < len(row) else None
    return None if is_blank_cell(val) else val


def _parse_row_date(
    row: list[Any], mapping: dict[str, str], col_index: dict[str, int]
) -> date | None:
    for col, target in mapping.items():
        if target == "date":
            return parse_date_value(_row_get(row, col_index, col))
    return None


def _build_entry_kwargs(
    row: list[Any],
    mapping: dict[str, str],
    col_index: dict[str, int],
    date_val: date,
) -> tuple[dict[str, Any], float | None, list[tuple[str, str, str]]]:
    """Build Flight (standalone, aircraft_id NULL) field kwargs for one data
    row (identity/batch fields like pic_user_id are the caller's
    responsibility to add).

    Returns (kwargs, source_total_flight_time_check, parse_warnings), where
    parse_warnings is a list of (col, target, raw_repr) for non-empty cells
    that couldn't be parsed as their target field's type. Shared by the
    normal import pass and the near-match conflict finder below, so the two
    can never compute a row's fields differently.
    """
    kwargs: dict[str, Any] = {"date": date_val}
    source_total: float | None = None
    parse_warnings: list[tuple[str, str, str]] = []

    for col, target in mapping.items():
        if target in ("ignore", "date"):
            continue
        raw = _row_get(row, col_index, col)
        if target == "total_flight_time_check":
            if _is_nonempty(raw):
                source_total = parse_duration_value(raw)
            continue
        if target in _FIELD_TYPE:
            # NB: unpack into _type_name, not _ — callers of this module also
            # call gettext (imported as `_`) in the same function scope;
            # reassigning `_` would shadow it for the rest of that function
            # (Python's function-scoping, not block-scoping).
            _type_name, parser = _FIELD_TYPE[target]
            parsed_val = parser(raw)
            if parsed_val is None and _is_nonempty(raw):
                parse_warnings.append((col, target, repr(str(raw)[:40])))
            kwargs[target] = parsed_val
        elif target == "aircraft_type":
            val = str(raw).strip() if raw is not None else None
            kwargs["other_aircraft_type"] = val
            if val:
                from utils import (
                    resolve_aircraft_type_icao,  # pyright: ignore[reportMissingImports]
                )

                kwargs["other_aircraft_type_icao"] = resolve_aircraft_type_icao(val)
        elif target == "aircraft_registration":
            kwargs["other_aircraft_registration"] = (
                str(raw).strip() if raw is not None else None
            )
        elif target == "departure_place":
            kwargs["departure_icao"] = str(raw).strip() if raw is not None else None
        elif target == "arrival_place":
            kwargs["arrival_icao"] = str(raw).strip() if raw is not None else None
        elif target == "pic_name":
            kwargs["pic_name"] = str(raw).strip() if raw is not None else None
        elif target == "remarks":
            kwargs["notes"] = str(raw).strip() if raw is not None else None

    return kwargs, source_total, parse_warnings


def _num(v: Any) -> float | None:
    # Numeric columns come back as decimal.Decimal; the freshly parsed side
    # is always plain float (parse_duration_value). Decimal('0.7') != 0.7
    # (float) directly — comparing Decimals converted from float literals
    # hits binary-rounding mismatches — so normalise both sides to float
    # before building/comparing keys.
    return None if v is None else float(v)


def _dup_key(kwargs: dict[str, Any]) -> tuple[Any, ...]:
    """Coarse exact-duplicate key: date + aircraft + duration + landings.
    Necessary but not sufficient for a duplicate — see DedupIndex, which
    additionally requires the route and departure time to be compatible.
    Shared by execute_import (silently skips exact matches) and
    find_conflicting_rows (must not also flag them as a near-match conflict
    needing review)."""
    return (
        kwargs["date"],
        kwargs.get("other_aircraft_registration"),
        kwargs.get("single_pilot_se"),
        kwargs.get("single_pilot_me"),
        kwargs.get("multi_pilot"),
        kwargs.get("landings_day"),
        kwargs.get("landings_night"),
    )


def _place_key(place: str | None) -> str | None:
    """Normalise a departure/arrival place for duplicate matching — the same
    4-char cleanup link_entries_to_aircraft applies when promoting a row to
    a managed aircraft, so a promoted row still matches its source row.
    None (unknown) for anything that doesn't reduce to a 4-char code."""
    if not place:
        return None
    clean = re.sub(r"[^A-Z0-9]", "", place.upper())[:4]
    return clean if len(clean) == 4 and clean != "ZZZZ" else None


def _dup_detail(
    departure: str | None, arrival: str | None, departure_time: time | None
) -> tuple[str | None, str | None, time | None]:
    return (_place_key(departure), _place_key(arrival), departure_time)


def _details_compatible(a: tuple[Any, ...], b: tuple[Any, ...]) -> bool:
    """Equal wherever both sides know the value — a missing route or time on
    either side is neutral, never a mismatch."""
    return all(x is None or y is None or x == y for x, y in zip(a, b, strict=True))


class DedupIndex:
    """Exact-duplicate lookup shared by the pilot and airframe logbook
    imports: a row is a duplicate of an existing entry when their coarse
    key matches AND their details are compatible (see _details_compatible)
    — for the pilot import, departure, arrival and departure time; for the
    airframe import, takeoff/landing time and counter readings.

    The coarse key alone is not enough: two genuinely different flights on
    the same day in the same aircraft routinely share duration and landings
    (an out-and-back pair of 0.5 h legs, or a day of identical training
    circuits), and keying on it alone silently dropped them as
    "duplicates" — or matched a row to the wrong flight of that day. The
    details can't simply be added to the key either, since entries where
    they genuinely aren't captured (a hand-entered or backfilled row) would
    then never match at all.
    """

    def __init__(self) -> None:
        self._by_key: dict[tuple[Any, ...], list[tuple[Any, ...]]] = {}

    def add(self, key: tuple[Any, ...], detail: tuple[Any, ...]) -> None:
        self._by_key.setdefault(key, []).append(detail)

    def contains(self, key: tuple[Any, ...], detail: tuple[Any, ...]) -> bool:
        return any(
            _details_compatible(detail, other) for other in self._by_key.get(key, [])
        )


def _add_kwargs(index: DedupIndex, kwargs: dict[str, Any]) -> None:
    index.add(_dup_key(kwargs), _kwargs_dup_detail(kwargs))


def _contains_kwargs(index: DedupIndex, kwargs: dict[str, Any]) -> bool:
    return index.contains(_dup_key(kwargs), _kwargs_dup_detail(kwargs))


def _kwargs_dup_detail(kwargs: dict[str, Any]) -> tuple[Any, ...]:
    return _dup_detail(
        kwargs.get("departure_icao"),
        kwargs.get("arrival_icao"),
        kwargs.get("departure_time"),
    )


def _fetch_existing_dedup_index(pilot_user_id: int) -> DedupIndex:
    from models import Aircraft, Flight, db  # pyright: ignore[reportMissingImports]
    from sqlalchemy import or_  # pyright: ignore[reportMissingImports]

    # Registration is Aircraft.registration for a managed-aircraft row, or
    # the free-text other_aircraft_registration for a standalone one.
    rows = (
        db.session.query(
            Flight.date,
            Flight.other_aircraft_registration,
            Aircraft.registration,
            Flight.single_pilot_se,
            Flight.single_pilot_me,
            Flight.multi_pilot,
            Flight.landings_day,
            Flight.landings_night,
            Flight.departure_icao,
            Flight.arrival_icao,
            Flight.departure_time,
        )
        .outerjoin(Aircraft, Aircraft.id == Flight.aircraft_id)
        .filter(
            or_(
                Flight.pic_user_id == pilot_user_id,
                Flight.second_crew_user_id == pilot_user_id,
            )
        )
    )
    index = DedupIndex()
    for row in rows:
        index.add(
            (
                row[0],
                row[2] or row[1],
                _num(row[3]),
                _num(row[4]),
                _num(row[5]),
                row[6],
                row[7],
            ),
            _dup_detail(row[8], row[9], row[10]),
        )
    return index


def _assign_pilot_identity(kwargs: dict[str, Any], pilot_user_id: int) -> None:
    """Put *pilot_user_id* into the correct crew slot for one row (mutates
    *kwargs* in place), based on its function_* breakdown.

    A personal-logbook row's "PIC name" column (already in kwargs["pic_name"]
    by the time this runs) records the actual PIC's name as free text,
    independent of which slot the importing pilot occupies on that row. When
    the row shows dual-received or copilot time and no PIC time, the
    importing pilot was not the PIC — they belong in the second_crew_* slot
    (as student or copilot) instead, leaving pic_user_id unset so pic_name's
    free-text name remains the row's only PIC identity. Any other case (PIC
    time logged, instructor time logged, or no function breakdown at all —
    e.g. a source file with no "Pilot function" column) keeps pic_user_id as
    the importing pilot, matching this app's original single-slot behaviour.
    """
    from models import CrewRole  # pyright: ignore[reportMissingImports]

    function_pic = kwargs.get("function_pic")
    function_dual = kwargs.get("function_dual")
    function_copilot = kwargs.get("function_copilot")

    if not function_pic and function_dual:
        kwargs["second_crew_user_id"] = pilot_user_id
        kwargs["second_crew_role"] = CrewRole.STUDENT
    elif not function_pic and function_copilot:
        kwargs["second_crew_user_id"] = pilot_user_id
        kwargs["second_crew_role"] = CrewRole.COPILOT
    else:
        kwargs["pic_user_id"] = pilot_user_id


def execute_import(
    parsed: ParsedFile,
    mapping: dict[str, str],
    pilot_user_id: int,
    batch_id: int,
    opening_balance: dict[str, Any] | None = None,
    skip_row_nums: set[int] | None = None,
) -> ImportResult:
    """Create standalone Flight rows (aircraft_id NULL) from *parsed* using
    *mapping*.

    Returns an ImportResult describing what happened.  Entries are added to
    db.session but NOT committed — the caller commits after also saving the
    batch/mapping records. *skip_row_nums* (1-based, matching the row
    numbering used throughout this module) lets the caller carve out rows
    it's handling separately — e.g. near-match conflicts routed to the
    interactive review step in app/pilots/routes.py — so they're excluded
    entirely from this pass (not counted as imported, duplicate, or skipped).
    """
    from models import Flight, db  # pyright: ignore[reportMissingImports]

    result = ImportResult()
    date_idx = _date_col_index(parsed.norm_cols, mapping)
    col_index = {col: i for i, col in enumerate(parsed.norm_cols)}
    skip_row_nums = skip_row_nums or set()

    entries_to_add: list[Flight] = []

    # Duplicate detection: re-importing the same file — either by mistake, or
    # deliberately after appending new rows to the source spreadsheet, which
    # is the expected workflow for keeping an import-based logbook current —
    # must only add genuinely new rows, not double up everything already
    # imported. Match on date + aircraft + the duration/landings figures,
    # with departure/arrival place & time only required to agree where both
    # sides actually record them — see DedupIndex.
    existing = _fetch_existing_dedup_index(pilot_user_id)

    for row_num, row in enumerate(parsed.data_rows, start=1):
        if row_num in skip_row_nums:
            continue
        if _is_subtotal_row(row, date_idx):
            result.subtotals += 1
            continue

        date_val = _parse_row_date(row, mapping, col_index)
        if date_val is None:
            raw_date = (
                row[date_idx] if date_idx is not None and date_idx < len(row) else None
            )
            result.skipped.append((row_num, f"unparseable date: {raw_date!r}"))
            continue

        kwargs, source_total, parse_warnings = _build_entry_kwargs(
            row, mapping, col_index, date_val
        )
        _assign_pilot_identity(kwargs, pilot_user_id)
        kwargs["import_batch_id"] = batch_id
        kwargs["source"] = "import"
        for col, target, raw_repr in parse_warnings:
            result.parse_warnings.append((row_num, col, target, raw_repr))

        if _contains_kwargs(existing, kwargs):
            result.duplicates.append(
                (
                    row_num,
                    _(
                        "matches an entry already in your logbook "
                        "(same date, aircraft, duration and landings)"
                    ),
                )
            )
            continue
        _add_kwargs(existing, kwargs)

        if source_total is not None:
            computed = round(
                sum(
                    float(kwargs.get(f) or 0)
                    for f in ("single_pilot_se", "single_pilot_me", "multi_pilot")
                ),
                1,
            )
            if abs(source_total - computed) >= 0.15:
                result.total_mismatch_warnings.append((row_num, source_total, computed))

        entries_to_add.append(Flight(**kwargs))

    result.imported = len(entries_to_add)
    for e in entries_to_add:
        db.session.add(e)

    # Opening balance — synthetic entry dated one day before earliest imported.
    # Only one opening-balance entry ever makes sense per pilot — re-importing
    # with opening-balance values filled in again must not create a second one.
    if opening_balance and any(v for v in opening_balance.values() if v):
        ob_exists = (
            db.session.query(Flight.id)
            .filter_by(pic_user_id=pilot_user_id, notes=OPENING_BALANCE_NOTE)
            .first()
            is not None
        )
        if ob_exists:
            result.duplicates.append(
                (
                    0,
                    _(
                        "opening balance: an opening balance entry already "
                        "exists for this pilot — not created again"
                    ),
                )
            )
        else:
            earliest = (
                min(e.date for e in entries_to_add) if entries_to_add else date.today()
            )
            from datetime import timedelta as _td

            balance_date = earliest - _td(days=1)
            for values in _opening_balance_rows(opening_balance):
                db.session.add(
                    Flight(
                        pic_user_id=pilot_user_id,
                        import_batch_id=batch_id,
                        source="import",
                        date=balance_date,
                        notes=OPENING_BALANCE_NOTE,
                        **values,
                    )
                )
            result.has_opening_balance = True

    return result


_OPENING_BALANCE_FIELDS = (
    "night_time",
    "instrument_time",
    "single_pilot_se",
    "single_pilot_me",
    "multi_pilot",
    "function_pic",
    "function_copilot",
    "function_dual",
    "function_instructor",
)
# A flight row's hour columns hold at most 999.9 (NUMERIC(4,1)); splitting
# by 990 leaves room for the last row's rounding remainder.
_ROW_HOURS_SPLIT = Decimal(990)


def _opening_balance_rows(balance: dict[str, Any]) -> list[dict[str, Any]]:
    """The opening balance as flight-row values: one row, or as many rows as
    its largest total needs when a total reaches 1000 h — each total spread
    over them so the rows add up exactly (to 0.1 h)."""
    totals = {
        name: Decimal(str(balance[name]))
        for name in _OPENING_BALANCE_FIELDS
        if balance.get(name)
    }
    largest = max(totals.values(), default=Decimal(0))
    count = max(
        1, int((largest / _ROW_HOURS_SPLIT).to_integral_value(rounding=ROUND_CEILING))
    )
    rows: list[dict[str, Any]] = [
        dict.fromkeys(_OPENING_BALANCE_FIELDS) for _n in range(count)
    ]
    for name, total in totals.items():
        part = (total / count).quantize(Decimal("0.1"), rounding=ROUND_DOWN)
        for row in rows:
            row[name] = part
        rows[-1][name] = total - part * (count - 1)
    return rows


# ── Near-match conflict detection (possible corrections) ───────────────────────

_CANDIDATE_MIN_SCORE = 3
_CANDIDATE_DURATION_TOLERANCE = 1.0


@dataclass
class ConflictRow:
    """A parsed row that isn't an exact duplicate but scores highly enough
    against one or more existing entries to plausibly be an edited version
    of one of them — needs a human decision, not a guess."""

    row_num: int
    kwargs: dict[str, Any]
    candidates: list[tuple[float, int]]  # (score, existing_entry_id), best first


def _kwargs_duration(kwargs: dict[str, Any]) -> float | None:
    parts = [
        kwargs.get(f) for f in ("single_pilot_se", "single_pilot_me", "multi_pilot")
    ]
    vals = [float(p) for p in parts if p is not None]
    return round_hours(sum(vals)) if vals else None


def _score_candidate(kwargs: dict[str, Any], existing: Any) -> float:
    """Score how likely *existing* (a Flight row) is the same real-world
    flight as *kwargs* (a freshly parsed row), across 7 points: registration,
    departure, arrival, departure time, arrival time, total duration,
    landings. A point only counts toward the score if both sides have data
    for it — missing data on either side is neutral, never a mismatch, so a
    row whose route/time isn't captured on one side can still be recognised
    via duration + landings alone. The two time points can be fractional —
    see services.time_band_matching.
    """
    from services.time_band_matching import (  # pyright: ignore[reportMissingImports]
        DEFAULT_OFFSET_HOURS,
        offset_ring_step_minutes,
        taxi_in_score,
        taxi_out_score,
        time_band_score,
    )

    score: float = 0.0

    reg_new = (kwargs.get("other_aircraft_registration") or "").strip().upper()
    reg_old = (existing.display_registration or "").strip().upper()
    if reg_new and reg_old and reg_new == reg_old:
        score += 1

    dep_new = (kwargs.get("departure_icao") or "").strip().upper()
    dep_old = (existing.departure_icao or "").strip().upper()
    if dep_new and dep_old and dep_new == dep_old:
        score += 1

    arr_new = (kwargs.get("arrival_icao") or "").strip().upper()
    arr_old = (existing.arrival_icao or "").strip().upper()
    if arr_new and arr_old and arr_new == arr_old:
        score += 1

    # Same-pair (existing.departure_time/arrival_time set) is scored tight,
    # expecting a near-exact repeat of the same real instant, with a ring
    # width of 1/3 of the managed aircraft's flight_counter_offset — pilots
    # log to a fixed precision (0.1h/6min at the 0.3h default), so a flat
    # few-minutes tolerance would put an ordinary rounding difference in the
    # wrong ring. Falls back to the model's own 0.3h default when this row
    # has no managed aircraft to read a real offset from. Cross-pair
    # (existing only has takeoff_time/landing_time — an airframe-import
    # placeholder, e.g. a hand-entered row from before this pilot ever ran
    # a logbook import) is scored by whether this time falls within the
    # taxi window that offset allows (see
    # services.time_band_matching.taxi_out_score) — this needs a *real*
    # managed-aircraft offset, so a standalone
    # existing row (no aircraft_id, e.g. a rental logged nowhere else) has
    # this comparison skipped entirely rather than guessing one.
    offset_hours = (
        float(existing.aircraft.flight_counter_offset) if existing.aircraft else None
    )
    same_pair_step = offset_ring_step_minutes(
        offset_hours if offset_hours is not None else DEFAULT_OFFSET_HOURS
    )

    dep_time_new = kwargs.get("departure_time")
    if existing.departure_time is not None:
        score += time_band_score(
            dep_time_new, (existing.departure_time,), same_pair_step
        )
    elif offset_hours is not None:
        score += taxi_out_score(dep_time_new, existing.takeoff_time, offset_hours)

    arr_time_new = kwargs.get("arrival_time")
    if existing.arrival_time is not None:
        score += time_band_score(arr_time_new, (existing.arrival_time,), same_pair_step)
    elif offset_hours is not None:
        score += taxi_in_score(existing.landing_time, arr_time_new, offset_hours)

    dur_new = _kwargs_duration(kwargs)
    dur_old = existing.total_flight_time
    if (
        dur_new is not None
        and dur_old is not None
        and abs(dur_new - dur_old) <= _CANDIDATE_DURATION_TOLERANCE
    ):
        score += 1

    land_day = kwargs.get("landings_day")
    land_night = kwargs.get("landings_night")
    if (
        land_day is not None
        and land_night is not None
        and existing.landings_day is not None
        and existing.landings_night is not None
        and land_day == existing.landings_day
        and land_night == existing.landings_night
    ):
        score += 1

    return score


def full_tenant_ids(user_id: int) -> set[int]:
    """Organisations whose aircraft a pilot's logbook may be matched against.

    Only full memberships: a Personal membership (with or without a
    personal logbook) gives no aircraft access, so its organisation's
    aircraft and their flights are never offered or written to.
    """
    from models import TenantUser  # pyright: ignore[reportMissingImports]

    return {
        row.tenant_id
        for row in TenantUser.query.filter_by(
            user_id=user_id, access_scope="full"
        ).all()
    }


def find_conflicting_rows(
    parsed: ParsedFile,
    mapping: dict[str, str],
    pilot_user_id: int,
    exclude_row_nums: set[int] | None = None,
) -> list[ConflictRow]:
    """Find rows that aren't an exact duplicate but plausibly match an
    existing entry closely enough (score >= _CANDIDATE_MIN_SCORE) to need a
    human decision: keep the existing entry, overwrite it with the new data,
    or import as a genuinely separate new entry.

    Skips subtotal rows, rows with an unparseable date, and exact duplicates
    (same as execute_import's own dedup — an unmodified re-upload scores the
    maximum on every point, so without this check it would incorrectly be
    routed to review instead of being silently skipped), plus any row_num in
    *exclude_row_nums* — typically rows already resolved in an earlier pass
    of this same review.

    Candidates also include *unclaimed* rows (pic_user_id AND
    second_crew_user_id both NULL) on a managed aircraft belonging to one of
    the pilot's own tenants — typically a hand-entered airframe-log row from
    before this pilot ever ran a logbook import. Without this, those rows
    are invisible to both this check and execute_import's own dedup (both
    only look at rows already linked to *pilot_user_id*), so re-importing a
    personal logbook can never discover that the real-world flight is
    already logged from the airframe side — it silently creates a second,
    duplicate Flight row instead of surfacing a conflict to resolve.
    """
    from models import (  # pyright: ignore[reportMissingImports]
        Aircraft,
        Flight,
    )
    from sqlalchemy import and_, or_  # pyright: ignore[reportMissingImports]

    exclude_row_nums = exclude_row_nums or set()
    date_idx = _date_col_index(parsed.norm_cols, mapping)
    col_index = {col: i for i, col in enumerate(parsed.norm_cols)}
    existing = _fetch_existing_dedup_index(pilot_user_id)
    conflicts: list[ConflictRow] = []

    tenant_ids = sorted(full_tenant_ids(pilot_user_id))

    for row_num, row in enumerate(parsed.data_rows, start=1):
        if row_num in exclude_row_nums:
            continue
        if _is_subtotal_row(row, date_idx):
            continue
        date_val = _parse_row_date(row, mapping, col_index)
        if date_val is None:
            continue

        kwargs, _source_total, _parse_warnings = _build_entry_kwargs(
            row, mapping, col_index, date_val
        )
        if _contains_kwargs(existing, kwargs):
            continue  # exact duplicate — execute_import's own dedup handles this

        same_day_filters = [
            Flight.pic_user_id == pilot_user_id,
            Flight.second_crew_user_id == pilot_user_id,
        ]
        if tenant_ids:
            same_day_filters.append(
                and_(
                    Flight.pic_user_id.is_(None),
                    Flight.second_crew_user_id.is_(None),
                    Flight.aircraft_id.in_(
                        Aircraft.query.with_entities(Aircraft.id).filter(
                            Aircraft.tenant_id.in_(tenant_ids)
                        )
                    ),
                )
            )
        same_day = Flight.query.filter(
            or_(*same_day_filters),
            Flight.date == date_val,
        ).all()
        scored = []
        for candidate in same_day:
            score = _score_candidate(kwargs, candidate)
            # A cancelled-before-takeoff engine run may have nothing but
            # the route to score on — still offer it (and let
            # split_auto_merges merge it).
            if _is_no_takeoff_match(kwargs, candidate):
                score = max(score, float(_CANDIDATE_MIN_SCORE))
            if score >= _CANDIDATE_MIN_SCORE:
                scored.append((score, candidate.id))
        if scored:
            scored.sort(key=lambda t: -t[0])
            conflicts.append(
                ConflictRow(row_num=row_num, kwargs=kwargs, candidates=scored)
            )

    return conflicts


# ── Merging a row into an existing entry ─────────────────────────────────────

# Fields a merge never takes from the parsed row: the date and route are
# what matched it to the existing entry in the first place.
_MERGE_SKIP_FIELDS = frozenset({"date", "departure_icao", "arrival_icao"})
_OTHER_AIRCRAFT_FIELDS = frozenset(
    {"other_aircraft_type", "other_aircraft_type_icao", "other_aircraft_registration"}
)


def merge_into_existing(
    existing: Any, kwargs: dict[str, Any], pilot_user_id: int, *, fill_only: bool
) -> None:
    """Apply a parsed row's *kwargs* onto *existing* (a Flight), as the same
    real-world flight. Caller must commit.

    *fill_only* (an automatic merge with an entry logged from the airframe
    side) only fills fields that are still empty. Otherwise (the review
    step's "overwrite") the row's values replace the existing ones. Either
    way an empty cell in the file never clears data already on the entry —
    it means "not recorded here", e.g. the pilot logbook has no column for
    the airframe log's remarks — and a managed-aircraft row never gets the
    free-text other_aircraft_* fields (its aircraft comes from the Aircraft
    join, see link_entries_to_aircraft).
    """
    # A flight another pilot is linked to: the shared-flight rules apply, so
    # the import only fills what is still empty and never moves or removes
    # that pilot (an "overwrite" used to push them off their own flight).
    others = {existing.pic_user_id, existing.second_crew_user_id} - {
        None,
        pilot_user_id,
    }
    if others:
        fill_only = True
    for field_name, value in kwargs.items():
        if value is None or field_name in _MERGE_SKIP_FIELDS:
            continue
        if existing.aircraft_id is not None and field_name in _OTHER_AIRCRAFT_FIELDS:
            continue
        current = getattr(existing, field_name)
        if field_name == "notes" and current and current != value:
            if fill_only and value not in current:
                existing.notes = f"{current}\n{value}"
            elif not fill_only:
                existing.notes = value
            continue
        if not fill_only or current is None:
            setattr(existing, field_name, value)

    ident: dict[str, Any] = dict(kwargs)
    _assign_pilot_identity(ident, pilot_user_id)
    if not others:
        existing.pic_user_id = ident.get("pic_user_id")
        existing.second_crew_user_id = ident.get("second_crew_user_id")
        existing.second_crew_role = ident.get("second_crew_role")
    elif pilot_user_id not in (existing.pic_user_id, existing.second_crew_user_id):
        # Seat the importing pilot only in the slot the row asks for, if free.
        if ident.get("pic_user_id") == pilot_user_id and existing.pic_user_id is None:
            existing.pic_user_id = pilot_user_id
        elif (
            ident.get("second_crew_user_id") == pilot_user_id
            and existing.second_crew_user_id is None
        ):
            existing.second_crew_user_id = pilot_user_id
            existing.second_crew_role = ident.get("second_crew_role")
    _fill_engine_time(existing)


def _fill_engine_time(entry: Any) -> None:
    """A managed aircraft's engine_time (engine-run hours, summed for
    engine/propeller TBO) from the pilot's logged block time, when nothing
    better is known yet. Block time is engine time — the engine runs from
    block-off to block-on — whereas the airborne flight_time side is never
    derived from a personal logbook (see link_entries_to_aircraft)."""
    if entry.aircraft_id is None or entry.engine_time is not None:
        return
    parts = [entry.single_pilot_se, entry.single_pilot_me, entry.multi_pilot]
    vals = [float(p) for p in parts if p is not None]
    if vals:
        entry.engine_time = round_hours(sum(vals))


def _is_airframe_only(existing: Any) -> bool:
    """An entry logged only from the airframe side: on a managed aircraft,
    no pilot claimed it and no pilot figures recorded yet."""
    return (
        existing.aircraft_id is not None
        and existing.pic_user_id is None
        and existing.second_crew_user_id is None
        and existing.single_pilot_se is None
        and existing.single_pilot_me is None
        and existing.multi_pilot is None
    )


# Combined score of the two cross-pair time checks (block-off vs takeoff,
# block-on vs landing, each 0–1) needed to merge automatically: both inside
# their offset band, or one inside and the other within the first ring.
_AUTO_MERGE_MIN_TIME_SCORE = 1.75


def _is_strong_cross_match(kwargs: dict[str, Any], existing: Any) -> bool:
    """Same aircraft, same known route, and both clock times within the
    taxi window (the aircraft's block-to-airborne offset) of the airframe
    row's takeoff/landing times — strong enough to merge without asking."""
    from services.time_band_matching import (  # pyright: ignore[reportMissingImports]
        taxi_in_score,
        taxi_out_score,
    )

    reg_new = (kwargs.get("other_aircraft_registration") or "").strip().upper()
    if reg_new.replace("-", "") != (
        existing.display_registration or ""
    ).upper().replace("-", ""):
        return False
    dep, arr = (
        _place_key(kwargs.get("departure_icao")),
        _place_key(kwargs.get("arrival_icao")),
    )
    if not dep or not arr:
        return False
    if (dep, arr) != (
        _place_key(existing.departure_icao),
        _place_key(existing.arrival_icao),
    ):
        return False
    offset_hours = float(existing.aircraft.flight_counter_offset)
    score = taxi_out_score(
        kwargs.get("departure_time"), existing.takeoff_time, offset_hours
    ) + taxi_in_score(existing.landing_time, kwargs.get("arrival_time"), offset_hours)
    return score >= _AUTO_MERGE_MIN_TIME_SCORE


def _is_no_takeoff_match(kwargs: dict[str, Any], existing: Any) -> bool:
    """*kwargs* (a parsed pilot-log row) and *existing* (a flight logged only
    from the airframe side, on the same registration) are the same engine
    run that never took off — see services.no_takeoff_matching."""
    from services.no_takeoff_matching import (  # pyright: ignore[reportMissingImports]
        PilotSide,
        airframe_side_of_flight,
        is_no_takeoff_pair,
    )

    if not _is_airframe_only(existing):
        return False
    reg_new = (kwargs.get("other_aircraft_registration") or "").upper()
    reg_old = (existing.display_registration or "").upper()
    if not reg_new or reg_new.replace("-", "") != reg_old.replace("-", ""):
        return False
    pilot = PilotSide(
        departure_icao=kwargs.get("departure_icao"),
        arrival_icao=kwargs.get("arrival_icao"),
        departure_time=kwargs.get("departure_time"),
        arrival_time=kwargs.get("arrival_time"),
        block_time=_kwargs_duration(kwargs),
        landings_day=kwargs.get("landings_day"),
        landings_night=kwargs.get("landings_night"),
    )
    return is_no_takeoff_pair(airframe_side_of_flight(existing), pilot)


def plan_bulk_overwrites(
    conflicts: list[Any], resolved: dict[str, str]
) -> tuple[list[tuple[Any, int]], list[Any]]:
    """For the review page's "overwrite all remaining" action: pair each
    remaining conflict row (a ConflictRow or AirframeConflictRow — anything
    with .candidates sorted best match first) with its best-scoring
    candidate. Returns (planned, left_for_review).

    Two rows never overwrite the same existing flight: a candidate already
    overwritten during this review (a decision in *resolved*) or claimed by
    an earlier row in this pass is off limits, and a row whose best match
    is taken is left for a manual decision rather than falling back to a
    weaker candidate that may well be the wrong flight.
    """
    claimed = {
        int(decision.split(":", 1)[1])
        for decision in resolved.values()
        if decision.startswith("overwrite:")
    }
    planned: list[tuple[Any, int]] = []
    left: list[Any] = []
    for conflict in conflicts:
        best_id = conflict.candidates[0][1]
        if best_id in claimed:
            left.append(conflict)
            continue
        claimed.add(best_id)
        planned.append((conflict, best_id))
    return planned, left


def split_auto_merges(
    conflicts: list[ConflictRow],
) -> tuple[list[tuple[ConflictRow, int]], list[ConflictRow]]:
    """Split near-match *conflicts* into (auto_merges, needs_review).

    A row merges automatically — no human decision needed — when exactly
    one of its candidates is an entry logged only from the airframe side
    (see _is_airframe_only) and that candidate is a strong match (see
    _is_strong_cross_match, or _is_no_takeoff_match for an engine run that
    never took off): the two sides then simply complement each
    other, there's nothing to choose between. Each existing entry is
    claimed by at most one row; anything else goes to review.
    """
    from models import Flight, db  # pyright: ignore[reportMissingImports]

    auto: list[tuple[ConflictRow, int]] = []
    review: list[ConflictRow] = []
    claimed: set[int] = set()
    for conflict in conflicts:
        strong = [
            cid
            for _score, cid in conflict.candidates
            if (existing := db.session.get(Flight, cid)) is not None
            and _is_airframe_only(existing)
            and (
                _is_strong_cross_match(conflict.kwargs, existing)
                or _is_no_takeoff_match(conflict.kwargs, existing)
            )
        ]
        if len(strong) == 1 and strong[0] not in claimed:
            claimed.add(strong[0])
            auto.append((conflict, strong[0]))
        else:
            review.append(conflict)
    return auto, review


def link_entries_to_aircraft(entries: list[Any]) -> int:
    """Promote each standalone Flight row (aircraft_id NULL,
    other_aircraft_registration set) in *entries* to a managed aircraft, for
    any whose registration matches an Aircraft belonging to one of the row's
    pic/second-crew pilot's own tenants. Returns the count promoted. Caller
    must commit.

    Unified-model note: this used to create a brand-new FlightEntry +
    FlightCrew and link the pilot's existing PilotLogbookEntry to it via
    flight_id. There's only one row now, so promotion is just updating
    aircraft_id (+ clearing the free-text other_aircraft_* fields) on the
    row that already exists — no second row, no separate crew row (the
    row's pic_user_id/pic_name are already whatever the CSV import set).
    """
    from models import (  # pyright: ignore[reportMissingImports]
        Aircraft,
        User,
        db,
    )

    def _norm_reg(reg: str) -> str:
        return reg.upper().replace("-", "").replace(" ", "")

    ac_by_tenant: dict[int, dict[str, Any]] = {}
    for ac in Aircraft.query.all():
        ac_by_tenant.setdefault(ac.tenant_id, {})[_norm_reg(ac.registration)] = ac

    pilot_tenant_ids: dict[int, set[int]] = {}

    def _tenants_for_pilot(pilot_user_id: int) -> set[int]:
        if pilot_user_id not in pilot_tenant_ids:
            pilot_tenant_ids[pilot_user_id] = full_tenant_ids(pilot_user_id)
        return pilot_tenant_ids[pilot_user_id]

    def _place_icao(place: str | None) -> str:
        if not place:
            return "ZZZZ"
        clean = re.sub(r"[^A-Z0-9]", "", place.upper())[:4]
        return clean if len(clean) == 4 else "ZZZZ"

    promoted = 0
    for entry in entries:
        if entry.aircraft_id is not None or not entry.other_aircraft_registration:
            continue
        pilot_user_id = entry.pic_user_id or entry.second_crew_user_id
        if pilot_user_id is None:
            continue
        norm_reg = _norm_reg(entry.other_aircraft_registration)
        ac = None
        for tid in _tenants_for_pilot(pilot_user_id):
            ac = ac_by_tenant.get(tid, {}).get(norm_reg)
            if ac is not None:
                break
        if ac is None:
            continue

        entry.aircraft_id = ac.id
        entry.departure_icao = _place_icao(entry.departure_icao)
        entry.arrival_icao = _place_icao(entry.arrival_icao)
        entry.other_aircraft_type = None
        entry.other_aircraft_type_icao = None
        entry.other_aircraft_registration = None
        entry.source = "logbook_import"

        # The airframe-side figures (flight_time_counter_*/flight_time —
        # airborne time) and the engine counter readings aren't known from
        # a personal logbook and stay NULL: no supposition, interpolation,
        # or guessed counter value gets invented here (a previous version
        # seeded a rough engine_time_counter estimate, which
        # services/component_limits.py would then have summed for TBO).
        # flight_time staying NULL is also what keeps the flight list's
        # needs-attention icon (source == "logbook_import" and flight_time
        # is None) lit until a human, or an airframe-log import, fills it
        # in. The pilot's block time is a real engine-run figure, though,
        # so it does go to engine_time.
        _fill_engine_time(entry)

        if not entry.pic_name:
            pilot_user = db.session.get(User, pilot_user_id)
            if pilot_user:
                entry.pic_name = pilot_user.name or pilot_user.email

        promoted += 1

    return promoted
