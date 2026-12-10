"""
Demo seed — creates N isolated visitor slots (default: 5).
Each slot is an independent tenant + four users (owner, pilot, maintenance,
viewer) + fleet, populated via the shared seed_fleet() helper.
Called by docker-init-db.py at container startup (always wipes first)
and by `flask seed-demo` from the refresh cron script.
"""

import contextlib
import os
import random
import shutil
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

import pw_hash as _pw  # pyright: ignore[reportMissingImports]
from _seed_helpers import (
    seed_demo_lande_group,
    seed_fleet,
    seed_passports,
    seed_pilot_profiles,
    seed_places,
    seed_reservations,
    seed_shared_ownership_tenant,
    seed_sole_operator_tenant,
    seed_sole_pilot_tenant,
    seed_upload_folder,
)  # pyright: ignore[reportMissingImports]
from flask import current_app
from models import DemoSlot, Role, Tenant, TenantUser, User, UserAllAircraftAccess, db
from sqlalchemy import text

_DEFAULT_BASE = 5
_DEFAULT_CAP = 20
_MAX_CAP = 100
_POOL_LOCK_ID = 7283910464
_SQLITE_POOL_LOCK = Lock()


def _positive_setting(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        return default
    return value if value > 0 else default


def _slot_cap() -> int:
    return min(_positive_setting("OPENHANGAR_DEMO_MAX_SLOTS", _DEFAULT_CAP), _MAX_CAP)


@contextlib.contextmanager
def _pool_lock() -> Iterator[None]:
    if db.engine.dialect.name == "postgresql":
        db.session.execute(
            text("SELECT pg_advisory_xact_lock(:id)"), {"id": _POOL_LOCK_ID}
        )
        yield
    else:
        with _SQLITE_POOL_LOCK:
            yield


def _slot_count() -> int:
    return min(
        _positive_setting("OPENHANGAR_DEMO_SLOT_COUNT", _DEFAULT_BASE), _slot_cap()
    )


def seed() -> None:
    """Wipe all demo tenants/users and recreate N fresh slots."""
    import os as _os

    _env = _os.environ.get("OPENHANGAR_ENV", "production")
    if _env != "demo":
        raise RuntimeError(
            f"demo_seed.seed() must not be called in {_env!r} environment. "
            "Set OPENHANGAR_ENV=demo."
        )
    with _pool_lock():
        _wipe_and_seed()


def _wipe_and_seed() -> None:
    upload_folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
    if os.path.isdir(upload_folder):
        for entry in os.scandir(upload_folder):
            if entry.is_dir():
                shutil.rmtree(entry.path, ignore_errors=True)
            else:
                with contextlib.suppress(OSError):  # file may already be gone
                    os.unlink(entry.path)

    existing = DemoSlot.query.all()
    for slot in existing:
        tenant = db.session.get(Tenant, slot.tenant_id)
        # Delete the slot row itself before the users/tenants it points to.
        # demo_slots.user_id (and friends) are ondelete="CASCADE" FKs, so
        # deleting a referenced user first would let the DB cascade remove
        # this row out from under the ORM, and the later explicit
        # db.session.delete(slot) would then match 0 rows (SAWarning).
        db.session.delete(slot)
        for uid in [
            slot.user_id,
            slot.renter_user_id,
            slot.maintenance_user_id,
            slot.viewer_user_id,
        ]:
            if uid:
                user = db.session.get(User, uid)
                if user:
                    db.session.delete(user)
        # sole_pilot and sole_operator users live in their own separate tenants
        for uid in [slot.sole_pilot_user_id, slot.sole_operator_user_id]:
            if uid:
                sub_tu = TenantUser.query.filter_by(user_id=uid).first()
                if sub_tu:
                    sub_tenant = db.session.get(Tenant, sub_tu.tenant_id)
                    if sub_tenant:
                        db.session.delete(sub_tenant)
                user = db.session.get(User, uid)
                if user:
                    db.session.delete(user)
        # shared-ownership sub-tenant has 3 co-owner users, not 1 — tracked
        # by tenant id directly rather than a single user id.
        if slot.shared_ownership_tenant_id:
            for sub_tu in TenantUser.query.filter_by(
                tenant_id=slot.shared_ownership_tenant_id
            ).all():
                sub_user = db.session.get(User, sub_tu.user_id)
                if sub_user:
                    db.session.delete(sub_user)
            sub_tenant = db.session.get(Tenant, slot.shared_ownership_tenant_id)
            if sub_tenant:
                db.session.delete(sub_tenant)
        if tenant:
            # Personal-account friends (no role) belong to the slot's tenant only.
            for friend_tu in TenantUser.query.filter(
                TenantUser.tenant_id == tenant.id, TenantUser.access_scope != "full"
            ).all():
                friend = db.session.get(User, friend_tu.user_id)
                if friend:
                    db.session.delete(friend)
            db.session.delete(tenant)
    db.session.flush()

    n = _slot_count()
    dummy_hash = _pw.hash("demo-slot-password")

    used_display_ids: set[int] = set()

    for i in range(1, n + 1):
        _build_slot(i, dummy_hash, used_display_ids)

    db.session.commit()
    print(
        f"Demo seed complete: {n} slots created "
        "(owner + pilot + maintenance + viewer + sole-pilot + sole-operator + "
        "shared-ownership per slot)."
    )


def reserve_slot(busy_window: timedelta) -> tuple[DemoSlot | None, bool]:
    """Reuse a free slot or provision one. The bool indicates an existing pool."""
    with _pool_lock():
        reserved_at = datetime.now(UTC)
        cutoff = reserved_at - busy_window
        slot = (
            DemoSlot.query.filter(
                db.or_(
                    DemoSlot.last_activity_at.is_(None),
                    DemoSlot.last_activity_at < cutoff,
                )
            )
            .order_by(DemoSlot.last_activity_at.asc().nullsfirst(), DemoSlot.id)
            .with_for_update()
            .first()
        )
        if slot is not None:
            slot.last_activity_at = reserved_at
            db.session.commit()
            return slot, True

        slots = DemoSlot.query.with_entities(DemoSlot.id, DemoSlot.display_id).all()
        if not slots or len(slots) >= _slot_cap():
            return None, bool(slots)

        slot_id = max(row.id for row in slots) + 1
        used_display_ids = {
            row.display_id for row in slots if row.display_id is not None
        }
        return _provision_slot(slot_id, used_display_ids, reserved_at), True


def _provision_slot(
    i: int, used_display_ids: set[int], reserved_at: datetime
) -> DemoSlot:
    # Bundled seed files are staged separately from the live upload tree. If
    # provisioning fails, roll back the tenants and remove only our own files.
    upload_folder = Path(current_app.config.get("UPLOAD_FOLDER", "/data/uploads"))
    upload_folder.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".demo-slot-", dir=upload_folder) as staging:
        published: list[Path] = []
        created_dirs: list[Path] = []
        try:
            with seed_upload_folder(staging):
                slot = _build_slot(i, _pw.hash("demo-slot-password"), used_display_ids)
                slot.last_activity_at = reserved_at
                db.session.flush()
            staged_root = Path(staging)
            for item in sorted(staged_root.rglob("*")):
                destination = upload_folder / item.relative_to(staged_root)
                if item.is_dir():
                    if not destination.is_dir():
                        destination.mkdir()
                        created_dirs.append(destination)
                else:
                    # Staging is on the same filesystem. A link fails if
                    # the destination exists, so it cannot overwrite a file.
                    os.link(item, destination)
                    published.append(destination)
            db.session.commit()
        except Exception:
            db.session.rollback()
            for item in published:
                with contextlib.suppress(OSError):
                    item.unlink()
            for item in reversed(created_dirs):
                with contextlib.suppress(OSError):
                    item.rmdir()
            raise
    return slot


