"""GPS stop candidates for airfield passports (#635): suggested from the
viewer's own tracks, shown with their evidence, never a stamp until confirmed.

All tracks are synthetic, over open sea where no listed airfield is near.
"""

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from flask import Flask
from flask.testing import FlaskClient
from models import (
    Flight,
    GpsTrack,
    HangarAirfield,
    Passport,
    PassportAirfield,
    PassportGpsStopDismissal,
    PassportVisit,
    User,
    db,
)
from passports import gps_stops
from passports.catalogue import create_custom

from tests.test_passport_builder import signin
from tests.test_passport_management import owner

__all__ = ["owner"]

FIELD = (54.0, 3.0)  # the passport airfield, over open sea
HOME = (54.0, 3.5)  # about 33 km east: ten minutes at about 105 kt
T0 = datetime(2025, 6, 1, 9, 0, tzinfo=UTC)
STEP = 10  # seconds between recorded points
# A stop about 0.8 km from FIELD, and a second field about as far from it.
MIDDLE = (FIELD[0] + 0.0045 * 1.5, FIELD[1] + 0.0045)
NEAR = (FIELD[0], FIELD[1] + 0.0045 * 2)


def _line(a: tuple[float, float], b: tuple[float, float], n: int) -> list[Any]:
    """n points from a towards b, b itself excluded."""
    return [
        (a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n) for k in range(n)
    ]


def _still(at: tuple[float, float], n: int) -> list[Any]:
    """n points standing still, with a metre or two of GPS jitter."""
    return [(at[0] + (k % 2) * 0.00001, at[1]) for k in range(n)]


def _taxi(at: tuple[float, float], n: int) -> list[Any]:
    """n points rolling at about 10 kt (5 m/s, 50 m per point)."""
    return [(at[0] + k * 0.00045, at[1]) for k in range(n)]


def _part(coords: list[Any], start: datetime) -> dict[str, Any]:
    return {"coords": coords, "start": start}


def _geojson(*parts: dict[str, Any]) -> dict[str, Any]:
    coords: list[Any] = []
    meta = []
    for part in parts:
        n = len(part["coords"])
        coords += [[lon, lat, 100.0] for lat, lon in part["coords"]]
        meta.append(
            {
                "start": part["start"].isoformat(),
                "end": (part["start"] + timedelta(seconds=STEP * (n - 1))).isoformat(),
                "n": n,
                "files": [],
                "taxi": False,
                "landings": None,
            }
        )
    return {
        "type": "Feature",
        "geometry": {"type": "LineString", "coordinates": coords},
        "properties": {"parts": meta},
    }


def _stop_flight(minutes: float = 6, at: tuple[float, float] = FIELD) -> list[Any]:
    """Home → field, a stop of *minutes*, field → home, in one recording."""
    return (
        _still(HOME, 6)
        + _line(HOME, at, 60)
        + _taxi(at, 3)
        + _still(at, int(minutes * 60 / STEP))
        + _line(at, HOME, 60)
        + _still(HOME, 6)
    )


def _points(*parts: dict[str, Any]) -> list[Any]:
    return gps_stops.track_points(GpsTrack(geojson=_geojson(*parts)))


def _stops(coords: list[Any]) -> list[Any]:
    return gps_stops.ground_stops(_points(_part(coords, T0)))


def test_a_full_stop_between_two_legs_is_found() -> None:
    (run,) = _stops(_stop_flight())
    dwell = (run.points[-1].at - run.points[0].at).total_seconds() / 60
    assert 6 <= dwell <= 7 and run.slowest_kt <= 5 and not run.gap


def test_departure_and_arrival_taxi_are_not_stops() -> None:
    coords = _still(HOME, 30) + _line(HOME, FIELD, 60) + _still(FIELD, 30)
    assert _stops(coords) == []


def test_touch_and_go_and_a_brief_slow_sample_are_not_stops() -> None:
    fast = _line(HOME, FIELD, 60) + _line(FIELD, HOME, 60)
    assert _stops(_still(HOME, 6) + fast + _still(HOME, 6)) == []
    # A slow touch-and-go: two samples below 30 kt, then away again.
    slow = _line(HOME, FIELD, 60) + _still(FIELD, 2) + _line(FIELD, HOME, 60)
    assert _stops(_still(HOME, 6) + slow + _still(HOME, 6)) == []


