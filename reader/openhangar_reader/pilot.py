"""Pilot-logbook rows (EASA "Pilots Log Book") from cell images (#695).

The same approach as the airframe logbook (airframe.py): the model's scores,
made coherent across the page. Here the times hold each other in check: the
total is the arrival minus the departure, and the single-pilot and
function-time columns mostly repeat that total. Dates never go back, ditto
marks repeat the row above, a departure is usually the previous arrival,
known aircraft and airfields are preferred. Matching rows to recorded
flights is left to the app, which has the whole database at hand.
"""

import math
from datetime import date, timedelta
from typing import Any

import numpy as np

from .airframe import (
    DIGITS,
    DOUBT,
    LETTERS,
    _img,
    _new_name,
    _pick,
    ditto,
)
from .pages import has_ink

# Function and time-category columns: a duration, usually the row's total.
DURATIONS = (
    "night",
    "ifr",
    "se",
    "me",
    "multi",
    "pic_time",
    "copilot",
    "dual",
    "instructor",
)
_MAX_BLOCK = 8 * 60  # minutes: longer single flights are left to the reader


def filled_rows(cells: dict[tuple[int, str], np.ndarray], rows: int) -> list[int]:
    """Rows with handwriting in at least three of the main columns."""
    main = ("date", "from", "to", "departure", "arrival", "total")
    return [
        r
        for r in range(1, rows + 1)
        if sum(has_ink(cells[(r, f)]) for f in main if (r, f) in cells) >= 3
    ]


def _hm(minutes: int) -> str:
    return f"{minutes // 60}:{minutes % 60:02d}"


def _clock(minutes: int) -> str:
    return f"{minutes // 60:02d}{minutes % 60:02d}"


def _variants(text: str, length: int) -> set[str]:
    """The reading and every one-digit change of it (the model's usual slip)."""
    digits = "".join(c for c in text if c.isdigit())
    out = {digits} | {
        digits[:j] + c + digits[j + 1 :] for j in range(len(digits)) for c in DIGITS
    }
    return {v for v in out if len(v) == length}


def _clock_values(text: str) -> list[int]:
    digits = "".join(c for c in text if c.isdigit())
    if len(digits) == 3:
        digits = "0" + digits  # "830": a leading zero left out or missed
    elif len(digits) == 5:
        # One digit too many: each one left out in turn.
        return sorted(
            {m for j in range(5) for m in _clock_values(digits[:j] + digits[j + 1 :])}
        )
    out = set()
    for v in _variants(digits, 4):
        h, m = int(v[:2]), int(v[2:])
        if h < 24 and m < 60:
            out.add(h * 60 + m)
    return sorted(out)


def _duration_values(text: str) -> list[int]:
    """h:mm readings (3 digits) and their one-digit variants, in minutes."""
    out = set()
    for v in _variants(text, 3):
        h, m = int(v[0]), int(v[1:])
        if m < 60 and 0 < h * 60 + m <= _MAX_BLOCK:
            out.add(h * 60 + m)
    return sorted(out)


