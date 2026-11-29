"""
Development seed data.
Creates a default admin user + tenant and a sample fleet so the app is
usable immediately after a fresh dev install without going through the
setup wizard.

Fleet content lives in _seed_helpers.py and is shared with demo_seed.
Credentials printed to container logs on first run.
Never loaded in production.
"""

import random

import pw_hash as _pw  # pyright: ignore[reportMissingImports]
from _seed_helpers import (  # pyright: ignore[reportMissingImports]
    seed_fleet,
    seed_group_passport,
    seed_passports,
    seed_personal_minimums,
    seed_pilot_profiles,
    seed_places,
    seed_rental_cycle,
    seed_reservations,
    seed_shared_ownership_on_existing_aircraft,
    seed_shared_ownership_tenant,
)
from models import (
    Role,
    Tenant,
    TenantUser,
    User,
    UserAircraftAccess,
    UserAllAircraftAccess,
    db,
)
from pyotp.totp import TOTP  # pyright: ignore[reportMissingImports]

# Fixed TOTP secret for the dev seed user — add this once to your
# authenticator app and it will always work across DB resets.
_DEV_TOTP_SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"  # nosec B105  # intentional dev-only constant

# A Personal-account friend (no role, no fleet access) in the seeded group passport.
_FRIEND = ("friend@openhangar.dev", "openhangar-dev-friend")
_USERS = [
    # (email, password, role, language, name)
    ("admin@openhangar.dev", "openhangar-dev-1", Role.ADMIN, None, "Alex Admin"),
    ("pierre@openhangar.dev", "openhangar-dev-2", Role.VIEWER, "fr", "Pierre Dupont"),
    ("pilot@openhangar.dev", "openhangar-dev-3", Role.PILOT, None, "Sam Pilot"),
    (
        "maintenance@openhangar.dev",
        "openhangar-dev-4",
        Role.MAINTENANCE,
        None,
        "Max Mechanic",
    ),
    (
        "renter@openhangar.dev",
        "openhangar-dev-5",
        Role.PILOT,
        None,
        "Rita Renter",
    ),
]

# Co-owners of the dedicated OO-SH1 shared-ownership tenant (own tenant,
# separate from Dev Hangar above — mirrors demo_seed's per-slot Alice/Bob/
# Carol so demo seeding stays a straight multiplication of this).
# (email, password, name)
_SHARED_OWNERSHIP_USERS = [
    ("alice@openhangar.dev", "openhangar-dev-6", "Alice Owner"),
    ("bob@openhangar.dev", "openhangar-dev-7", "Bob Owner"),
    ("carol@openhangar.dev", "openhangar-dev-8", "Carol Owner"),
]


