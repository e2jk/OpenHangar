"""Personal debriefs stay with their author, even on a shared flight."""

from datetime import date
from hashlib import sha256

from flask import Flask
from flask.testing import FlaskClient
from models import Flight, FlightDebrief, Role, TenantUser, db

from tests.test_pilot_logbook import _add_logbook_entry, _create_user_and_tenant, _login

_LIST = "/pilot/logbook/debriefs"
_GOAL = f"{_LIST}/goal"


def test_debrief_answers_are_private_on_a_shared_flight(
    app: Flask, client: FlaskClient
) -> None:
    uid, _ = _create_user_and_tenant(app)
    crew, crew_tenant = _create_user_and_tenant(app, "crew@example.com")
    _create_user_and_tenant(app, "admin@example.com")
    with app.app_context():
        db.session.get(TenantUser, (crew, crew_tenant)).role = Role.ADMIN
        db.session.commit()
    flight_id = _add_logbook_entry(
        app, uid, second_crew_user_id=crew, remarks="Flight notes"
    )
    edit = f"{_LIST}/{flight_id}"
    detail = f"/pilot/logbook/{flight_id}/view"

    _login(app, client)
    assert 'hx-history="false"' in client.get(edit).text
    assert "You can add a debrief" in client.get(_LIST).text
    assert f'href="{_LIST}"' in client.get("/pilot/logbook").text
    assert client.post(edit, data={}).status_code == 302
    assert client.post(edit, data={"skill": "x" * 501}).status_code == 422
    assert client.post(edit, data={"decision": "a\x00b"}).status_code == 422
    assert (
        client.post(
            edit, data={"surprise": "My private surprise", "goal": "<practice>"}
        ).status_code
        == 302
    )
    assert "My private surprise" in client.get(edit).text
    page = client.get(detail)
    assert "My private surprise" in page.text
    assert 'hx-history="false"' in page.text
    assert "no-store" in page.headers["Cache-Control"]
    assert "&lt;practice&gt;" in client.get(_LIST).text
    assert "&lt;practice&gt;" in client.get(_GOAL).text
    assert _GOAL in client.get("/pilot/logbook/new").text
    assert "&lt;practice&gt;" not in client.get("/pilot/logbook/new").text

    with app.app_context():
        assert db.session.get(Flight, flight_id).notes == "Flight notes"
        own_goal = FlightDebrief.query.filter_by(user_id=uid).one().id

    _login(app, client, "crew@example.com")
    assert "My private surprise" not in client.get(detail).text
    assert "My private surprise" not in client.get(edit).text
    assert "&lt;practice&gt;" not in client.get(_GOAL).text
    assert client.post(f"{_GOAL}/{own_goal}/done").status_code == 404
    assert client.post(edit, data={"surprise": "Crew reflection"}).status_code == 302

    _login(app, client, "admin@example.com")
    assert client.get(edit).status_code == 404
    assert client.post(edit, data={"surprise": "Other account"}).status_code == 404
    assert client.post(f"{_GOAL}/{own_goal}/done").status_code == 404

    _login(app, client)
    assert "Crew reflection" not in client.get(detail).text
    assert client.post(edit, data={}).status_code == 302
    with app.app_context():
        assert FlightDebrief.query.filter_by(user_id=uid).count() == 0
        assert (
            FlightDebrief.query.filter_by(user_id=crew).one().surprise
            == "Crew reflection"
        )


def test_goal_carries_forward_and_reopens_only_when_changed(
    app: Flask, client: FlaskClient
) -> None:
    uid, _ = _create_user_and_tenant(app)
    older = _add_logbook_entry(app, uid, date=date(2026, 8, 1))
    newer = _add_logbook_entry(app, uid, date=date(2026, 8, 2))
    _login(app, client)

    client.post(f"{_LIST}/{older}", data={"goal": "Older goal"})
    client.post(f"{_LIST}/{newer}", data={"goal": "Newer goal"})
    reminder = client.get(_GOAL)
    assert "Newer goal" in reminder.text
    assert "Older goal" not in reminder.text
    assert "no-store" in reminder.headers["Cache-Control"]
    assert 'hx-history="false"' in reminder.text

    with app.app_context():
        goal_id = FlightDebrief.query.filter_by(flight_id=newer).one().id
    done = f"{_GOAL}/{goal_id}/done"
    submitted_goal = {"goal_version": sha256(b"Newer goal").hexdigest()}
    assert client.post(done, data=submitted_goal).status_code == 302
    assert client.post(done, data=submitted_goal).status_code == 302
    assert "Older goal" in client.get(_GOAL).text
    assert "Goal completed" in client.get(_LIST).text

    client.post(f"{_LIST}/{newer}", data={"goal": "Newer goal", "workload": "Notes"})
    assert "Older goal" in client.get(_GOAL).text
    client.post(f"{_LIST}/{newer}", data={"goal": "Revised goal"})
    assert client.post(done, data=submitted_goal).status_code == 302
    assert "Revised goal" in client.get(_GOAL).text
