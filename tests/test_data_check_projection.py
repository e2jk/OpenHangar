"""Data-check scan projections keep only the data used to create findings."""

from datetime import UTC, date, datetime, time

import pytest
from models import Aircraft, Flight, GpsTrack, Tenant, db
from services import data_checks
from sqlalchemy import event, select
from sqlalchemy.dialects import postgresql

_AIRPORTS = {"EBAW": (51.1894, 4.4603), "EDRK": (50.3256, 7.5295)}
_COORDS = [[4.4603, 51.1894], [0, 0], [7.5295, 50.3256]]


@pytest.mark.parametrize(
    "geojson",
    [
        {"type": "Feature", "geometry": {"type": "LineString", "coordinates": _COORDS}},
        {"type": "LineString", "coordinates": _COORDS},
        {"coordinates": [[str(value) for value in point] for point in _COORDS]},
        {"coordinates": _COORDS[:1]},
        {"coordinates": []},
        {"coordinates": "unusable"},
        {"coordinates": {"0": _COORDS[0], "1": _COORDS[-1]}},
        {"coordinates": [None, _COORDS[-1]]},
        {"geometry": None, "coordinates": _COORDS},
        {"geometry": "unusable", "coordinates": _COORDS},
        "unusable",
        None,
    ],
)
def test_scan_retains_legacy_geojson_and_gps_time_findings(
    app, monkeypatch, geojson
) -> None:
    monkeypatch.setattr("aircraft.gps_import._load_airports", lambda: _AIRPORTS)
    with app.app_context():
        tenant = Tenant(name="Test Hangar")
        db.session.add(tenant)
        db.session.flush()
        aircraft = Aircraft(
            tenant_id=tenant.id, registration="OO-CUQ", make="Cessna", model="172S"
        )
        track = GpsTrack(
            geojson=geojson,
            block_off_utc=datetime(2026, 3, 19, 9, 5, tzinfo=UTC),
            block_on_utc=datetime(2026, 3, 19, 10, 50, tzinfo=UTC),
        )
        db.session.add_all([aircraft, track])
        db.session.flush()
        flight = Flight(
            aircraft_id=aircraft.id,
            gps_track_id=track.id,
            date=date(2026, 3, 18),
            departure_time=time(9),
            arrival_time=time(11),
            departure_icao="EBAW",
            arrival_icao="????",
        )
        db.session.add(flight)
        db.session.flush()

        statements: list[str] = []

        def capture(_connection, _cursor, statement, _params, _context, _many) -> None:
            statements.append(statement)

        event.listen(db.engine, "before_cursor_execute", capture)
        try:
            projected = data_checks._check_aircraft(aircraft.id)
        finally:
            event.remove(db.engine, "before_cursor_execute", capture)

        assert projected == data_checks.check_flight(flight, track, _AIRPORTS)
        assert [row.kind for row in projected].count(data_checks.DATE) == 1
        statement = next(sql for sql in statements if "AS first_point" in sql)
        assert "AS first_point" in statement and "AS last_point" in statement
        assert "gps_tracks.geojson AS" not in statement
        assert "gps_tracks.source_files" not in statement
        assert "flights.notes" not in statement


def test_postgres_projection_uses_the_json_array_guard() -> None:
    statement = select(*data_checks._gps_endpoint_columns(postgresql=True))
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert "json_typeof(" in sql
    assert "json_array_length(" in sql
    assert "gps_tracks.geojson ->" in sql


def test_postgres_overlap_projects_the_earliest_intersecting_window(
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    off = datetime(2026, 3, 18, 23, 30)
    on = datetime(2026, 3, 19, 0, 15)
    prior_off = datetime(2026, 3, 18, 22)
    prior_on = datetime(2026, 3, 19, 1)

    def execute(statement):
        sql = str(statement.compile(dialect=postgresql.dialect()))
        assert "JOIN LATERAL" in sql
        assert "last_prior_arrival" in sql
        assert "previous.off, previous.on, previous.id" in sql.replace('"', "")
        return [(2, off.date(), off, on, 1, prior_off, prior_on)]

    monkeypatch.setattr(
        data_checks,
        "db",
        SimpleNamespace(
            engine=SimpleNamespace(dialect=postgresql.dialect()),
            select=select,
            session=SimpleNamespace(execute=execute),
        ),
    )
    (finding,) = data_checks._aircraft_overlaps(4, [])
    assert (finding.flight_id, finding.other_flight_id) == (2, 1)
    assert (finding.logged, finding.gps) == ("23:30–00:15", "22:00–01:00")
