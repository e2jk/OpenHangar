"""Run tenant data checks outside HTTP requests."""

from __future__ import annotations

import logging
import threading

from flask import Flask, current_app  # pyright: ignore[reportMissingImports]
from models import AppSetting, db  # pyright: ignore[reportMissingImports]

from services.advisory_lock import advisory_lock_scope  # pyright: ignore[reportMissingImports]
from services.data_checks import refresh_open_count  # pyright: ignore[reportMissingImports]

log = logging.getLogger("openhangar.data_checks")
_STATUS_PREFIX = "data_checks:job:"
# One advisory-lock key per tenant, outside the fixed scheduler IDs: the
# namespace plus the tenant id (below 2**31) stays a signed 64-bit integer,
# as PostgreSQL requires (7283910462 << 31 didn't, and every run failed).
_LOCK_NAMESPACE = 7283910462 << 20
_slots: set[tuple[Flask, int]] = set()
_slots_lock = threading.Lock()


def _claim(slot: tuple[Flask, int]) -> bool:
    with _slots_lock:
        if slot in _slots:
            return False
        _slots.add(slot)
        return True


def _release(slot: tuple[Flask, int]) -> None:
    with _slots_lock:
        _slots.remove(slot)


def _set_status(tenant_id: int, value: str) -> None:
    key = f"{_STATUS_PREFIX}{tenant_id}"
    setting = db.session.get(AppSetting, key)
    if setting is None:
        db.session.add(AppSetting(key=key, value=value))
    else:
        setting.value = value


def status(tenant_id: int) -> str | None:
    """Return the tenant's current or most recent job state.

    A running marker without its lock means the worker stopped before it
    could record an outcome. Report a failure so the user can retry.
    """
    with _slots_lock:
        if (current_app._get_current_object(), tenant_id) in _slots:  # type: ignore[attr-defined]
            return "running"
    setting = db.session.get(AppSetting, f"{_STATUS_PREFIX}{tenant_id}")
    if setting is None or setting.value != "running":
        return setting.value if setting is not None else None
    with advisory_lock_scope(db, _LOCK_NAMESPACE + tenant_id) as acquired:
        if not acquired:
            return "running"
        # The job could have just committed its result and released the lock.
        db.session.refresh(setting)
        return "failed" if setting.value == "running" else setting.value


def _perform(tenant_id: int, force: bool) -> bool:
    """Check one tenant, publishing the findings and completion together."""
    try:
        with advisory_lock_scope(db, _LOCK_NAMESPACE + tenant_id) as acquired:
            if not acquired:
                return False
            try:
                _set_status(tenant_id, "running")
                db.session.commit()
                refresh_open_count(tenant_id, force=force)
                _set_status(tenant_id, "completed")
                db.session.commit()
            except Exception:
                log.exception("Data checks failed for tenant %s", tenant_id)
                db.session.rollback()
                _set_status(tenant_id, "failed")
                db.session.commit()
                return False
    except Exception:
        log.exception("Could not run data checks for tenant %s", tenant_id)
        db.session.rollback()
        return False
    return True


def run(tenant_id: int, *, force: bool = False) -> bool:
    """Run in an existing app context, for the daily background scheduler."""
    slot = (current_app._get_current_object(), tenant_id)  # type: ignore[attr-defined]
    if not _claim(slot):
        return False
    try:
        return _perform(tenant_id, force)
    finally:
        _release(slot)


def _worker(slot: tuple[Flask, int], force: bool) -> None:
    app, tenant_id = slot
    try:
        with app.app_context():
            _perform(tenant_id, force)
    finally:
        _release(slot)


def start(app: Flask, tenant_id: int, *, force: bool = False) -> bool:
    """Dispatch a check, returning False when dispatch is already pending.

    In the background, unless `DATA_CHECKS_IN_BACKGROUND` (app config) is
    off, as it is when testing: the tests' requests all share one SQLite
    connection, and a check still running when the test's next request
    came in used it at the same time ("bad parameter or other API misuse").
    """
    slot = (app, tenant_id)
    if not _claim(slot):
        return False
    if not app.config.get("DATA_CHECKS_IN_BACKGROUND", not app.testing):
        _worker(slot, force)
        return True
    try:
        threading.Thread(
            target=_worker, args=(slot, force), name="data-checks", daemon=True
        ).start()
    except RuntimeError:
        _release(slot)
        log.exception("Could not start data checks for tenant %s", tenant_id)
        return False
    return True
