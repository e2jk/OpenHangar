"""The pre-flight page shows only records the current pilot can access."""

import re
from datetime import date

from flask import Flask
from flask.testing import FlaskClient
from models import (
    Aircraft,
    Flight,
    PilotPreflightCheck,
    PilotProfile,
    Role,
    Tenant,
    TenantUser,
    db,
)
from services.hangar_time import hangar_today

from tests.test_gps_import import _login, _make_user_and_aircraft


def test_preflight_caches_no_private_records_and_checks_aircraft_access(
    app: Flask, client: FlaskClient
) -> None:
    uid, tid, aircraft_id = _make_user_and_aircraft(app)
    assert client.get("/pilot/preflight").status_code == 302
    with app.app_context():
        db.session.get(Aircraft, aircraft_id).insurance_expiry = date(2000, 1, 1)
        db.session.add(PilotProfile(user_id=uid, medical_expiry=date(2035, 6, 9)))
        other = Tenant(name="Other test hangar")
        db.session.add(other)
        db.session.flush()
        foreign = Aircraft(
            tenant_id=other.id, registration="OO-FAR", make="Test", model="Aircraft"
        )
        db.session.add(foreign)
        db.session.add(
            Flight(
                pic_user_id=uid,
                date=hangar_today(),
                other_aircraft_type_icao="C172",
                landings_day=2,
            )
        )
        db.session.commit()
        foreign_id = foreign.id

    _login(client, uid)
    response = client.get(f"/pilot/preflight?aircraft_id={aircraft_id}")
    assert response.status_code == 200
    assert "OO-GPS" in response.text
    assert "OO-FAR" not in response.text
    assert "· 2</dd>" in response.text
    assert client.get(f"/pilot/preflight?aircraft_id={foreign_id}").status_code == 404
    assert "Grounded" in response.text
    assert "2035-06-09" in response.text
    assert 'hx-history="false"' in response.text
    assert "no-store" in response.headers["Cache-Control"]
    assert client.get("/pilot/preflight?aircraft_id=invalid").status_code == 404
    assert (
        client.post("/pilot/preflight", data={"fitness": "concern"}).status_code == 302
    )

    with app.app_context():
        membership = db.session.get(TenantUser, (uid, tid))
        membership.role = Role.PILOT
        db.session.commit()

    assert "OO-GPS" not in client.get("/pilot/preflight").text
    token = re.search(r'name="snapshot" value="([^"]+)"', response.text)
    assert token
    assert (
        client.post("/pilot/preflight", data={"snapshot": token[1]}).status_code == 404
    )
    assert client.get(f"/pilot/preflight?aircraft_id={aircraft_id}").status_code == 404


def test_saved_preflight_keeps_snapshot_and_can_be_linked_or_deleted(
    app: Flask, client: FlaskClient
) -> None:
    uid, _, aircraft_id = _make_user_and_aircraft(app)
    from tests.test_pilot_logbook import _create_user_and_tenant

    other, other_tenant = _create_user_and_tenant(app, "preflight-other@example.com")
    with app.app_context():
        db.session.get(TenantUser, (other, other_tenant)).role = Role.ADMIN
        flight = Flight(
            pic_user_id=uid,
            second_crew_user_id=other,
            aircraft_id=aircraft_id,
            date=hangar_today(),
        )
        db.session.add(flight)
        db.session.add(PilotProfile(user_id=uid, medical_expiry=date(2035, 6, 9)))
        db.session.commit()
        flight_id = flight.id

    _login(client, uid)
    page = client.get(f"/pilot/preflight?aircraft_id={aircraft_id}")
    match = re.search(r'name="snapshot" value="([^"]+)"', page.text)
    assert match
    token = match[1]
    with app.app_context():
        PilotProfile.query.filter_by(user_id=uid).one().medical_expiry = date(
            2038, 8, 1
        )
        db.session.commit()
    assert (
        client.post(
            "/pilot/preflight", data={"snapshot": token, "fitness": "invented"}
        ).status_code
        == 400
    )
    saved = client.post(
        "/pilot/preflight",
        data={
            "snapshot": token,
            "fitness": "borderline",
            "skills": "borderline",
        },
    )
    detail = saved.headers["Location"]
    with app.app_context():
        check = PilotPreflightCheck.query.one()
        assert check.flight_id is None
        check_id = check.id
    view = client.get(detail)
    assert "2035-06-09" in view.text and "2038-08-01" not in view.text
    assert "Several factors were marked borderline." in view.text
    assert 'hx-history="false"' in view.text
    assert "no-store" in view.headers["Cache-Control"]

    debrief = f"/pilot/logbook/debriefs/{flight_id}"
    link = f"/pilot/preflight/link/{flight_id}"
    assert "Link a saved pre-flight check" in client.get(debrief).text
    assert client.post(link, data={"check_id": check_id}).status_code == 302
    assert "Several factors were marked borderline." in client.get(debrief).text
    assert client.post(link, data={"check_id": check_id}).status_code == 302

    _login(client, other)
    assert client.get(detail).status_code == 404
    assert client.post(detail + "/delete").status_code == 404
    assert client.post(detail + "/unlink").status_code == 404
    assert client.post(link, data={"check_id": check_id}).status_code == 404
    assert client.post("/pilot/preflight", data={"snapshot": token}).status_code == 404
    assert "2035-06-09" not in client.get(debrief).text

    _login(client, uid)
    assert client.post(detail + "/unlink").status_code == 302
    assert "Several factors were marked borderline." not in client.get(debrief).text
    assert client.post(detail + "/delete").status_code == 302
    assert client.get(detail).status_code == 404
    assert (
        "You have no saved pre-flight checks."
        in client.get("/pilot/preflight/saved").text
    )