def test_a_short_taxi_back_or_one_without_stopping_is_not_a_stop() -> None:
    assert _stops(_stop_flight(minutes=2)) == []
    rolling = _line(HOME, FIELD, 60) + _taxi(FIELD, 30) + _line(FIELD, HOME, 60)
    assert _stops(_still(HOME, 6) + rolling + _still(HOME, 6)) == []


def test_a_recording_gap_in_flight_is_not_a_stop() -> None:
    first = _part(_still(HOME, 6) + _line(HOME, FIELD, 60), T0)
    second = _part(_line(FIELD, HOME, 60) + _still(HOME, 6), T0 + timedelta(minutes=30))
    assert gps_stops.ground_stops(_points(first, second)) == []


def test_a_recording_gap_on_the_ground_is_a_stop_with_the_gap_shown() -> None:
    first = _part(_still(HOME, 6) + _line(HOME, FIELD, 60) + _still(FIELD, 6), T0)
    second = _part(
        _still(FIELD, 6) + _line(FIELD, HOME, 60) + _still(HOME, 6),
        T0 + timedelta(minutes=40),
    )
    (run,) = gps_stops.ground_stops(_points(second, first))
    assert run.gap


def test_a_position_glitch_on_the_ground_is_not_a_flight() -> None:
    glitch = _still(HOME, 20) + [(HOME[0] + 0.01, HOME[1])] + _still(HOME, 20)
    coords = glitch + _line(HOME, FIELD, 60) + _still(FIELD, 6)
    assert _stops(coords) == []


def test_track_times_come_from_parts_or_block_times() -> None:
    coords = _stop_flight()
    geojson = _geojson(_part(coords, T0))
    del geojson["properties"]["parts"]
    naive = T0.replace(tzinfo=None)
    track = GpsTrack(
        geojson=geojson,
        block_off_utc=naive,
        block_on_utc=naive + timedelta(seconds=STEP * (len(coords) - 1)),
    )
    points = gps_stops.track_points(track)
    assert points[0].at == T0 and len(gps_stops.ground_stops(points)) == 1
    # Parts that don't add up to the coordinates fall back on the block times.
    for parts in ([{"n": 3}], [{"n": "x"}], [{}]):
        geojson["properties"]["parts"] = parts
        assert gps_stops.track_points(track)[0].at == T0
    # No times, unreadable times or coordinates: nothing to read.
    for bad in (
        GpsTrack(geojson=geojson),
        GpsTrack(geojson=_geojson(_part(coords, T0)) | {"geometry": None}),
        GpsTrack(geojson={"geometry": {"coordinates": [["x", "y"]]}}),
        GpsTrack(geojson=None),
        GpsTrack(geojson={**geojson, "properties": {}}, block_off_utc="bad"),
        GpsTrack(geojson={**geojson, "properties": {}}, block_off_utc=7),
        GpsTrack(
            geojson={**geojson, "properties": {}},
            block_off_utc=T0,
            block_on_utc=T0 - timedelta(hours=1),
        ),
    ):
        assert gps_stops.track_points(bad) == []
    single = _geojson(_part([FIELD], T0))
    assert len(gps_stops.track_points(GpsTrack(geojson=single))) == 1


def test_points_at_the_same_moment_read_as_fast() -> None:
    same = _points(_part(_still(FIELD, 1), T0), _part(_still(FIELD, 1), T0))
    assert gps_stops.ground_stops(same) == []


def _target(target_id: int, at: tuple[float, float], ident: str) -> dict[str, Any]:
    return {
        "target_id": target_id,
        "latitude": at[0],
        "longitude": at[1],
        "ident": ident,
        "icao_code": None,
    }


def test_the_stop_must_be_at_one_unambiguous_passport_airfield() -> None:
    (run,) = _stops(_stop_flight())
    field = _target(1, FIELD, "ZZFA")
    match = gps_stops._matching_target(run, [field], {})
    assert match is not None and match[0] is field and match[1] < 0.1
    # No coordinates, or only a field too far away.
    assert gps_stops._matching_target(run, [{"target_id": 2}], {}) is None
    far = _target(3, (54.1, 3.0), "ZZFB")
    assert gps_stops._matching_target(run, [far], {}) is None
    # A parallel field about as close: no suggestion rather than a wrong one.
    near, middle = NEAR, MIDDLE
    (between,) = _stops(_stop_flight(at=middle))
    assert gps_stops._matching_target(between, [field], {}) is not None
    assert gps_stops._matching_target(between, [field], {"ZZPA": near}) is None
    assert (
        gps_stops._matching_target(between, [field, _target(4, near, "ZZPA")], {})
        is None
    )
    # The same field listed under another code isn't a second field.
    assert gps_stops._matching_target(run, [field], {"ZZOL": FIELD}) is not None
    assert gps_stops._matching_target(run, [field], {"ZZFA": near}) is not None