def _times(reader: Any, cells: dict, r: int) -> tuple[dict[str, Any], str]:
    """Departure, arrival and total read together: arrival = departure +
    total; each candidate scored on all three cells."""
    dep_cell, arr_cell, tot_cell = (
        cells[(r, "departure")],
        cells[(r, "arrival")],
        cells[(r, "total")],
    )
    deps = _clock_values(reader.read(_img(dep_cell), DIGITS))
    # The single-pilot and PIC columns usually repeat the total: their
    # readings are candidates and their scores evidence for it too.
    echoes = [
        cells[(r, name)]
        for name in ("se", "pic_time")
        if (r, name) in cells and has_ink(cells[(r, name)])
    ]
    totals = sorted(
        {
            m
            for c in (tot_cell, *echoes)
            for m in _duration_values(reader.read(_img(c), DIGITS + ":"))
        }
    )
    arrs = _clock_values(reader.read(_img(arr_cell), DIGITS))
    if not totals and deps and arrs:
        totals = sorted(
            {
                (a - d) % 1440
                for d in deps
                for a in arrs
                if 0 < (a - d) % 1440 <= _MAX_BLOCK
            }
        )
    if not totals:
        return {"departure": None, "arrival": None, "total": None}, "doubtful"
    if not deps:
        # No departure written: the total alone, from its own cells.
        hs = [reader.encode(_img(c)) for c in (tot_cell, *echoes)]
        ranked = sorted(
            ((sum(reader.score(h, _hm(t)) for h in hs), _hm(t)) for t in totals),
            reverse=True,
        )
        value, source = _pick(ranked)
        return {"departure": None, "arrival": None, "total": value}, source
    hd, ha, ht = (
        reader.encode(_img(dep_cell)),
        reader.encode(_img(arr_cell)),
        reader.encode(_img(tot_cell)),
    )
    dep_s = {d: reader.score(hd, _clock(d)) for d in deps}
    he = [reader.encode(_img(c)) for c in echoes]
    tot_s = {
        t: reader.score(ht, _hm(t)) + sum(reader.score(h, _hm(t)) for h in he)
        for t in totals
    }
    arr_s: dict[int, float] = {}
    scored = []
    for d in deps:
        for t in totals:
            a = (d + t) % 1440
            if a not in arr_s:
                arr_s[a] = reader.score(ha, _clock(a))
            scored.append((dep_s[d] + tot_s[t] + arr_s[a], d, t, a))
    scored.sort(reverse=True)
    source = (
        "doubtful"
        if len(scored) > 1 and scored[0][0] - scored[1][0] < DOUBT
        else "read"
    )
    _s, d, t, a = scored[0]
    return {
        "departure": f"{d // 60:02d}:{d % 60:02d}",
        "arrival": f"{a // 60:02d}:{a % 60:02d}",
        "total": _hm(t),
    }, source


DITTO_MARKS = ("//", "/", '"')
_MATCH_MINUTES = 3


def _minutes(text: Any) -> int | None:
    """'HH:MM' or 'h:mm' as minutes."""
    if not text or ":" not in str(text):
        return None
    h, m = str(text).split(":", 1)
    return int(h) * 60 + int(m) if h.isdigit() and m.isdigit() else None


def _match(
    recent: list[dict[str, Any]],
    fields: dict,
    after: date | None,
    used: set[Any] | None = None,
) -> Any:
    """The recorded flight this row is (not before `after`): both airfields
    and a departure within 10 minutes (or, none written, the same total);
    failing that, one airfield (the other may be misread) with both the
    departure and the total agreeing (±3 min)."""
    dep = _minutes(fields["departure"]["value"])
    total = _minutes(fields["total"]["value"])
    places = (fields["from"]["value"], fields["to"]["value"])
    # The logbook runs forward: the earliest flight on/after the row above,
    # each recorded flight matched once.
    candidates = [
        f
        for f in recent
        if (after is None or date.fromisoformat(f["date"]) >= after)
        and f.get("id") not in (used or set())
    ]

    def close(a: int | None, b: int | None, limit: int) -> bool:
        return a is not None and b is not None and abs(a - b) <= limit

    for f in candidates:
        if places == (f.get("from"), f.get("to")):
            f_dep = _minutes(f.get("departure"))
            if close(dep, f_dep, 10) or (
                dep is None and close(total, _minutes(f.get("total")), _MATCH_MINUTES)
            ):
                return f
    for f in candidates:
        same = sum(
            a == b for a, b in zip(places, (f.get("from"), f.get("to")), strict=True)
        )
        if (
            same == 1
            and close(dep, _minutes(f.get("departure")), _MATCH_MINUTES)
            and close(total, _minutes(f.get("total")), _MATCH_MINUTES)
        ):
            return f
    return None


def _canon(text: str) -> str:
    """A registration for comparing: 0 or D read for O, dashes ignored."""
    return text.upper().replace("0", "O").replace("D", "O").replace("-", "")


def _airframe_match(
    flights: list[dict[str, Any]],
    fields: dict,
    after: date | None = None,
    used: set[Any] | None = None,
) -> Any:
    """The aircraft's flight (recorded, or read from its airframe logbook in
    the same reading) that this pilot-log row is: its takeoff and landing
    within the row's block times (taxiing takes a while: up to 40 minutes
    each side) and at least one airfield in common (the other may be
    misread in either book)."""
    dep = _minutes(fields["departure"]["value"])
    arr = _minutes(fields["arrival"]["value"])
    if dep is None or arr is None:
        return None
    places = (fields["from"]["value"], fields["to"]["value"])
    for f in sorted(flights, key=lambda f: (f["date"], f.get("takeoff") or "")):
        if (after is not None and date.fromisoformat(f["date"]) < after) or f.get(
            "id"
        ) in (used or set()):
            continue
        takeoff, landing = _minutes(f.get("takeoff")), _minutes(f.get("landing"))
        if (
            any(
                a == b
                for a, b in zip(places, (f.get("from"), f.get("to")), strict=True)
            )
            and takeoff is not None
            and landing is not None
            and dep - 5 <= takeoff <= dep + 40
            and arr - 40 <= landing <= arr + 5
        ):
            return f
    return None


