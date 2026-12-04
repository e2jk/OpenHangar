"""Dispatch manual backups outside the HTTP request and publish their status."""

import logging
from threading import Event, Lock, Thread

from flask import Flask, current_app
from models import AppSetting, db

from services.advisory_lock import advisory_lock_scope

log = logging.getLogger("openhangar.backup")
_STATUS_KEY = "backup:manual:status"
_LOCK_ID = 7283910463
_pending: set[Flask] = set()
_pending_lock = Lock()


def _publish(state: str) -> None:
    setting = db.session.get(AppSetting, _STATUS_KEY)
    if setting is None:
        db.session.add(AppSetting(key=_STATUS_KEY, value=state))
    else:
        setting.value = state
    db.session.commit()


def status() -> str | None:
    setting = db.session.get(AppSetting, _STATUS_KEY)
    if setting is None or setting.value != "running":
        return setting.value if setting is not None else None
    with _pending_lock:
        if current_app._get_current_object() in _pending:  # type: ignore[attr-defined]
            return "running"
    with advisory_lock_scope(db, _LOCK_ID) as acquired:
        if not acquired:
            return "running"
        db.session.refresh(setting)
        return "failed" if setting.value == "running" else setting.value


def _run(app: Flask, ready: Event, started: list[bool]) -> None:
    from config.routes import run_backup

    try:
        with app.app_context(), advisory_lock_scope(db, _LOCK_ID) as acquired:
            if not acquired:
                return
            _publish("running")
            started.append(True)
            ready.set()
            try:
                run_backup(dump_timeout=None)
            except Exception:
                log.exception("Manual backup failed")
                db.session.rollback()
                _publish("failed")
            else:
                _publish("completed")
    except Exception:
        log.exception("Could not publish the manual backup status")
    finally:
        with _pending_lock:
            _pending.remove(app)
        ready.set()


def start(app: Flask) -> bool:
    """Start a job and briefly wait for its shared running marker."""
    with _pending_lock:
        if app in _pending:
            return False
        _pending.add(app)
    ready = Event()
    started: list[bool] = []
    try:
        Thread(
            target=_run, args=(app, ready, started), name="manual-backup", daemon=True
        ).start()
    except RuntimeError:
        with _pending_lock:
            _pending.remove(app)
        log.exception("Could not start the manual backup worker")
        return False
    return bool(started) if ready.wait(timeout=2) else True
