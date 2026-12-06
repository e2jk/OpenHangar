"""Record integrity: each aircraft's logbook chain on the Data checks page,
with dismissed counter gaps still listed as acknowledged (#664)."""

from datetime import date, time

import pytest
from models import Aircraft, Flight, db  # pyright: ignore[reportMissingImports]
from services import data_check_runner
from services import record_integrity as ri  # pyright: ignore[reportMissingImports]

from tests.test_gps_import import (  # pyright: ignore[reportMissingImports]
    _login,
    _make_user_and_aircraft,
)


@pytest.fixture(autouse=True)
def _finish_jobs(monkeypatch):
    def run_now(app, tenant_id, *, force=False):
        with app.app_context():
            return data_check_runner.run(tenant_id, force=force)

    monkeypatch.setattr(data_check_runner, "start", run_now)


def _log(ac_id, day, flight=(None, None), engine=(None, None)):
    db.session.add(
        Flight(
            aircraft_id=ac_id,
            date=date(2025, 3, day),
            departure_icao="EBAW",
            arrival_icao="EBAW",
            flight_time_counter_start=flight[0],
            flight_time_counter_end=flight[1],
            engine_time_counter_start=engine[0],
            engine_time_counter_end=engine[1],
        )
    )


def _page(client, url="/config/data-checks"):
    response = client.get(url)
    if "Data checks are running." in response.text:
        response = client.get(url)
    return response.text


class TestRecordIntegrity:
    def test_summary_lists_gaps_and_keeps_dismissed_ones(self, client, app):
        uid, tid, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        with app.app_context():
            _log(ac_id, 1, flight=(10.0, 11.0), engine=(100.0, 101.2))
            _log(ac_id, 2, flight=(12.5, 13.0), engine=(101.2, 102.0))
            _log(ac_id, 3, flight=(12.8, 13.5), engine=(102.0, 103.0))
            _log(ac_id, 4)  # no counters at all
            db.session.add(
                Aircraft(tenant_id=tid, registration="OO-NIL", make="X", model="Y")
            )
            db.session.commit()
            later = Flight.query.filter_by(date=date(2025, 3, 2)).one().id

        page = _page(client)
        assert 'id="record-integrity"' in page
        assert "4 flights logged" in page and "from 2025-03-01 to 2025-03-04" in page
        assert "one flight has no counter reading" in page
        assert "1.5 h counted with no flight logged" in page
        assert "went back 0.2 h between flights" in page
        assert "+1.5 h" in page and "-0.2 h" in page
        assert "OO-NIL" not in page  # nothing logged: no summary
        assert "Acknowledged" not in page

        client.post(
            f"/config/data-checks/{later}/dismiss", data={"key": "flight_counter:11.0"}
        )
        page = _page(client)
        assert "Acknowledged" in page  # still disclosed in the summary
        assert "+1.5 h" in page
        # A type filter shows only that type's findings, not the summary.
        assert 'id="record-integrity"' not in _page(
            client, "/config/data-checks?kind=flight_counter"
        )

    def test_continuous_log(self, client, app):
        uid, _tid, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        with app.app_context():
            _log(ac_id, 1, engine=(100.0, 101.0))
            _log(ac_id, 2, engine=(101.0, 102.0))
            db.session.commit()
        page = _page(client)
        assert "No counter gaps" in page and "2 flights logged" in page
        assert "no counter reading" not in page

    def test_totals_per_counter(self):
        gaps = [
            ri.CounterGap(1, "2025-03-01", "engine_counter", 10.0, 12.0, False),
            ri.CounterGap(2, "2025-03-02", "engine_counter", 13.0, 12.5, True),
            ri.CounterGap(3, "2025-03-03", "flight_counter", 5.0, 5.3, False),
        ]
        record = ri.AircraftRecord(None, 3, None, None, 0, gaps)
        assert record.kinds == ["flight_counter", "engine_counter"]
        assert (
            record.unlogged("engine_counter"),
            record.backwards("engine_counter"),
        ) == (2.0, 0.5)
        assert record.backwards("flight_counter") == 0
        assert record.acknowledged == 1


