"""Shared sorting, pagination and navigation context for the two flight logbooks."""

from typing import Any

from flask import request, url_for
from models import Flight  # pyright: ignore[reportMissingImports]
from sqlalchemy import asc, desc, func
from sqlalchemy.sql import ColumnElement
from utils import page_number  # pyright: ignore[reportMissingImports]

from flights.list_filters import (  # pyright: ignore[reportMissingImports]
    AIRCRAFT_CREW_CHOICES,
    PILOT_CREW_CHOICES,
    parse_filters,
)

PAGE_SIZES = (10, 20, 50, 100)
DEFAULT_PAGE_SIZE = 20


def logbook_order() -> str:
    return "asc" if request.args.get("order") == "asc" else "desc"


def logbook_sort_columns(order: str) -> tuple[ColumnElement[Any], ...]:
    """A logbook's order: the date, then the time shown (block off, or the
    takeoff when there is none, as an airframe logbook usually records),
    then the flight counter where times are missing or equal, then the
    order flights were entered."""
    direction = asc if order == "asc" else desc
    return (
        direction(Flight.date),
        direction(
            func.coalesce(Flight.departure_time, Flight.takeoff_time)
        ).nullslast(),
        direction(Flight.flight_time_counter_start).nullslast(),
        direction(Flight.id),
    )


def logbook_pagination() -> tuple[int, int | None]:
    page = request.args.get("page", 1, type=page_number)
    if request.args.get("per_page") == "all":
        return 1, None
    size = request.args.get("per_page", DEFAULT_PAGE_SIZE, type=page_number)
    return page, size if size in PAGE_SIZES else DEFAULT_PAGE_SIZE


def logbook_context(origin: str | None = None) -> dict[str, Any]:
    """Validated list parameters carried through detail and edit URLs."""
    origin = origin or request.args.get("logbook")
    if origin not in ("airframe", "pilot"):
        return {}
    page, size = logbook_pagination()
    choices = PILOT_CREW_CHOICES if origin == "pilot" else AIRCRAFT_CREW_CHOICES
    context = {"logbook": origin, **parse_filters(request.args, choices)}
    if logbook_order() == "asc":
        context["order"] = "asc"
    if page > 1:
        context["page"] = str(page)
    if size != DEFAULT_PAGE_SIZE:
        context["per_page"] = "all" if size is None else str(size)
    return context


def logbook_return_url(flight_id: int, aircraft_id: int | None = None) -> str | None:
    """Return to the source list and ask it to scroll to this flight."""
    context = logbook_context()
    origin = context.pop("logbook", None)
    if origin == "pilot":
        return url_for("pilots.logbook", flight_row=flight_id, **context)
    if origin == "airframe" and aircraft_id is not None:
        return url_for(
            "flights.list_flights",
            aircraft_id=aircraft_id,
            flight_row=flight_id,
            **context,
        )
    return None
