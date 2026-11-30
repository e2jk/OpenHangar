"""Airframe-logbook rows from cell images, cross-checked with what
OpenHangar already knows (#695).

The model alone reads about 60% of cells exactly; most of the accuracy comes
from coherence: counters chain from row to row and continue the recorded
flights, times fit the counter increment, dates never go back, a departure is
usually the previous arrival, ditto marks repeat the row above. Each value is
returned with where it came from — "read", "implied" (by the chain or a ditto
mark) or "doubtful" — for the review screen.
"""

import math
from datetime import date, timedelta
from typing import Any

import numpy as np
from PIL import Image

from .pages import has_ink

DIGITS = "0123456789"
LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
DOUBT = 2.0  # log-prob margin below which the best candidate is "doubtful"
BEAM = 8  # partial counter chains kept per row


def _dist(a: str, b: str) -> int:
    """Levenshtein distance."""
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _new_name(free: str, known: list[str], max_dist: int) -> list[str]:
    """The model's own reading as an extra candidate, but only when it isn't
    just a misreading of a known name (then the known name competes alone)."""
    if not free or any(_dist(free, k) <= max_dist for k in known):
        return []
    return [free]


def _img(cell: np.ndarray) -> Image.Image:
    return Image.fromarray(cell)


def _pick(ranked: list[tuple[float, str]]) -> tuple[str, str]:
    """(value, source) from candidates sorted best first."""
    if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < DOUBT:
        return ranked[0][1], "doubtful"
    return ranked[0][1], "read"


def filled_rows(cells: dict[tuple[int, str], np.ndarray], rows: int) -> list[int]:
    """Rows with handwriting in at least three of the main columns."""
    main = ("date", "from", "to", "takeoff", "flight", "engine")
    return [
        r
        for r in range(1, rows + 1)
        if sum(has_ink(cells[(r, f)]) for f in main if (r, f) in cells) >= 3
    ]


def ditto(cell: np.ndarray, widest: int) -> bool:
    """A ditto mark (or nothing): a short, narrow scribble."""
    return not has_ink(cell) or cell.shape[1] < 0.45 * widest


def counter_chain(
    reader, cells, rows, field, starts, hi, memo: dict | None = None
) -> tuple[float, list[float], list[str]]:
    # hi: the largest increment (hours), for every row or per row (a list).
    """The page's counter end values chosen together (Viterbi over tenths):
    each row starts where the previous ended, increments of 0.1..hi hours,
    the chain starting at one of the recorded counter values `starts`.
    Emission = the model's log-prob of the written "end/increment"."""
    states: dict[int, tuple[float, list[int]]] = {
        round(s * 10): (0.0, [round(s * 10)]) for s in starts
    }
    # Scores (and each cell's encoding) kept across chain runs on the same
    # page: the flight chain is run twice, the second time on a subset.
    memo = {} if memo is None else memo
    margins: list[float] = []
    for r in rows:
        cache: dict[tuple[int, int], float] = {}
        nxt: dict[int, tuple[float, list[int]]] = {}
        for e_prev, (cost, path) in states.items():
            row_hi = hi[rows.index(r)] if isinstance(hi, list) else hi
            for k in range(1, round(row_hi * 10) + 1):
                e = e_prev + k
                if (e, k) not in cache:
                    text = f"{e / 10:.1f}/{k / 10:.1f}"
                    if (r, field, text) not in memo:
                        if (r, field) not in memo:
                            memo[(r, field)] = reader.encode(_img(cells[(r, field)]))
                        memo[(r, field, text)] = reader.score(memo[(r, field)], text)
                    cache[(e, k)] = memo[(r, field, text)]
                c = cost - cache[(e, k)]
                if e not in nxt or c < nxt[e][0]:
                    nxt[e] = (c, path + [e])
        ranked = sorted(cache.values(), reverse=True)
        margins.append(ranked[0] - ranked[1] if len(ranked) > 1 else 99.0)
        states = dict(sorted(nxt.items(), key=lambda kv: kv[1][0])[:BEAM])
    path = min(states.values(), key=lambda v: v[0])[1]
    sources = ["read" if m >= DOUBT else "implied" for m in margins]
    return path[0] / 10, [e / 10 for e in path[1:]], sources