class TestRecordIntegrityPrint:
    def test_print_page(self, client, app):
        uid, tid, ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        with app.app_context():
            _log(ac_id, 1, flight=(10.0, 11.0))
            _log(ac_id, 2, flight=(12.5, 13.0))
            other = Aircraft(tenant_id=tid, registration="OO-NIL", make="X", model="Y")
            db.session.add(other)
            db.session.commit()
            later = Flight.query.filter_by(date=date(2025, 3, 2)).one().id
            other_id = other.id

        url = "/config/data-checks/record/OO-GPS"
        assert f'href="{url}"' in _page(client)  # linked from the summary
        client.post(
            f"/config/data-checks/{later}/dismiss", data={"key": "flight_counter:11.0"}
        )
        page = client.get(url).text
        assert 'id="record-integrity-print"' in page and "data-oh-print" in page
        assert "GPS Test Hangar" in page and "Cessna 172" in page
        assert "OO-GPS" in page and "Generated " in page
        assert "2 flights logged" in page and "+1.5 h" in page
        assert "Acknowledged" in page and "What these figures mean" in page
        assert f'href="{url}"' not in page  # no Print link on the print page
        # By id too, like other aircraft pages.
        assert client.get(f"/config/data-checks/record/{ac_id}").status_code == 200

        empty = client.get(f"/config/data-checks/record/{other_id}").text
        assert "No flights logged for this aircraft yet." in empty

    def test_other_hangars_aircraft_is_not_found(self, client, app):
        uid, _tid, _ac_id = _make_user_and_aircraft(app)
        _login(client, uid)
        with app.app_context():
            from models import Tenant  # pyright: ignore[reportMissingImports]

            tenant = Tenant(name="Elsewhere")
            db.session.add(tenant)
            db.session.flush()
            foreign = Aircraft(
                tenant_id=tenant.id, registration="OO-FAR", make="X", model="Y"
            )
            db.session.add(foreign)
            db.session.commit()
            foreign_id = foreign.id
        assert client.get(f"/config/data-checks/record/{foreign_id}").status_code == 404


def test_airborne_and_overlap_findings_in_screen_and_print(app, client) -> None:
    uid, _tid, ac_id = _make_user_and_aircraft(app)
    _login(client, uid)
    with app.app_context():
        ac = db.session.get(Aircraft, ac_id)
        flights = [
            Flight(
                aircraft_id=ac_id,
                date=date(2025, 6, 1),
                takeoff_time=time(10),
                landing_time=time(11),
                flight_time_counter_start=100,
                flight_time_counter_end=102,
                flight_time=2,
            ),
            Flight(
                aircraft_id=ac_id,
                date=date(2025, 6, 1),
                takeoff_time=time(10, 30),
                landing_time=time(11, 30),
                flight_time_counter_start=102,
                flight_time_counter_end=103.1,
            ),
            Flight(
                aircraft_id=ac_id,
                date=date(2025, 6, 2),
                takeoff_time=time(23, 45),
                landing_time=time(0, 15),
                flight_time_counter_start=103.1,
                flight_time_counter_end=103.6,
            ),
            Flight(
                aircraft_id=ac_id,
                date=date(2025, 6, 3),
                departure_time=time(9),
                arrival_time=time(10),
                flight_time_counter_start=103.6,
                flight_time_counter_end=105.6,
            ),
            Flight(
                aircraft_id=ac_id,
                date=date(2025, 6, 4),
                takeoff_time=time(9),
                landing_time=time(9),
                flight_time_counter_start=105.6,
                flight_time_counter_end=107.6,
            ),
        ]
        db.session.add_all(flights)
        db.session.commit()
        record = ri.aircraft_record(ac)
        assert record is not None
        assert [
            (f.flight_id, f.counter_hours, f.airborne_hours)
            for f in record.airborne_mismatches
        ] == [(flights[0].id, 2.0, 1.0)]
        assert len(record.overlaps) == 1
        overlap = record.overlaps[0]
        assert (overlap.flight_id, overlap.other_flight_id) == (
            flights[1].id,
            flights[0].id,
        )
        registration = ac.registration

    page = _page(client)
    assert "Overlapping flights" in page and "High" in page
    assert "Flight counter and airborne time disagree" in page and "Medium" in page
    assert "Counter change: 2.0 h. Takeoff to landing: 1.00 h." in page
    client.post(
        f"/config/data-checks/{overlap.flight_id}/dismiss", data={"key": overlap.key}
    )
    printed = client.get(f"/config/data-checks/record/{registration}").text
    assert "Overlapping flights" in printed and "Acknowledged" in printed
    assert 'class="mt-2" open' in printed
    assert "Check the original dates and times for both flights." in printed
