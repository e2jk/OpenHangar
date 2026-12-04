"""Printable hangar sheet (#666): one page to carry to the aircraft, with its
open snags and the maintenance overdue or due soon."""

from datetime import UTC, date, datetime, timedelta

import pw_hash as _pw_hash  # pyright: ignore[reportMissingImports]
from models import (  # pyright: ignore[reportMissingImports]
    Component,
    MaintenanceTrigger,
    PermissionBit,
    Role,
    Snag,
    TenantUser,
    TriggerType,
    User,
    UserAircraftAccess,
    db,
)

from tests.test_maintenance import _add_aircraft, _create_user_and_tenant, _login


def _sheet(client, acid):
    return client.get(f"/aircraft/{acid}/maintenance/hangar-sheet")


def test_snags_and_maintenance_due(app, client):
    _uid, tid = _create_user_and_tenant(app)
    acid = _add_aircraft(app, tid)
    with app.app_context():
        prop = Component(
            aircraft_id=acid, type="propeller", position="front", make="MT", model="MTV"
        )
        db.session.add(prop)
        db.session.flush()
        db.session.add_all(
            [
                Snag(aircraft_id=acid, title="Nav light out", reporter="VOGEL"),
                Snag(
                    aircraft_id=acid,
                    title="Brake fluid leak",
                    description="Left wheel",
                    is_grounding=True,
                    reported_at=datetime(2026, 11, 1, tzinfo=UTC),
                ),
                Snag(
                    aircraft_id=acid,
                    title="Fixed one",
                    resolved_at=datetime(2026, 11, 2, tzinfo=UTC),
                ),
                MaintenanceTrigger(
                    aircraft_id=acid,
                    name="Annual",
                    trigger_type=TriggerType.CALENDAR,
                    due_date=date.today() - timedelta(days=1),
                ),
                MaintenanceTrigger(
                    aircraft_id=acid,
                    name="Propeller check",
                    trigger_type=TriggerType.CALENDAR,
                    due_date=date.today() + timedelta(days=10),
                    component_id=prop.id,
                ),
                MaintenanceTrigger(
                    aircraft_id=acid,
                    name="Far away",
                    trigger_type=TriggerType.CALENDAR,
                    due_date=date.today() + timedelta(days=400),
                ),
            ]
        )
        db.session.commit()
    _login(app, client)
    html = _sheet(client, acid).get_data(as_text=True)
    # Grounding snags first; resolved ones left out.
    assert html.index("Brake fluid leak") < html.index("Nav light out")
    assert "Fixed one" not in html and "Left wheel" in html
    # Overdue first, then due soon; nothing that isn't due soon.
    assert html.index("Annual") < html.index("Propeller check")
    assert "propeller (front)" in html and "Far away" not in html
    assert "data-oh-print" in html
    maintenance = client.get(f"/aircraft/{acid}/maintenance").get_data(as_text=True)
    assert (
        "/maintenance/hangar-sheet" in maintenance
        and "hangar-sheet-link" in maintenance
    )


def test_nothing_to_report(app, client):
    _uid, tid = _create_user_and_tenant(app)
    acid = _add_aircraft(app, tid)
    _login(app, client)
    html = _sheet(client, acid).get_data(as_text=True)
    assert "No open snags." in html and "Nothing overdue or due soon." in html


def test_hours_and_landings_triggers(app, client):
    _uid, tid = _create_user_and_tenant(app)
    acid = _add_aircraft(app, tid)
    with app.app_context():
        db.session.add_all(
            [
                MaintenanceTrigger(
                    aircraft_id=acid,
                    name="Oil change",
                    trigger_type=TriggerType.HOURS,
                    due_date=date.today() - timedelta(days=1),
                    due_engine_hours=200.0,
                ),
                MaintenanceTrigger(
                    aircraft_id=acid,
                    name="Tyres",
                    trigger_type=TriggerType.LANDINGS,
                    due_date=date.today() - timedelta(days=1),
                    due_landings=500,
                ),
            ]
        )
        db.session.commit()
    _login(app, client)
    html = _sheet(client, acid).get_data(as_text=True)
    assert "200.0 h" in html and "500" in html


def test_without_maintenance_access(app, client):
    _admin, tid = _create_user_and_tenant(app)
    acid = _add_aircraft(app, tid)
    with app.app_context():
        user = User(
            email="renter@example.com",
            password_hash=_pw_hash.hash("testpassword123"),
            is_active=True,
        )
        db.session.add(user)
        db.session.flush()
        db.session.add(TenantUser(user_id=user.id, tenant_id=tid, role=Role.PILOT))
        db.session.add(
            UserAircraftAccess(
                user_id=user.id,
                aircraft_id=acid,
                permissions_mask=PermissionBit.VIEW_AIRCRAFT,
            )
        )
        db.session.commit()
    _login(app, client, "renter@example.com")
    assert _sheet(client, acid).status_code == 403