def _build_slot(i: int, dummy_hash: str, used_display_ids: set[int]) -> DemoSlot:
    display_id = random.randint(1000, 9999)  # nosec B311  # cosmetic ID, not security-sensitive
    while display_id in used_display_ids:
        display_id = random.randint(1000, 9999)  # nosec B311
    used_display_ids.add(display_id)

    tenant = Tenant(name=f"Demo Hangar #{display_id}", slug=f"demo-{display_id}")
    db.session.add(tenant)
    db.session.flush()

    def _make_user(
        email: str,
        name: str,
        role: Role,
        *,
        _tenant: Tenant = tenant,
        is_pilot: bool = False,
        is_maintenance: bool = False,
    ) -> User:
        u = User(
            email=email,
            password_hash=dummy_hash,
            totp_secret=None,
            is_active=True,
            name=name,
        )
        db.session.add(u)
        db.session.flush()
        db.session.add(
            TenantUser(
                user_id=u.id,
                tenant_id=_tenant.id,
                role=role,
                is_pilot=is_pilot,
                is_maintenance=is_maintenance,
            )
        )
        return u

    owner_user = _make_user(f"demo-owner-{i}@openhangar.demo", "Demo Owner", Role.OWNER)

    pilot_user = _make_user(
        f"demo-pilot-{i}@openhangar.demo", "Demo Pilot", Role.PILOT, is_pilot=True
    )

    maint_user = _make_user(
        f"demo-maintenance-{i}@openhangar.demo",
        "Demo Mechanic",
        Role.MAINTENANCE,
        is_maintenance=True,
    )

    viewer_user = _make_user(
        f"demo-viewer-{i}@openhangar.demo", "Demo Viewer", Role.VIEWER
    )

    # All non-owner users get all-planes access so every role can explore the full fleet
    for u in (pilot_user, maint_user, viewer_user):
        db.session.add(UserAllAircraftAccess(user_id=u.id, tenant_id=tenant.id))

    aircraft = seed_fleet(tenant.id)
    seed_reservations(aircraft, [owner_user.id, pilot_user.id])
    seed_pilot_profiles(owner_user.id)
    seed_pilot_profiles(pilot_user.id)
    seed_passports(tenant.id, owner_user.id, aircraft, demo=True)
    seed_demo_lande_group(
        tenant.id,
        owner_user.id,
        f"demo-friend-{i}@openhangar.demo",
        dummy_hash,
    )
    seed_places(
        tenant.id,
        owner_user.id,
        pilot_user.id,
        f"demo-friend-{i}@openhangar.demo",
    )

    # ── Sole-pilot sub-tenant (logbook only, no fleet) ────────────────────
    sp_tenant = Tenant(
        name=f"Demo Solo Pilot #{display_id}", slug=f"demo-sp-{display_id}"
    )
    db.session.add(sp_tenant)
    db.session.flush()
    sp_user = User(
        email=f"demo-sp-{i}@openhangar.demo",
        password_hash=dummy_hash,
        totp_secret=None,
        is_active=True,
        name="Demo Solo Pilot",
    )
    db.session.add(sp_user)
    db.session.flush()
    db.session.add(
        TenantUser(
            user_id=sp_user.id,
            tenant_id=sp_tenant.id,
            role=Role.OWNER,
            is_pilot=True,
        )
    )
    seed_sole_pilot_tenant(sp_tenant.id, sp_user.id, fleet_tenant_id=tenant.id)

    # ── Sole-operator sub-tenant (owner manages own fleet) ────────────────
    so_tenant = Tenant(
        name=f"Demo Solo Operator #{display_id}", slug=f"demo-so-{display_id}"
    )
    db.session.add(so_tenant)
    db.session.flush()
    so_user = User(
        email=f"demo-so-{i}@openhangar.demo",
        password_hash=dummy_hash,
        totp_secret=None,
        is_active=True,
        name="Demo Solo Operator",
    )
    db.session.add(so_user)
    db.session.flush()
    db.session.add(
        TenantUser(
            user_id=so_user.id,
            tenant_id=so_tenant.id,
            role=Role.OWNER,
            is_pilot=True,
        )
    )
    seed_sole_operator_tenant(so_tenant.id, so_user.id)

    # ── Shared-ownership sub-tenant (3 co-owners on one shared aircraft) ──
    sho_tenant = Tenant(
        name=f"Demo Shared Ownership #{display_id}", slug=f"demo-sho-{display_id}"
    )
    db.session.add(sho_tenant)
    db.session.flush()
    sho_user_ids: list[int] = []
    for co_owner_name in (
        "Demo Co-Owner Alice",
        "Demo Co-Owner Bob",
        "Demo Co-Owner Carol",
    ):
        sho_user = User(
            email=f"demo-sho-{len(sho_user_ids) + 1}-{i}@openhangar.demo",
            password_hash=dummy_hash,
            totp_secret=None,
            is_active=True,
            name=co_owner_name,
        )
        db.session.add(sho_user)
        db.session.flush()
        # All three get OWNER role: a small co-ownership group typically
        # manages the aircraft together, and it sidesteps needing a
        # separate per-aircraft access grant for Bob/Carol on top of
        # their AircraftOwner row (OWNER/ADMIN bypass that check).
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

    slot = DemoSlot(
        id=i,
        display_id=display_id,
        tenant_id=tenant.id,
        user_id=owner_user.id,
        renter_user_id=pilot_user.id,
        maintenance_user_id=maint_user.id,
        viewer_user_id=viewer_user.id,
        sole_pilot_user_id=sp_user.id,
        sole_operator_user_id=so_user.id,
        shared_ownership_tenant_id=sho_tenant.id,
        shared_ownership_user_id=sho_user_ids[0],
        last_activity_at=None,
    )
    db.session.add(slot)
    return slot
