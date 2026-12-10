"""Permissions and manifest registration for desktop file launch."""

from flask import Flask
from flask.testing import FlaskClient
from models import Aircraft, Role, Tenant, TenantUser, db

from tests.test_gps_import import _login, _make_user_and_aircraft


def test_manifest_registers_supported_file_types(client: FlaskClient) -> None:
    handler = client.get("/manifest.json").get_json()["file_handlers"][0]
    assert handler["action"] == "/pwa/open-file"
    assert handler["launch_type"] == "multiple-clients"
    assert handler["accept"]["application/pdf"] == [".pdf"]
    assert handler["accept"]["text/csv"] == [".csv"]
    assert client.get(handler["action"]).status_code == 302


def test_chooser_follows_aircraft_and_role_access(
    app: Flask, client: FlaskClient
) -> None:
    uid, tid, _aircraft_id = _make_user_and_aircraft(app)
    with app.app_context():
        other = Tenant(name="Other test hangar")
        db.session.add(other)
        db.session.flush()
        db.session.add(
            Aircraft(
                tenant_id=other.id, registration="OO-FAR", make="Test", model="Aircraft"
            )
        )
        db.session.commit()

    _login(client, uid)
    owner = client.get("/pwa/open-file").text
    assert "/aircraft/OO-GPS/documents/upload" in owner
    assert "/aircraft/OO-GPS/gps-import" in owner
    assert "/aircraft/OO-GPS/flights/import" in owner
    assert "/pilot/logbook/import" in owner
    assert "OO-FAR" not in owner
    with app.app_context():
        db.session.get(TenantUser, (uid, tid)).role = Role.PILOT
        db.session.commit()
    pilot = client.get("/pwa/open-file").text
    assert "/pilot/logbook/import" in pilot
    assert "OO-GPS" not in pilot