def seed() -> None:
    import os as _os

    _env = _os.environ.get("OPENHANGAR_ENV", "production")
    if _env != "development":
        raise RuntimeError(
            f"dev_seed.seed() must not be called in {_env!r} environment. "
            "Set OPENHANGAR_ENV=development."
        )
    # ── Tenant & users ────────────────────────────────────────────────────────
    tenant = Tenant(name="Dev Hangar", slug="dev-hangar")
    db.session.add(tenant)
    db.session.flush()

    admin_user = None
    pilot_user = None
    maintenance_user = None
    viewer_user = None
    renter_user = None
    for email, password, role, language, name in _USERS:
        is_admin = role == Role.ADMIN
        u = User(
            email=email,
            password_hash=_pw.hash(password),
            totp_secret=_DEV_TOTP_SECRET if is_admin else None,
            is_active=True,
            is_instance_admin=is_admin,
            name=name,
            **({"language": language} if language else {}),
        )
        db.session.add(u)
        db.session.flush()
        db.session.add(
            TenantUser(
                user_id=u.id,
                tenant_id=tenant.id,
                role=role,
                is_pilot=role == Role.PILOT,
                is_maintenance=role == Role.MAINTENANCE,
            )
        )
        if is_admin:
            admin_user = u
        if role == Role.PILOT and pilot_user is None:
            pilot_user = u
        elif role == Role.PILOT:
            renter_user = u
        if role == Role.MAINTENANCE:
            maintenance_user = u
        if role == Role.VIEWER:
            viewer_user = u

    # ── Fleet (shared with demo seed) ─────────────────────────────────────────
    aircraft = seed_fleet(tenant.id)
    # aircraft order: [c172, seminole, robin, jodel]
    c172, seminole, robin, jodel = aircraft

    # ── Per-aircraft access for non-owner roles ───────────────────────────────
    # Admin gets all-planes access (demonstrates the UserAllAircraftAccess path)
    if admin_user:
        db.session.add(
            UserAllAircraftAccess(user_id=admin_user.id, tenant_id=tenant.id)
        )
    if pilot_user:
        db.session.add(UserAircraftAccess(user_id=pilot_user.id, aircraft_id=c172.id))
        db.session.add(
            UserAircraftAccess(user_id=pilot_user.id, aircraft_id=seminole.id)
        )
    if maintenance_user:
        db.session.add(
            UserAircraftAccess(user_id=maintenance_user.id, aircraft_id=robin.id)
        )
        db.session.add(
            UserAircraftAccess(user_id=maintenance_user.id, aircraft_id=jodel.id)
        )
    if viewer_user:
        db.session.add(UserAircraftAccess(user_id=viewer_user.id, aircraft_id=c172.id))
    if renter_user:
        db.session.add(UserAircraftAccess(user_id=renter_user.id, aircraft_id=c172.id))
        db.session.add(
            UserAircraftAccess(user_id=renter_user.id, aircraft_id=seminole.id)
        )

    # ── Reservations ─────────────────────────────────────────────────────────
    assert admin_user is not None  # nosec B101  # mypy narrowing invariant
    _res_pilots = [admin_user.id] + ([pilot_user.id] if pilot_user else [])
    seed_reservations(aircraft, _res_pilots)

    # ── Rental cycle (Phase 37): authorizations, dispatch, charges, downtime ──
    if pilot_user and renter_user:
        seed_rental_cycle(
            tenant.id,
            aircraft,
            owner_user_id=admin_user.id,
            renter_user_id=renter_user.id,
            expired_renter_user_id=pilot_user.id,
        )

    # ── Shared ownership (Phase 39), on the Robin — legacy escape-hatch only,
    # no TenantProfile change, so no other seeded page is affected ──────────
    # Deliberately no UserAircraftAccess grant for pilot_user here: co-owner
    # access to the owner-facing pages (my_share) is checked directly against
    # AircraftOwner, not user_can_access_aircraft, and Robin must stay
    # unreachable to pilot_user on aircraft-assignment-gated pages (e.g.
    # /flights) — see test_access_control.py's
    # test_pilot_cannot_access_unassigned_aircraft, which a UserAircraftAccess
    # grant here used to break.
    if pilot_user and maintenance_user:
        seed_shared_ownership_on_existing_aircraft(
            tenant.id,
            robin,
            [admin_user.id, pilot_user.id, maintenance_user.id],
        )

    # ── Shared-ownership tenant (own OO-SH1 aircraft, 3 co-owners) ────────────
    # Same dedicated-tenant approach demo_seed uses for its per-slot shared-
    # ownership sub-tenant — dev_seed defines it once here, demo multiplies it.
    sho_tenant = Tenant(name="Dev Hangar — Shared Ownership", slug="dev-hangar-sho")
    db.session.add(sho_tenant)
    db.session.flush()
    sho_user_ids: list[int] = []
    for email, password, name in _SHARED_OWNERSHIP_USERS:
        sho_user = User(
            email=email,
            password_hash=_pw.hash(password),
            is_active=True,
            name=name,
        )
        db.session.add(sho_user)
        db.session.flush()
        db.session.add(
            TenantUser(
                user_id=sho_user.id,
                tenant_id=sho_tenant.id,
                role=Role.OWNER,
                is_pilot=True,
            )
        )
        sho_user_ids.append(sho_user.id)
    seed_shared_ownership_tenant(sho_tenant.id, sho_user_ids)

    # ── Pilot profile + sample logbook ────────────────────────────────────────
    seed_pilot_profiles(admin_user.id)
    seed_personal_minimums(admin_user.id)
    # Airfield passports, stamped live from the logbook just seeded
    seed_passports(tenant.id, admin_user.id, aircraft)
    if pilot_user:
        seed_pilot_profiles(
            pilot_user.id,
            date_offset_days=lambda: random.randint(1, 4),  # nosec B311  # seed data, not security-sensitive
            license_number="BE.PPL(A).20387",
        )
    # A group passport with a Personal-account friend, after both logbooks exist.
    seed_group_passport(
        tenant.id,
        admin_user.id,
        pilot_user.id if pilot_user else None,
        _FRIEND[0],
        _pw.hash(_FRIEND[1]),
    )
    seed_places(
        tenant.id,
        admin_user.id,
        pilot_user.id if pilot_user else None,
        _FRIEND[0],
    )

    if _os.environ.get("OPENHANGAR_E2E_SEED") == "1":
        _seed_e2e_extras()

    db.session.commit()

    # ── Log credentials ───────────────────────────────────────────────────────
    admin_email, _, _, _, _ = _USERS[0]
    totp_uri = TOTP(_DEV_TOTP_SECRET).provisioning_uri(
        name=admin_email, issuer_name="OpenHangar"
    )

    role_width = max(
        max(len(r.value) for _, _, r, _, _ in _USERS), len(Role.OWNER.value)
    )
    print("=" * 60)
    print("  DEV SEED CREDENTIALS")
    print(f"  TOTP key : {_DEV_TOTP_SECRET}  (admin only)")
    print(f"  TOTP URI : {totp_uri}")
    print("-" * 60)
    for email, password, role, *_ in _USERS:
        print(f"  {role.value:<{role_width}}  {email}  /  {password}")
    print(f"  {'personal':<{role_width}}  {_FRIEND[0]}  /  {_FRIEND[1]}")
    print("-" * 60)
    print("  Shared-ownership co-owners (Dev Hangar — Shared Ownership / OO-SH1):")
    for email, password, _name in _SHARED_OWNERSHIP_USERS:
        print(f"  {Role.OWNER.value:<{role_width}}  {email}  /  {password}")
    print("-" * 60)
    print(f"  Aircraft seeded : {len(aircraft) + 1}")
    print("=" * 60)