def read_airframe(
    reader, cells, layout_rows: int, ctx: dict[str, Any]
) -> list[dict[str, Any]]:
    """Proposed rows for one airframe-logbook spread.

    ctx: {"recent": [{"date", "from", "to", "flight_end", "engine_end"}, ...]
    (recorded flights, oldest first), "airfields": {code: uses},
    "pilots": [names], "previous_pilot": name}."""
    rows = filled_rows(cells, layout_rows)
    if not rows:
        return []
    recent = ctx.get("recent", [])
    flight_starts = [
        f["flight_end"] for f in recent if f.get("flight_end") is not None
    ] or [0.0]
    engine_starts = [
        f["engine_end"] for f in recent if f.get("engine_end") is not None
    ] or [0.0]
    # Both counters continue the same recorded flight: the flight chain
    # (read more reliably) picks it, the engine chain starts from its engine
    # value, then the flight chain is re-run with each row's flight time
    # bounded by its engine time (+0.1 for rounding).
    memo: dict = {}  # the page's counter scores, shared by the three chains
    flight0, flights, flight_src = counter_chain(
        reader, cells, rows, "flight", flight_starts[-40:], 3.0, memo
    )
    anchor_pair = next(
        (
            f
            for f in reversed(recent)
            if f.get("flight_end") is not None
            and round(f["flight_end"], 1) == round(flight0, 1)
        ),
        None,
    )
    engine_from = (
        [anchor_pair["engine_end"]]
        if anchor_pair and anchor_pair.get("engine_end") is not None
        else engine_starts[-40:]
    )
    engine0, engines, engine_src = counter_chain(
        reader, cells, rows, "engine", engine_from, 4.0, memo
    )
    engine_incs = [
        round(e - p, 1) for p, e in zip([engine0, *engines[:-1]], engines, strict=True)
    ]
    flight0, flights, flight_src = counter_chain(
        reader,
        cells,
        rows,
        "flight",
        [flight0],
        [max(0.1, i + 0.1) for i in engine_incs],
        memo,
    )
    by_flight = {
        round(f["flight_end"], 1): f for f in recent if f.get("flight_end") is not None
    }
    by_engine = {
        round(f["engine_end"], 1): f for f in recent if f.get("engine_end") is not None
    }

    freq = ctx.get("airfields", {}) or {}
    common = sorted(freq, key=lambda c: freq[c], reverse=True)[:25]
    widest = {
        f: max((cells[(r, f)].shape[1] for r in rows), default=1)
        for f in ("date", "pilot")
    }
    # The recorded flight the page continues from (where the counter chain
    # starts): its date and arrival anchor the page's first row.
    anchor = next(
        (
            f
            for f in reversed(recent)
            if f.get("flight_end") is not None
            and round(f["flight_end"], 1) == round(flight0, 1)
        ),
        None,
    )
    last_date = (
        date.fromisoformat(anchor["date"]) if anchor and anchor.get("date") else None
    )
    prev = {
        "to": anchor.get("to") if anchor else None,
        "pilot": ctx.get("previous_pilot"),
        "date": last_date,
        "flight": flight0,
        "engine": engine0,
    }
    ctx_today = date.fromisoformat(ctx["today"]) if ctx.get("today") else date.today()
    if ctx.get("airfield_codes") is not None:
        ctx = {**ctx, "airfield_codes": set(ctx["airfield_codes"])}
    out = []
    for i, r in enumerate(rows):
        fields: dict[str, dict[str, Any]] = {}

        def put(
            name: str,
            value: Any,
            source: str,
            fields: dict[str, dict[str, Any]] = fields,
        ) -> None:
            fields[name] = {"value": value, "source": source}

        # Date: ditto repeats the row above; otherwise the likeliest date on
        # or after the previous one (within 150 days).
        cell = cells[(r, "date")]
        if ditto(cell, widest["date"]) and prev["date"] is not None:
            put("date", prev["date"].isoformat(), "implied")
        else:
            start = prev["date"] or ctx_today - timedelta(days=365)
            window = [
                start + timedelta(days=k)
                for k in range(150)
                if start + timedelta(days=k) <= ctx_today
            ] or [start]
            texts = [d.strftime("%d/%m/%y") for d in window]
            # Entries follow each other closely: among similar readings, the
            # date nearer the previous flight wins (0.03 per day: a month ≈ 1).
            ranked = sorted(
                (
                    (s - 0.03 * texts.index(t), t)
                    for s, t in reader.best(_img(cell), texts)
                ),
                reverse=True,
            )
            value, source = _pick(ranked)
            put("date", window[texts.index(value)].isoformat(), source)
        prev["date"] = date.fromisoformat(fields["date"]["value"])

        # Pilot: ditto, or a known pilot, or (unclear) the previous one, doubtful.
        cell = cells[(r, "pilot")]
        if ditto(cell, widest["pilot"]) and prev["pilot"]:
            put("pilot", prev["pilot"], "implied")
        elif ctx.get("pilots"):
            free = reader.read(_img(cell), LETTERS + " ").strip()
            extra = _new_name(free, list(ctx["pilots"]), 2) if len(free) >= 3 else []
            names = list(dict.fromkeys([*ctx["pilots"], *extra]))
            ranked = reader.best(_img(cell), names)
            value, source = _pick(ranked)
            # A name never seen before always needs a look.
            put("pilot", value, "doubtful" if value not in ctx["pilots"] else source)
        else:
            put("pilot", reader.read(_img(cell), LETTERS + " "), "doubtful")
        prev["pilot"] = fields["pilot"]["value"]

        # Airfields: model score + frequency; the departure leans to the previous arrival.
        for name in ("from", "to"):
            cell = cells[(r, name)]
            if not common:
                put(name, reader.read(_img(cell), LETTERS), "doubtful")
                continue
            hidden = reader.encode(_img(cell))
            scored = []
            free = reader.read(_img(cell), LETTERS)
            known = [*common, *([prev["to"]] if prev["to"] else [])]
            # A new airfield must be a real ICAO code (the app sends the list).
            valid = ctx.get("airfield_codes")
            extra = (
                _new_name(free, known, 1)
                if len(free) == 4 and (valid is None or free in valid)
                else []
            )
            candidates = list(dict.fromkeys([*known, *extra]))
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

        # Counters from the page chain.
        f_end, e_end = flights[i], engines[i]
        f_prev, e_prev = prev["flight"], prev["engine"]
        put("flight_end", f_end, flight_src[i])
        put("flight_start", round(f_prev, 1), "implied")
        put("engine_end", e_end, engine_src[i])
        put("engine_start", round(e_prev, 1), "implied")
        prev["flight"], prev["engine"] = f_end, e_end

        # Times: takeoff from the reading (±1 digit); landing ≈ takeoff + the
        # flight-counter increment; both scored together.
        inc = round((f_end - f_prev) * 60)
        read_to = "".join(
            c for c in reader.read(_img(cells[(r, "takeoff")]), DIGITS) if c.isdigit()
        )
        variants = {read_to} | {
            read_to[:j] + c + read_to[j + 1 :]
            for j in range(len(read_to))
            for c in DIGITS
        }
        starts = sorted(
            {
                int(v[:2]) * 60 + int(v[2:])
                for v in variants
                if len(v) == 4 and int(v[:2]) < 24 and int(v[2:]) < 60
            }
        )
        ht = reader.encode(_img(cells[(r, "takeoff")]))
        hl = reader.encode(_img(cells[(r, "landing")]))
        pairs = []
        landing_scores: dict[int, float] = {}  # each landing time scored once
        for a in starts:
            sa = reader.score(ht, f"{a // 60:02d}{a % 60:02d}")
            for delta in range(-12, 13):
                b = a + inc + delta
                if 0 < b < 24 * 60:
                    if b not in landing_scores:
                        landing_scores[b] = reader.score(
                            hl, f"{b // 60:02d}{b % 60:02d}"
                        )
                    pairs.append(
                        (
                            sa + landing_scores[b] - 0.15 * abs(delta),
                            a,
                            b,
                        )
                    )
        if pairs:
            pairs.sort(reverse=True)
            source = (
                "doubtful"
                if len(pairs) > 1 and pairs[0][0] - pairs[1][0] < DOUBT
                else "read"
            )
            _s, a, b = pairs[0]
            put("takeoff", f"{a // 60:02d}:{a % 60:02d}", source)
            put("landing", f"{b // 60:02d}:{b % 60:02d}", source)
        else:
            put("takeoff", None, "doubtful")
            put("landing", None, "doubtful")

        # Single digits: model score + how often each value occurs.
        for name, prior in (
            ("pax", {"1": 1.0, "0": 0.3}),
            ("landings", {"1": 1.5, "2": 0.5}),
        ):
            cell = cells.get((r, name))
            if cell is None or not has_ink(cell):
                put(name, None, "doubtful")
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

        match = by_flight.get(round(f_end, 1)) or by_engine.get(round(e_end, 1))
        if match is not None:
            # Already in OpenHangar: the fields keep what the page says (the
            # app compares them with the recorded flight: values it lacks,
            # conflicts); the chain continues from the recorded values.
            prev["date"] = date.fromisoformat(match["date"])
            prev["to"] = match.get("to") or prev["to"]
            prev["flight"], prev["engine"] = (
                match.get("flight_end", f_end),
                match.get("engine_end", e_end),
            )
        out.append(
            {
                "row": r,
                "status": "recorded" if match is not None else "new",
                "flight_id": match.get("id") if match is not None else None,
                "fields": fields,
            }
        )
    return out
