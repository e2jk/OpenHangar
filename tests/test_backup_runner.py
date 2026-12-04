"""Manual backups publish progress while running outside the request."""

from collections.abc import Iterator
from contextlib import contextmanager
from threading import Event, Thread
from typing import Any

from flask import Flask
from models import AppSetting, db
from services import backup_runner


def test_start_does_not_wait_for_database_dump(app: Flask, monkeypatch: Any) -> None:
    entered, release = Event(), Event()
    workers: list[Thread] = []

    def capture(**kwargs: Any) -> Thread:
        worker = Thread(**kwargs)
        workers.append(worker)
        return worker

    def backup(*, dump_timeout: float | None) -> None:
        assert dump_timeout is None
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(backup_runner, "Thread", capture)
    monkeypatch.setattr("config.routes.run_backup", backup)
    try:
        assert backup_runner.start(app)
        assert entered.wait(5)
        with app.app_context():
            assert backup_runner.status() == "running"
        assert not backup_runner.start(app)
    finally:
        release.set()
        for worker in workers:
            worker.join(5)
    with app.app_context():
        assert backup_runner.status() == "completed"


def test_orphaned_manual_job_is_reported_failed(app: Flask, monkeypatch: Any) -> None:
    @contextmanager
    def held(db: Any, key: int) -> Iterator[bool]:
        yield False

    with app.app_context():
        db.session.add(AppSetting(key=backup_runner._STATUS_KEY, value="running"))
        db.session.commit()
        assert backup_runner.status() == "failed"
        monkeypatch.setattr(backup_runner, "advisory_lock_scope", held)
        assert backup_runner.status() == "running"
        assert not backup_runner.start(app)


def test_cannot_start_worker(app: Flask, monkeypatch: Any) -> None:
    def refused(**kwargs: Any) -> Thread:
        raise RuntimeError("thread creation failed")

    monkeypatch.setattr(backup_runner, "Thread", refused)
    assert not backup_runner.start(app)
    assert app not in backup_runner._pending


def test_manual_worker_reports_publication_error(app: Flask, monkeypatch: Any) -> None:
    def fail(state: str) -> None:
        raise RuntimeError("database not writable")

    monkeypatch.setattr(backup_runner, "_publish", fail)
    assert not backup_runner.start(app)
