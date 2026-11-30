"""Both logbooks read together (#695): the airframe page's rows feed the
pilot page's reading, and the values a linked pair shares are settled on
both photos at once.

Not every flight is in both books (another pilot's flight is only in the
airframe logbook; a flight on another aircraft only in the pilot's): rows
without a counterpart stay as they were read.
"""

from datetime import date, timedelta
from typing import Any

from .airframe import _img, _pick
from .pilot import DITTO_MARKS


def as_aircraft_flights(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The airframe page's new rows, as flights the pilot page can match."""
    out = []
    for row in rows:
        f = row["fields"]
        if row.get("status") != "new" or not f.get("date", {}).get("value"):
            continue
        out.append(
            {
                "id": f"airframe:{row['row']}",
                "airframe_row": row["row"],
                "date": f["date"]["value"],
                "from": f.get("from", {}).get("value"),
                "to": f.get("to", {}).get("value"),
                "takeoff": f.get("takeoff", {}).get("value"),
                "landing": f.get("landing", {}).get("value"),
            }
        )
    return out


def _texts(name: str, value: str) -> str:
    """A value as it is written on paper."""
    if name == "date":
        return date.fromisoformat(value).strftime("%d/%m/%y")
    return value


def settle(
    reader: Any,
    airframe: list[dict[str, Any]],
    pilot: list[dict[str, Any]],
    airframe_cells: dict,
    pilot_cells: dict,
) -> list[tuple[int, int]]:
    """Link the pilot rows to their airframe rows and settle the date and
    airfields each pair shares: every candidate (either book's reading) is
    scored on both photos' cells together; a ditto mark (an implied value)
    holds no reading and doesn't vote. Returns the links."""
    by_row = {row["row"]: row for row in airframe}
    links = []
    previous: date | None = None
    for prow in pilot:
        arow = by_row.get(prow.get("airframe_row"))
        if arow is None:
            continue
        links.append((arow["row"], prow["row"]))
        # Not before the rows just above in either book (in a pair or not).
        above = [
            date.fromisoformat(row["fields"]["date"]["value"])
            for rows, number in ((airframe, arow["row"]), (pilot, prow["row"]))
            for row in rows
            if row["row"] == number - 1 and row["fields"].get("date", {}).get("value")
        ]
        previous = max([*above, *([previous] if previous else [])], default=None)
        previous = _settle_date(
            reader, arow, prow, airframe_cells, pilot_cells, previous
        )
        # Airfields; and the landings (the airframe page's count, the pilot's
        # day landings when no night landing is written).
        pairs = [("from", "from"), ("to", "to")]
        if not (prow["fields"].get("landings_night") or {}).get("value"):
            pairs.append(("landings", "landings_day"))
        for a_name, p_name in pairs:
            _settle_value(
                reader,
                (arow, airframe_cells, a_name),
                (prow, pilot_cells, p_name),
            )
    return links


def _settle_value(
    reader: Any,
    airframe: tuple[dict[str, Any], dict, str],
    pilot: tuple[dict[str, Any], dict, str],
) -> None:
    """One value both rows hold (each in its own column): when they differ,
    the candidate scoring best on both cells together, for both rows."""
    got = [row["fields"].get(name) for row, _cells, name in (airframe, pilot)]
    if not got[0] or not got[1] or got[0]["value"] == got[1]["value"]:
        return
    candidates = [g["value"] for g in got if g["value"] is not None]
    cells = [
        cells[(row["row"], name)]
        for (row, cells, name), g in zip((airframe, pilot), got, strict=True)
        if g["source"] != "implied" and (row["row"], name) in cells
    ]
    if not cells:
        return
    totals = dict.fromkeys(candidates, 0.0)
    for cell in cells:
        texts = [str(v) for v in candidates]
        for score, text in reader.best(_img(cell), texts):
            totals[candidates[texts.index(text)]] += score
    value, source = _pick(sorted(((s, v) for v, s in totals.items()), reverse=True))
    for g in got:
        g["value"], g["source"] = value, source


def _settle_date(
    reader: Any,
    arow: dict[str, Any],
    prow: dict[str, Any],
    airframe_cells: dict,
    pilot_cells: dict,
    previous: date | None,
) -> date | None:
    """A linked pair's date, read on both date cells together: any date from
    the previous pair's (each a little less likely the further from it) up
    to the later of the two readings; both cells ditto marks: the previous
    pair's date. Returns the settled date."""
    a, p = arow["fields"].get("date"), prow["fields"].get("date")
    if not a or not p or not a["value"] or not p["value"]:
        return previous
    cells = [
        cells[(row["row"], "date")]
        for row, cells, got in ((arow, airframe_cells, a), (prow, pilot_cells, p))
        if got["source"] != "implied" and (row["row"], "date") in cells
    ]
    readings = [date.fromisoformat(a["value"]), date.fromisoformat(p["value"])]
    if not cells:
        value, source = (previous or min(readings)), "implied"
    else:
        start = previous or min(readings) - timedelta(days=30)
        end = max(*readings, start)
        window = [start + timedelta(days=k) for k in range((end - start).days + 1)]
        texts = [d.strftime("%d/%m/%y") for d in window]
        totals = dict.fromkeys(texts, 0.0)
        same = previous.strftime("%d/%m/%y") if previous is not None else None
        for cell in cells:
            scores = {
                t: sc for sc, t in reader.best(_img(cell), [*texts, *DITTO_MARKS])
            }
            ditto = max(scores[m] for m in DITTO_MARKS)
            for text in texts:
                # A ditto mark is a vote for the row above's date.
                totals[text] += (
                    max(scores[text], ditto) if text == same else scores[text]
                )
        pull = 0.1 if previous is not None else 0.0
        ranked = sorted(
            ((s - pull * texts.index(t), t) for t, s in totals.items()), reverse=True
        )
        text, source = _pick(ranked)
        value = window[texts.index(text)]
    for got in (a, p):
        got["value"], got["source"] = value.isoformat(), source
    return value
