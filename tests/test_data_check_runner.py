"""Tenant-scoped background scheduling and atomic publication for data checks."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from flask import Flask
from models import AppSetting, db  # pyright: ignore[reportMissingImports]
from services import data_check_runner  # pyright: ignore[reportMissingImports]


def test_start_runs_once_in_an_app_context(
    app: Flask, monkeypatch: pytest.MonkeyPatch
) -> None:
    pending: list[Callable[[], None]] = []
    calls: list[tuple[int, bool]] = []

    class DeferredThread:
        def __init__(
            self, *, target: Callable[..., None], args: tuple[Any, ...], **kwargs: Any
        ) -> None:
            assert kwargs["daemon"]
            self.target = target
            self.args = args

        def start(self) -> None:
            pending.append(lambda: self.target(*self.args))

    def refresh(tenant_id: int, *, force: bool) -> int:
        assert data_check_runner.status(tenant_id) == "running"
        calls.append((tenant_id, force))
        return 0

    monkeypatch.setattr(data_check_runner.threading, "Thread", DeferredThread)
    monkeypatch.setitem(app.config, "DATA_CHECKS_IN_BACKGROUND", True)
    monkeypatch.setattr(data_check_runner, "refresh_open_count", refresh)
    with app.app_context():
        assert data_check_runner.status(1) is None
        assert data_check_runner.start(app, 1, force=True)
        assert data_check_runner.status(1) == "running"
        assert not data_check_runner.start(app, 1)
        assert not data_check_runner.run(1)
        assert data_check_runner.start(app, 2)
        assert len(pending) == 2

    for worker in pending:
        worker()

    assert calls == [(1, True), (2, False)]
    with app.app_context():
        assert data_check_runner.status(1) == "completed"
        assert data_check_runner.status(2) == "completed"


def test_run_rolls_back_partial_results_and_can_retry(
    app: Flask, monkeypatch: pytest.MonkeyPatch
) -> None:
    def bad_refresh(tenant_id: int, *, force: bool) -> int:
        db.session.add(AppSetting(key="data_checks:open:1", value="5"))
        raise RuntimeError("failed before checking all aircraft")

    monkeypatch.setattr(data_check_runner, "refresh_open_count", bad_refresh)
    with app.app_context():
        assert not data_check_runner.run(1)
        assert data_check_runner.status(1) == "failed"
        assert db.session.get(AppSetting, "data_checks:open:1") is None
        monkeypatch.undo()
        assert data_check_runner.run(1)
        assert data_check_runner.status(1) == "completed"
        assert db.session.get(AppSetting, "data_checks:open:1").value == "0"


def test_cross_worker_status_and_restart(
    app: Flask, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_is_held = True

    @contextmanager
    def lock_scope(_db: Any, lock_id: int) -> Iterator[bool]:
        assert lock_id == data_check_runner._LOCK_NAMESPACE + 1
        yield not lock_is_held

    monkeypatch.setattr(data_check_runner, "advisory_lock_scope", lock_scope)
    with app.app_context():
        db.session.add(
            AppSetting(key=f"{data_check_runner._STATUS_PREFIX}1", value="running")
        )
        db.session.commit()
        assert data_check_runner.status(1) == "running"
        assert not data_check_runner.run(1)
        lock_is_held = False
        assert data_check_runner.status(1) == "failed"
        assert data_check_runner.run(1)
        assert data_check_runner.status(1) == "completed"


def test_return_completed_when_run_finishes_during_status_probe(
    app: Flask, monkeypatch: pytest.MonkeyPatch
) -> None:
    @contextmanager
    def lock_scope(_db: Any, lock_id: int) -> Iterator[bool]:
        with db.engine.begin() as conn:
            conn.execute(
                AppSetting.__table__.update()
                .where(AppSetting.key == f"{data_check_runner._STATUS_PREFIX}1")
                .values(value="completed")
            )
        yield True

    monkeypatch.setattr(data_check_runner, "advisory_lock_scope", lock_scope)
    with app.app_context():
        db.session.add(
            AppSetting(key=f"{data_check_runner._STATUS_PREFIX}1", value="running")
        )
        db.session.commit()
        assert data_check_runner.status(1) == "completed"


def test_lock_error_releases_local_slot(
    app: Flask, monkeypatch: pytest.MonkeyPatch
) -> None:
    def bad_lock_scope(_db: Any, lock_id: int) -> None:
        raise RuntimeError("could not connect")

    with app.app_context():
        with monkeypatch.context() as patch:
            patch.setattr(data_check_runner, "advisory_lock_scope", bad_lock_scope)
            assert not data_check_runner.run(1)
        assert data_check_runner.run(1)


def test_thread_start_failure_releases_local_slot(
    app: Flask, monkeypatch: pytest.MonkeyPatch
) -> None:
    class UnavailableThread:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("cannot start a new thread")

    with app.app_context():
        with monkeypatch.context() as patch:
            patch.setattr(data_check_runner.threading, "Thread", UnavailableThread)
            patch.setitem(app.config, "DATA_CHECKS_IN_BACKGROUND", True)
            assert not data_check_runner.start(app, 1)
        assert data_check_runner.run(1)


def test_runs_in_the_request_when_testing(
    app: Flask, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not in a thread of its own while testing: it would share the tests'
    one database connection with the next request."""
    calls: list[int] = []

    def refresh(tenant_id: int, *, force: bool) -> int:
        calls.append(tenant_id)
        return 0

    def no_thread(**_kwargs: Any) -> None:
        raise AssertionError("no thread while testing")

    monkeypatch.setattr(data_check_runner, "refresh_open_count", refresh)
    monkeypatch.setattr(data_check_runner.threading, "Thread", no_thread)
    with app.app_context():
        assert data_check_runner.start(app, 3)
        assert calls == [3]
        assert data_check_runner.status(3) == "completed"
