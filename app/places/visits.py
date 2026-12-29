"""Visits to a place (Phase 42e): any member of its collection — editor or
reader — records their own visits and corrects or removes only those. The
place page shows the history to members only ("Last visited 12 May 2026 by
Anna and you"). A visit outlives its author's membership: it then shows as a
former member's.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import Any

from flask_babel import format_date, pgettext
from flask_babel import gettext as _
from models import Flight, Place, PlaceVisit, PlaceVisitDismissal, User, db
from sqlalchemy import func

from places.access import PlaceError, actor, place_access

MAX_NOTE = 500


class NotFound(PlaceError):
    """No such place or visit for this member: shown as a 404."""


def _place(tenant_id: int, user_id: int, place_id: int) -> Place:
    actor(tenant_id, user_id, writing=True)
    try:
        return place_access(tenant_id, user_id, place_id)
    except PlaceError as exc:
        raise NotFound(str(exc)) from exc


def _values(data: Mapping[str, str]) -> tuple[date, str | None]:
    raw = (data.get("visit_date") or "").strip()
    try:
        visited = date.fromisoformat(raw) if raw else date.today()
    except ValueError as exc:
        raise PlaceError(_("Enter a valid visit date.")) from exc
    if visited > date.today():
        raise PlaceError(_("A visit cannot be in the future."))
    if visited.year < 1900:
        raise PlaceError(_("Enter a valid visit date."))
    note = " ".join((data.get("note") or "").split()) or None
    if note is not None and len(note) > MAX_NOTE:
        raise PlaceError(
            _("Keep the visit note under %(count)s characters.", count=MAX_NOTE)
        )
    return visited, note


def record(
    tenant_id: int, user_id: int, place_id: int, data: Mapping[str, str]
) -> PlaceVisit:
    """A visit by the signed-in member, today unless another date is given."""
    place = _place(tenant_id, user_id, place_id)
    visited, note = _values(data)
    visit = PlaceVisit(
        place_id=place.id, user_id=user_id, visit_date=visited, note=note
    )
    db.session.add(visit)
    db.session.flush()
    return visit


def _own_visit(
    tenant_id: int, user_id: int, place_id: int, visit_id: int
) -> PlaceVisit:
    place = _place(tenant_id, user_id, place_id)
    visit = db.session.get(PlaceVisit, visit_id)
    if visit is None or visit.place_id != place.id or visit.user_id != user_id:
        raise NotFound(_("Visit not found."))
    return visit


def update(
    tenant_id: int,
    user_id: int,
    place_id: int,
    visit_id: int,
    data: Mapping[str, str],
) -> PlaceVisit:
    visit = _own_visit(tenant_id, user_id, place_id, visit_id)
    visit.visit_date, visit.note = _values(data)
    db.session.flush()
    return visit


def delete(tenant_id: int, user_id: int, place_id: int, visit_id: int) -> None:
    db.session.delete(_own_visit(tenant_id, user_id, place_id, visit_id))
    db.session.flush()


def _labels(user_ids: set[int | None], viewer_id: int) -> dict[int | None, str]:
    """How each visitor is named to the viewer, in one query."""
    known: dict[int, str] = {
        user.id: str(user.display_name)
        for user in User.query.filter(
            User.id.in_([uid for uid in user_ids if uid is not None])
        )
    }
    former = str(_("a former member"))
    return {
        uid: str(_("you"))
        if uid == viewer_id
        else known.get(uid, former)
        if uid is not None
        else former
        for uid in user_ids
    }


def _joined(names: list[str]) -> str:
    if len(names) == 1:
        return names[0]
    joined = _("%(names)s and %(last)s", names=", ".join(names[:-1]), last=names[-1])
    return str(joined)


def panel(tenant_id: int, user_id: int, place: Place) -> dict[str, Any]:
    """What the place page shows about visits. The caller has already checked
    that the viewer is a member of the place's collection."""
    visits = (
        PlaceVisit.query.filter_by(place_id=place.id)
        .order_by(PlaceVisit.visit_date.desc(), PlaceVisit.id.desc())
        .all()
    )
    labels = _labels({v.user_id for v in visits}, user_id)
    summary = None
    if visits:
        last = visits[0].visit_date
        on_last: list[str] = []
        for visit in visits:
            label = labels[visit.user_id]
            if (
                visit.visit_date == last
                and visit.user_id != user_id
                and label not in on_last
            ):
                on_last.append(label)
        # "you" reads best last: "by Anna and you". Its own string: many
        # languages have another word for it after "by" than on its own.
        if any(v.visit_date == last and v.user_id == user_id for v in visits):
            on_last.append(str(pgettext("last visited by", "you")))
        summary = _(
            "Last visited %(date)s by %(people)s",
            date=format_date(last, "long"),
            people=_joined(on_last),
        )
    try:
        actor(tenant_id, user_id, writing=True)
        can_record = True
    except PlaceError:
        can_record = False
    return {
        "history": [
            {
                "id": v.id,
                "date": v.visit_date,
                "by": labels[v.user_id],
                "mine": v.user_id == user_id,
                "note": v.note,
                "flight_id": v.flight_id if v.user_id == user_id else None,
            }
            for v in visits
        ],
        "summary": summary,
        "visited": any(v.user_id == user_id for v in visits),
        "can_record": can_record,
        "today": date.today().isoformat(),
    }


# How far back logged flights are offered a "record a visit?" suggestion, and
# how many suggestions a page shows at once.
SUGGESTION_DAYS = 30
MAX_SUGGESTIONS = 3


