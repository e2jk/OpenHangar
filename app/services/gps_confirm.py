"""Importing one reviewed GPS segment, for both GPS imports (#644).

The aircraft's import (aircraft.routes) and the pilot's own (pilots.routes)
review the same segments and import them the same way: onto the flight
the segment matched — or the one picked among several — or as a new
flight, then the pilot's own figures. Each keeps only what is its own:
the aircraft import's batch (undo) and data-check fixes, the logbook
import's choice of aircraft. The recorded flight is authoritative: GPS
adds its track and fills only the times a flight lacks (see
services.gps_link).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from models import Aircraft, Flight, GpsTrack, db  # pyright: ignore[reportMissingImports]


def apply_review_choice(seg: dict[str, Any], form: Any) -> None:
    """Record on *seg* what the review card's pickers chose: the flight a
    ground run near it joins as a taxi part, or the flight among several
    possible matches. Only a flight the picker offered (computed
    server-side) can be chosen; anything else, "none of these" included,
    leaves it unmatched."""
    if seg.get("ground_candidates"):
        picked = form.get("ground_flight_id", "")
        chosen = next(
            (c for c in seg["ground_candidates"] if str(c["id"]) == picked), None
        )
        seg["matched_flight_id"] = chosen["id"] if chosen else None
        seg["matched_ground_role"] = "taxi" if chosen else ""
        seg["matched_ground_when"] = chosen["when"] if chosen else ""
    if seg.get("matched_ambiguous"):
        picked = (form.get("matched_flight_id") or "").strip()
        seg["matched_flight_id"] = next(
            (
                c["id"]
                for c in seg.get("matched_candidates") or []
                if str(c["id"]) == picked
            ),
            None,
        )


def import_segment(
    seg: dict[str, Any],
    file_metas: list[dict[str, Any]],
    *,
    uid: int,
    pilot_role: str,
    dep_icao: str,
    arr_icao: str,
    aircraft: Aircraft | None,
    other_type: str | None = None,
    other_registration: str | None = None,
    nature: str | None = None,
    remarks: str | None = None,
    batch_id: int | None = None,
    confirmation: str | None = None,
) -> tuple[Flight | None, bool]:
    """Import *seg*: onto its matched flight (``seg["matched_flight_id"]``,
    on *aircraft* when given), else as a new flight of *aircraft*, else —
    no aircraft managed here — as the pilot's standalone entry on another
    aircraft. *pilot_role* "pic" or "dual" also puts the user on the
    flight, in a free seat only. Returns (the flight, or None when nothing
    was recorded for the pilot on another aircraft; whether it was an
    existing flight). Caller commits."""
    from aircraft.gps_import import segment_times  # pyright: ignore[reportMissingImports]
    from aircraft.routes import (  # pyright: ignore[reportMissingImports]
        _load_segment_geojson,
        _role_applies,
    )

    from services.gps_archive import (  # pyright: ignore[reportMissingImports]
        sources_for_window,
    )
    from services.gps_link import (  # pyright: ignore[reportMissingImports]
        link_track,
        mark_new_review_track,
    )

    block_off = datetime.fromisoformat(seg["block_off_utc"])
    block_on = datetime.fromisoformat(seg["block_on_utc"])
    times = segment_times(seg)
    geojson = _load_segment_geojson(seg)
    sources = sources_for_window(file_metas, block_off, block_on) or None
    source_filename = (
        file_metas[0]["original_filename"] if len(file_metas) == 1 else None
    )
    device_id = next(
        (m.get("device_id") for m in file_metas if m.get("device_id")), None
    )
    create_pilot_entry = pilot_role in ("pic", "dual")

    def new_track() -> GpsTrack:
        track = GpsTrack(
            source_filename=source_filename,
            source_files=sources,
            device_id=device_id,
            block_off_utc=block_off,
            block_on_utc=block_on,
            departure_icao=dep_icao,
            arrival_icao=arr_icao,
            geojson=geojson,
        )
        db.session.add(track)
        db.session.flush()
        return track

    entry: Flight | None = None
    existing: Flight | None = None
    matched_id = seg.get("matched_flight_id")
    if matched_id:
        existing = db.session.get(Flight, matched_id)
        if existing is not None and aircraft is not None:
            existing = existing if existing.aircraft_id == aircraft.id else None
    if existing is not None:
        # A taxi before or after the flight fills nothing: it isn't the flight.
        taxi = seg.get("matched_ground_role") == "taxi"
        if existing.engine_time is None and not taxi:
            existing.engine_time = times.block_time
        if existing.flight_time is None and not taxi:
            existing.flight_time = times.airborne_time
        link_track(
            existing,
            geojson=geojson,
            files=sources or [],
            block_off=block_off,
            block_on=block_on,
            source_filename=source_filename,
            device_id=device_id,
            departure_icao=dep_icao,
            arrival_icao=arr_icao,
            taxi=taxi,
            batch_id=batch_id,
            confirmation=confirmation,
        )
        db.session.flush()
        entry = existing
        # The logbook names the crew: the user is only added to a free
        # seat, never over the pilot logged there.
        create_pilot_entry = create_pilot_entry and _role_applies(
            existing, uid, pilot_role
        )
    elif aircraft is not None:
        track = new_track()
        entry = Flight(
            aircraft_id=aircraft.id,
            date=block_off.date(),
            departure_icao=dep_icao,
            arrival_icao=arr_icao,
            departure_time=block_off.time().replace(tzinfo=None),
            arrival_time=block_on.time().replace(tzinfo=None),
            takeoff_time=times.takeoff_time,
            landing_time=times.landing_time,
            flight_time=times.airborne_time,
            engine_time=times.block_time,
            landing_count=seg.get("landing_count") or 0,
            nature_of_flight=nature,
            source="gps_import",
            gps_import_batch_id=batch_id,
            block_off_utc=block_off,
            block_on_utc=block_on,
            gps_track_id=track.id,
        )
        db.session.add(entry)
        db.session.flush()
        if confirmation:
            mark_new_review_track(track, confirmation)
    else:
        # Another aircraft: the pilot's own entry, always.
        create_pilot_entry = True
        other_track: GpsTrack | None = new_track() if geojson else None
        entry = Flight(
            date=block_off.date(),
            other_aircraft_type=other_type or None,
            other_aircraft_registration=other_registration or None,
            departure_icao=dep_icao,
            departure_time=block_off.time().replace(tzinfo=None),
            arrival_icao=arr_icao,
            arrival_time=block_on.time().replace(tzinfo=None),
            source="gps_import",
            gps_import_batch_id=batch_id,
            gps_track_id=other_track.id if other_track else None,
        )
        db.session.add(entry)
        db.session.flush()
        if confirmation and other_track is not None:
            mark_new_review_track(other_track, confirmation)

    if create_pilot_entry:
        from flights.routes import (  # pyright: ignore[reportMissingImports]
            apply_pilot_identity,
        )

        # The pilot's figures come from the block time (see
        # flights.routes.pilot_time), recorded as engine_time unless the
        # flight already has one; GPS landings have no day/night split, so
        # they count as day landings.
        if entry.engine_time is None:
            entry.engine_time = times.block_time
        if entry.flight_time is None:
            entry.flight_time = times.airborne_time
        if not entry.landings_day:
            entry.landings_day = seg.get("landing_count") or 0
        if remarks and not entry.notes:
            entry.notes = remarks
        flight_aircraft: Aircraft | None = (
            aircraft if aircraft is not None else entry.aircraft  # type: ignore[assignment]
        )
        apply_pilot_identity(
            entry,
            flight_aircraft,
            uid,
            pilot_role if pilot_role != "none" else "pic",
        )
    return entry, existing is not None