def _choice(
    reader: Any,
    cell: np.ndarray,
    chars: str,
    options: list[str],
    max_dist: int,
    previous: Any,
) -> tuple[Any, str]:
    """A ditto mark (the previous value), a known value, or the model's own
    reading (doubtful): all scored by the model."""
    free = reader.read(_img(cell), chars, max_len=6).strip()[:10]
    same = next((o for o in options if _canon(o) == _canon(free)), None)
    if same is not None and len(free) >= 3:
        free = same  # the known value, misread only in 0/O or a dash
    candidates = list(
        dict.fromkeys(
            [*options, *(_new_name(free, options, max_dist) if len(free) >= 3 else [])]
        )
    )
    marks = list(DITTO_MARKS) if previous else []
    if not candidates and not marks:
        return None, "doubtful"
    ranked = reader.best(_img(cell), [*candidates, *marks])
    value, source = _pick(ranked)
    if value in DITTO_MARKS:
        return previous, "implied"
    return value, "doubtful" if value not in options else source


def read_pilot(
    reader: Any, cells: dict, layout_rows: int, ctx: dict[str, Any]
) -> list[dict[str, Any]]:
    """Proposed rows for one pilot-logbook spread.

    ctx: {"today", "recent": [{"id", "date", "from", "to", "departure",
    "arrival", "total", "registration", "type", "pic"}, ...] (the pilot's
    recorded flights, oldest first), "airfields": {code: uses},
    "registrations": [...], "types": [...], "pic_names": [...],
    "airfield_codes": [...], "aircraft_flights": [{"id", "date", "from",
    "to", "takeoff", "landing"}, ...] (the hangar's aircraft's recorded
    flights, e.g. from airframe-logbook photos)}."""
    rows = filled_rows(cells, layout_rows)
    if not rows:
        return []
    today = date.fromisoformat(ctx["today"]) if ctx.get("today") else date.today()
    recent = ctx.get("recent") or []
    last = recent[-1] if recent else {}
    freq = ctx.get("airfields") or {}
    common = sorted(freq, key=lambda c: freq[c], reverse=True)[:25]
    valid = set(ctx["airfield_codes"]) if ctx.get("airfield_codes") else None
    known = {
        "registration": list(ctx.get("registrations") or []),
        "type": list(ctx.get("types") or []),
        "pic": list(dict.fromkeys(["SELF", *(ctx.get("pic_names") or [])])),
    }
    widest_date = max((cells[(r, "date")].shape[1] for r in rows), default=1)
    # No counters place a pilot-log page in time: rows matching recorded
    # flights do; otherwise the first row's date is searched from a while
    # before the latest recorded flight, each next one from the row above.
    latest = date.fromisoformat(last["date"]) if last.get("date") else None
    earliest = latest - timedelta(days=120) if latest else today - timedelta(days=365)
    prev: dict[str, Any] = {
        "date": None,
        "to": last.get("to"),
        "registration": last.get("registration"),
        "type": last.get("type"),
        "pic": last.get("pic") or "SELF",
    }
    used: set[Any] = set()
    out = []
    for r in rows:
        fields: dict[str, dict[str, Any]] = {}

        def put(
            name: str,
            value: Any,
            source: str,
            fields: dict[str, dict[str, Any]] = fields,
        ) -> None:
            fields[name] = {"value": value, "source": source}

        # Airfields: model score + use; the departure leans to the previous arrival.
        for name in ("from", "to"):
            cell = cells[(r, name)]
            hidden = reader.encode(_img(cell))
            free = reader.read(_img(cell), LETTERS)
            options = [*common, *([prev["to"]] if prev["to"] else [])]
            extra = (
                _new_name(free, options, 1)
                if len(free) == 4 and (valid is None or free in valid)
                else []
            )
            candidates = list(dict.fromkeys([*options, *extra]))
            if not candidates:
                put(name, free or None, "doubtful")
                continue
            scored = []
            for code in candidates:
                s = reader.score(hidden, code) + 0.5 * math.log(1 + freq.get(code, 0))
                if name == "from" and code == prev["to"]:
                    s += 6
                scored.append((s, code))
            value, source = _pick(sorted(scored, reverse=True))
            put(
                name,
                value,
                "doubtful" if value not in freq and value != prev["to"] else source,
            )
        prev["to"] = fields["to"]["value"]

        # Times, read together.
        times, source = _times(reader, cells, r)
        for name, value in times.items():
            put(name, value, source if value is not None else "doubtful")

        # Date: a recorded flight's, a ditto mark, or the likeliest date
        # on/after the previous one.
        match = _match(recent, fields, prev["date"], used) or _airframe_match(
            ctx.get("aircraft_flights") or [], fields, prev["date"], used
        )
        if match is not None:
            used.add(match.get("id"))
        cell = cells[(r, "date")]
        if match is not None:
            put("date", match["date"], "read")
        elif ditto(cell, widest_date) and prev["date"] is not None:
            put("date", prev["date"].isoformat(), "implied")
        else:
            start = prev["date"] or earliest
            # Near the row above; with none, no date is likelier than another.
            pull = 0.1 if prev["date"] is not None else 0.0
            window = [
                start + timedelta(days=k) for k in range((today - start).days + 1)
            ] or [start]
            texts = [d.strftime("%d/%m/%y") for d in window]
            ranked = sorted(
                (
                    (s - pull * texts.index(t), t)
                    for s, t in reader.best(_img(cell), texts)
                ),
                reverse=True,
            )
            value, source = _pick(ranked)
            put("date", window[texts.index(value)].isoformat(), source)
        prev["date"] = date.fromisoformat(fields["date"]["value"])

        # Aircraft and PIC.
        for name, chars, max_dist in (
            ("type", LETTERS + DIGITS + "-", 2),
            ("registration", LETTERS + DIGITS + "-", 2),
            ("pic", LETTERS + " .", 1),
        ):
            value, source = _choice(
                reader, cells[(r, name)], chars, known[name], max_dist, prev[name]
            )
            put(name, value, source)
            prev[name] = value or prev[name]

        # Time categories: empty, the row's total, or (night, IFR) part of it.
        total = times["total"]
        for name in DURATIONS:
            cell = cells.get((r, name))
            # Only the single-pilot and PIC columns usually repeat the total;
            # the others (night, dual, ...) must show real handwriting and are
            # read on their own: a few dark specks are no "dual" flight.
            part = name not in ("se", "pic_time")
            if cell is None or not has_ink(cell) or (part and (cell == 0).sum() < 80):
                put(name, None, "read")
                continue
            options = _duration_values(reader.read(_img(cell), DIGITS + ":"))
            texts = list(
                dict.fromkeys(
                    [
                        *([total] if total and not part else []),
                        *(_hm(m) for m in options),
                    ]
                )
            )
            if not texts:
                put(name, None, "doubtful")
                continue
            ranked = sorted(
                (
                    (s + (3.0 if t == total and not part else 0.0), t)
                    for s, t in reader.best(_img(cell), texts)
                ),
                reverse=True,
            )
            value, source = _pick(ranked)
            put(name, value, source)

        # Landings: single digits, mostly one, in one of the two columns.
        margins = {}
        for name, prior in (
            ("landings_day", {"1": 1.5, "2": 0.5}),
            ("landings_night", {"1": 1.0}),
        ):
            cell = cells.get((r, name))
            if cell is None or not has_ink(cell):
                put(name, None, "read")
                continue
            ranked = sorted(
                (
                    (s + prior.get(c, 0.0), c)
                    for s, c in reader.best(_img(cell), list(DIGITS))
                ),
                reverse=True,
            )
            value, source = _pick(ranked)
            put(name, int(value), source)
            margins[name] = ranked[0][0] - ranked[1][0]
        if len(margins) == 2:
            # Both columns seem written: the one with less ink is a stray mark.
            weaker = min(margins, key=lambda n: int((cells[(r, n)] == 0).sum()))
            put(weaker, None, "doubtful")

        # A row of the airframe page read alongside: the same flight, not a
        # recorded one.
        linked = match.get("airframe_row") if match is not None else None
        out.append(
            {
                "row": r,
                "status": "recorded" if match is not None and linked is None else "new",
                "flight_id": match.get("id")
                if match is not None and linked is None
                else None,
                "airframe_row": linked,
                "fields": fields,
            }
        )
    return out