def _own_flight(user_id: int, flight_id: int) -> Flight:
    flight = db.session.get(Flight, flight_id)
    if flight is None or user_id not in (
        flight.pic_user_id,
        flight.second_crew_user_id,
    ):
        raise NotFound(_("Flight not found."))
    return flight


def flight_suggestions(
    tenant_id: int,
    user_id: int,
    aircraft_id: int | None = None,
    *,
    place_id: int | None = None,
) -> list[dict[str, Any]]:
    """Own flights (as pilot or second crew) that arrived at an airfield
    linked to a place in one of the user's collections, not yet recorded as a
    visit on that date or from that flight, nor dismissed: "You landed at EBXX, 4 km from
    Pairi Daiza — record a visit?". Never recorded automatically. An arrival
    matches an airfield's current codes or a code it had on that date; on an
    aircraft's logbook, only that aircraft's flights are offered. Logbooks
    show a few recent suggestions; a place shows all of its matching history."""
    from datetime import timedelta

    from models import PassportAirfieldAlias

    from places.airfields import linked_airfields

    try:
        links = linked_airfields(
            tenant_id, user_id, place_ids=[place_id] if place_id is not None else None
        )
    except PlaceError:
        return []
    by_airfield: dict[int, list[dict[str, Any]]] = {}
    by_code: dict[str, set[int]] = {}
    for link in links:
        by_airfield.setdefault(link["airfield_id"], []).append(link)
        for code in {link["ident"], link["icao_code"]}:
            if code:
                by_code.setdefault(str(code).upper(), set()).add(link["airfield_id"])
    if not by_airfield:
        return []
    aliases: dict[str, list[PassportAirfieldAlias]] = {}
    for alias in PassportAirfieldAlias.query.filter(
        PassportAirfieldAlias.airfield_id.in_(list(by_airfield))
    ):
        aliases.setdefault(alias.code.strip().upper(), []).append(alias)
    query = Flight.query.filter(
        db.or_(Flight.pic_user_id == user_id, Flight.second_crew_user_id == user_id),
        Flight.date <= date.today(),
        Flight.arrival_icao.isnot(None),
    )
    if place_id is None:
        query = query.filter(
            Flight.date >= date.today() - timedelta(days=SUGGESTION_DAYS)
        )
    else:
        query = query.filter(
            func.upper(func.trim(Flight.arrival_icao)).in_(
                by_code.keys() | aliases.keys()
            )
        )
    if aircraft_id is not None:
        query = query.filter(Flight.aircraft_id == aircraft_id)
    flights = query.order_by(Flight.date.desc(), Flight.id.desc()).yield_per(200)
    place_ids = {link["place_id"] for link in links}
    recorded_visits = PlaceVisit.query.filter(
        PlaceVisit.user_id == user_id,
        PlaceVisit.place_id.in_(place_ids),
    ).all()
    recorded_days = {(row.place_id, row.visit_date) for row in recorded_visits}
    recorded = {(row.flight_id, row.place_id) for row in recorded_visits} | {
        (row.flight_id, row.place_id)
        for row in PlaceVisitDismissal.query.filter(
            PlaceVisitDismissal.user_id == user_id,
            PlaceVisitDismissal.place_id.in_(place_ids),
            PlaceVisitDismissal.flight_id.in_(query.with_entities(Flight.id).statement),
        )
    }
    suggestions: list[dict[str, Any]] = []
    for flight in flights:
        code = (flight.arrival_icao or "").strip().upper()
        airfield_ids = set(by_code.get(code, set())) | {
            alias.airfield_id
            for alias in aliases.get(code, [])
            if (alias.valid_from is None or alias.valid_from <= flight.date)
            and (alias.valid_until is None or flight.date <= alias.valid_until)
        }
        for airfield_id in sorted(airfield_ids):
            for link in by_airfield[airfield_id]:
                if (flight.id, link["place_id"]) in recorded or (
                    link["place_id"],
                    flight.date,
                ) in recorded_days:
                    continue
                recorded.add((flight.id, link["place_id"]))
                suggestions.append(
                    {
                        "flight_id": flight.id,
                        "date": flight.date,
                        "code": code,
                        "place_id": link["place_id"],
                        "place": link["place_name"],
                        "distance_km": link["distance_km"],
                    }
                )
                if place_id is None and len(suggestions) == MAX_SUGGESTIONS:
                    return suggestions
    return suggestions


def record_from_flight(
    tenant_id: int, user_id: int, place_id: int, flight_id: int
) -> PlaceVisit:
    """The suggested visit: on the flight's date, linked to the flight."""
    place = _place(tenant_id, user_id, place_id)
    flight = _own_flight(user_id, flight_id)
    existing: PlaceVisit | None = (
        PlaceVisit.query.filter_by(place_id=place.id, user_id=user_id)
        .filter(
            db.or_(
                PlaceVisit.visit_date == flight.date, PlaceVisit.flight_id == flight.id
            )
        )
        .order_by(PlaceVisit.id)
        .first()
    )
    if existing is not None:
        return existing
    visit = PlaceVisit(
        place_id=place.id,
        user_id=user_id,
        visit_date=flight.date,
        flight_id=flight.id,
    )
    db.session.add(visit)
    db.session.flush()
    return visit


def dismiss(tenant_id: int, user_id: int, place_id: int, flight_id: int) -> None:
    place = _place(tenant_id, user_id, place_id)
    flight = _own_flight(user_id, flight_id)
    if db.session.get(PlaceVisitDismissal, (user_id, flight.id, place.id)) is None:
        db.session.add(
            PlaceVisitDismissal(user_id=user_id, flight_id=flight.id, place_id=place.id)
        )
        db.session.flush()