@pytest.fixture
def tracked(app: Flask, owner: dict[str, int]) -> Iterator[dict[str, int]]:
    """The owner's passport airfield at FIELD and a flight home → home that
    stopped there, logged without it."""
    with app.app_context():
        field = create_custom(
            owner["tenant"],
            "Sea strip",
            code="ZZFA",
            latitude=FIELD[0],
            longitude=FIELD[1],
        )
        target = PassportAirfield(
            tenant_id=owner["tenant"],
            passport_id=owner["passport"],
            airfield_id=field.id,
        )
        track = GpsTrack(geojson=_geojson(_part(_stop_flight(), T0)))
        db.session.add_all([target, track])
        db.session.flush()
        flight = Flight(
            pic_user_id=owner["user"],
            date=date(2025, 6, 1),
            departure_icao="ZZHM",
            arrival_icao="ZZHM",
            flight_time=1,
            gps_track_id=track.id,
        )
        db.session.add(flight)
        db.session.commit()
        ids = {"stop_target": target.id, "flight": flight.id, "track": track.id}
    yield owner | ids


def test_a_suggested_stop_is_shown_and_confirmed_by_the_participant(
    app: Flask, client: FlaskClient, tracked: dict[str, int]
) -> None:
    s = tracked
    signin(client, s["user"])
    detail = client.get(f"/passports/{s['passport']}/").text
    assert "Your GPS tracks suggest stops to confirm at:" in detail
    assert f"/airfields/{s['stop_target']}#gps-stops" in detail
    path = f"/passports/{s['passport']}/airfields/{s['stop_target']}"
    page = client.get(path).text
    assert "Possible stops in your GPS tracks" in page
    assert "On the ground for about 6 min" in page and "ZZHM → ZZHM" in page
    with app.app_context():
        assert PassportVisit.query.count() == 0  # a suggestion earns nothing
    response = client.post(
        path, data={"action": "confirm_gps", "flight_id": str(s["flight"])}
    )
    assert response.status_code == 302
    with app.app_context():
        visit = PassportVisit.query.one()
        assert (visit.evidence_kind, visit.flight_id, visit.visit_date) == (
            "confirmed_gps",
            s["flight"],
            date(2025, 6, 1),
        )
        visit_id = visit.id
    page = client.get(path).text
    assert "Confirmed GPS visit" in page and "Possible stops" not in page
    assert "Delete confirmed GPS visit" in page
    assert "suggest stops" not in client.get(f"/passports/{s['passport']}/").text
    # Confirming again: no longer suggested.
    again = client.post(
        path, data={"action": "confirm_gps", "flight_id": str(s["flight"])}
    )
    assert again.status_code == 409 and "no longer suggested" in again.text
    client.post(path, data={"action": "delete_visit", "visit_id": str(visit_id)})
    assert "Possible stops in your GPS tracks" in client.get(path).text


def test_a_dismissed_suggestion_is_gone_until_its_flight_or_user_is(
    app: Flask, client: FlaskClient, tracked: dict[str, int]
) -> None:
    s = tracked
    signin(client, s["user"])
    path = f"/passports/{s['passport']}/airfields/{s['stop_target']}"
    assert "Not a stop" in client.get(path).text
    response = client.post(
        path, data={"action": "dismiss_gps", "flight_id": str(s["flight"])}
    )
    assert response.status_code == 302
    with app.app_context():
        dismissal = PassportGpsStopDismissal.query.one()
        target = db.session.get(PassportAirfield, s["stop_target"])
        assert (dismissal.user_id, dismissal.airfield_id, dismissal.flight_id) == (
            s["user"],
            target.airfield_id,
            s["flight"],
        )
        assert PassportVisit.query.count() == 0  # dismissing records no visit
    assert "Possible stops" not in client.get(path).text
    assert "suggest stops" not in client.get(f"/passports/{s['passport']}/").text
    # Neither confirmed nor dismissed again: no longer suggested.
    for action in ("dismiss_gps", "confirm_gps"):
        again = client.post(
            path, data={"action": action, "flight_id": str(s["flight"])}
        )
        assert again.status_code == 409 and "no longer suggested" in again.text
    with app.app_context():
        assert PassportGpsStopDismissal.query.count() == 1
        # Deleting the flight, or the user, takes the dismissal with it.
        db.session.execute(db.delete(Flight).where(Flight.id == s["flight"]))
        db.session.commit()
        assert PassportGpsStopDismissal.query.count() == 0
        flight = Flight(pic_user_id=s["user"], date=date(2025, 6, 1), flight_time=1)
        db.session.add(flight)
        db.session.flush()
        db.session.add(
            PassportGpsStopDismissal(
                user_id=s["other"], airfield_id=target.airfield_id, flight_id=flight.id
            )
        )
        db.session.commit()
        db.session.execute(db.delete(User).where(User.id == s["other"]))
        db.session.commit()
        assert PassportGpsStopDismissal.query.count() == 0


