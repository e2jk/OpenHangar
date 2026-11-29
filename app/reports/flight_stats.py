"""Backlog: aggregate flight-statistics view.

The database groups flights by date and route before calculating geography.
Distance/geography figures are computed from app/data/airports.csv (OurAirports)
coordinates — a leg between two ICAO codes not in that dataset (or missing)
simply doesn't contribute distance/geo figures, but is still counted towards
flight_count and total_hours.
"""

from collections import defaultdict
from datetime import date as _date
from functools import cache
from typing import Any

from flask_sqlalchemy.query import Query
from models import Flight, db  # pyright: ignore[reportMissingImports]
from utils import (  # pyright: ignore[reportMissingImports]
    _load_airport_geo,
    haversine_nm,
)

from reports.utilization import hours_total  # pyright: ignore[reportMissingImports]

__all__ = ["compute_flight_stats"]


def _airport_info(icao: str, geo: dict[str, Any]) -> dict[str, Any]:
    row = geo[icao]
    return {
        "icao": icao,
        "name": row["name"],
        "country": row["country"],
        "region": row["region"],
    }


def compute_flight_stats(flights: Query) -> dict[str, Any]:
    grouped = (
        flights.with_entities(
            Flight.date,
            Flight.departure_icao,
            Flight.arrival_icao,
            db.func.count(Flight.id).label("flight_count"),
            hours_total(
                Flight.flight_time,
                Flight.flight_time_counter_start,
                Flight.flight_time_counter_end,
            ).label("flight_hours"),
            db.func.min(Flight.id).label("flight_id"),
        )
        .order_by(None)
        .group_by(Flight.date, Flight.departure_icao, Flight.arrival_icao)
        .subquery()
    )
    legs = (
        db.session.query(grouped, Flight.aircraft_id)
        .join(Flight, Flight.id == grouped.c.flight_id)
        .order_by(grouped.c.flight_id)
        .yield_per(500)
    )
    geo = _load_airport_geo()

    @cache
    def leg_distance(departure: str, arrival: str) -> float:
        return haversine_nm(
            geo[departure]["lat"],
            geo[departure]["lon"],
            geo[arrival]["lat"],
            geo[arrival]["lon"],
        )

    flight_count = 0
    total_hours = 0.0
    total_distance_nm = 0.0
    visited_icaos: set[str] = set()
    regions_visited: set[str] = set()
    countries_visited: set[str] = set()
    longest_leg: dict[str, Any] | None = None
    longest_distance = -1.0
    day_distance: dict[_date, float] = defaultdict(float)
    day_flight_count: dict[_date, int] = defaultdict(int)

    for day, dep, arr, count, hours, flight_id, aircraft_id in legs:
        flight_count += count
        total_hours += float(hours or 0)
        day_flight_count[day] += count

        for icao in (dep, arr):
            if icao and icao in geo:
                visited_icaos.add(icao)
                if geo[icao]["region"]:
                    regions_visited.add(geo[icao]["region"])
                if geo[icao]["country"]:
                    countries_visited.add(geo[icao]["country"])

        if dep and arr and dep in geo and arr in geo:
            distance = leg_distance(dep, arr)
            total_distance_nm += distance * count
            day_distance[day] += distance * count
            if distance > longest_distance:
                longest_distance = distance
                longest_leg = {
                    "flight_id": flight_id,
                    "aircraft_id": aircraft_id,
                    "date": day,
                    "dep": dep,
                    "arr": arr,
                    "distance_nm": round(distance, 1),
                }

    airport_rows = [_airport_info(icao, geo) for icao in visited_icaos]

    def _extreme(key: str, reverse: bool) -> dict[str, Any] | None:
        if not visited_icaos:
            return None
        icao = (max if reverse else min)(visited_icaos, key=lambda i: geo[i][key])
        info = _airport_info(icao, geo)
        info[key] = geo[icao][key]
        return info

    def _extreme_elevation(reverse: bool) -> dict[str, Any] | None:
        candidates = [i for i in visited_icaos if geo[i]["elevation_ft"] is not None]
        if not candidates:
            return None
        icao = (max if reverse else min)(
            candidates, key=lambda i: geo[i]["elevation_ft"]
        )
        info = _airport_info(icao, geo)
        info["elevation_ft"] = geo[icao]["elevation_ft"]
        return info

    longest_day: dict[str, Any] | None = None
    if day_distance:
        best_date = max(day_distance, key=lambda d: day_distance[d])
        longest_day = {
            "date": best_date,
            "distance_nm": round(day_distance[best_date], 1),
            "flight_count": day_flight_count[best_date],
        }

    return {
        "flight_count": flight_count,
        "total_hours": round(total_hours, 1),
        "total_distance_nm": round(total_distance_nm, 1),
        "airports_visited": sorted(airport_rows, key=lambda r: r["icao"]),
        "airport_count": len(visited_icaos),
        "country_count": len(countries_visited),
        "region_count": len(regions_visited),
        "farthest_north": _extreme("lat", reverse=True),
        "farthest_south": _extreme("lat", reverse=False),
        "farthest_east": _extreme("lon", reverse=True),
        "farthest_west": _extreme("lon", reverse=False),
        "highest_field": _extreme_elevation(reverse=True),
        "lowest_field": _extreme_elevation(reverse=False),
        "longest_leg": longest_leg,
        "longest_day": longest_day,
    }