def _seed_e2e_extras() -> None:
    """Synthetic disposable rows shared by local and container browser tests."""
    from datetime import UTC, date, datetime, timedelta

    from models import (
        Aircraft,
        Flight,
        LogbookEntryType,
        PasswordResetToken,
        ShareToken,
        UserInvitation,
    )

    tenant = Tenant.query.filter_by(slug="dev-hangar").one()
    admin = User.query.filter_by(email=_USERS[0][0]).one()
    c172 = Aircraft.query.filter_by(registration="OO-PNH").one()
    seminole = Aircraft.query.filter_by(registration="OO-ABC").one()
    robin = Aircraft.query.filter_by(registration="OO-GRN").one()
    latest = (
        Flight.query.filter_by(aircraft_id=c172.id)
        .order_by(Flight.date.desc(), Flight.id.desc())
        .first()
    )
    if latest is None:
        raise RuntimeError("E2E seed requires the standard C172 flight history")
    if latest.pic_user_id is None:
        latest.pic_user_id = admin.id
        latest.pic_name = latest.pic_name or admin.display_name
        if latest.function_pic is None:
            latest.function_pic = float(latest.flight_time or 1)
        if latest.landings_day is None:
            latest.landings_day = latest.landing_count or 1
    future = date.today() + timedelta(days=365)
    far_future = datetime.now(UTC) + timedelta(days=3650)
    db.session.add_all(
        [
            Flight(
                aircraft_id=aircraft.id,
                date=future,
                departure_icao="EBOS",
                arrival_icao="EBBR",
            )
            for aircraft in (robin, seminole)
        ]
        + [
            Flight(
                pic_user_id=admin.id,
                date=future,
                entry_type=LogbookEntryType.FSTD,
                fstd_type="FNPT",
                fstd_duration=1.5,
                pic_name=admin.display_name,
            ),
            UserInvitation(
                token="e2e-crawl-invite-token",
                tenant_id=tenant.id,
                invited_by_user_id=admin.id,
                email="crawl-invite@example.com",
                role=Role.PILOT,
                expires_at=far_future,
            ),
            ShareToken(
                aircraft_id=c172.id,
                token="e2e-crawl-share-token",
                access_level="summary",
            ),
            PasswordResetToken(
                token="e2e-crawl-reset-token",
                user_id=admin.id,
                generated_by_user_id=admin.id,
                expires_at=far_future,
            ),
        ]
    )
    db.session.flush()