def test_no_suggestion_where_the_flight_is_already_evidence_or_out_of_scope(
    app: Flask, client: FlaskClient, tracked: dict[str, int]
) -> None:
    s = tracked
    signin(client, s["user"])
    path = f"/passports/{s['passport']}/airfields/{s['stop_target']}"
    with app.app_context():
        passport = db.session.get(Passport, s["passport"])
        passport.start_date = date(2025, 7, 1)
        db.session.commit()
    assert "Possible stops" not in client.get(path).text
    with app.app_context():
        passport = db.session.get(Passport, s["passport"])
        passport.start_date = date(2025, 1, 1)
        flight = db.session.get(Flight, s["flight"])
        flight.arrival_icao = "ZZFA"  # logged as arriving there: already a stamp
        db.session.commit()
    page = client.get(path).text
    assert "Logged arrival" in page and "Possible stops" not in page
    # Another user's flight is never read.
    with app.app_context():
        flight = db.session.get(Flight, s["flight"])
        flight.arrival_icao = "ZZHM"
        flight.pic_user_id = s["other"]
        db.session.commit()
    assert "Possible stops" not in client.get(path).text
    other = client.post(
        path, data={"action": "confirm_gps", "flight_id": str(s["flight"])}
    )
    assert other.status_code == 409
    with app.app_context():
        assert PassportVisit.query.count() == 0


def test_a_hangar_field_next_to_the_stop_makes_it_ambiguous(
    app: Flask, client: FlaskClient, tracked: dict[str, int]
) -> None:
    s = tracked
    signin(client, s["user"])
    path = f"/passports/{s['passport']}/airfields/{s['stop_target']}"
    with app.app_context():
        track = db.session.get(GpsTrack, s["track"])
        track.geojson = _geojson(_part(_stop_flight(at=MIDDLE), T0))
        db.session.commit()
    assert "Possible stops" in client.get(path).text
    with app.app_context():
        db.session.add(
            HangarAirfield(
                tenant_id=s["tenant"],
                code="ZZPB",
                name="Parallel strip",
                latitude=NEAR[0],
                longitude=NEAR[1],
            )
        )
        db.session.commit()
    assert "Possible stops" not in client.get(path).text


def test_one_flight_stopping_twice_is_one_candidate_the_longest(
    app: Flask, tracked: dict[str, int]
) -> None:
    s = tracked
    twice = (
        _still(HOME, 6)
        + _line(HOME, FIELD, 60)
        + _still(FIELD, 24)
        + _line(FIELD, HOME, 60)
        + _line(HOME, FIELD, 60)
        + _still(FIELD, 60)
        + _line(FIELD, HOME, 60)
        + _still(HOME, 6)
    )
    with app.app_context():
        db.session.get(GpsTrack, s["track"]).geojson = _geojson(_part(twice, T0))
        db.session.commit()
        passport = db.session.get(Passport, s["passport"])
        rows = [_target(s["stop_target"], FIELD, "ZZFA") | {"id": 0, "events": []}]
        (candidate,) = gps_stops.candidates_for(passport, s["user"], rows)[
            s["stop_target"]
        ]
        assert candidate["minutes"] == 10 and candidate["flight_id"] == s["flight"]
        rows[0]["events"] = [{"flight_id": None}]
        assert gps_stops.candidates_for(passport, s["user"], rows)
        # A slow stretch away from every passport airfield suggests nothing.
        rows[0]["latitude"] = 10.0
        assert gps_stops.candidates_for(passport, s["user"], rows) == {}
