"""Run the demo seed's wipe-and-reseed on PostgreSQL as well: its foreign
keys (passports, airfield identities used as aircraft home airfields) are
enforced there, unlike in the default SQLite test database."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from flask import Flask

from tests.postgres_schema import postgres_app
from tests.test_demo_seed import TestDemoSeedEndToEnd

__all__ = ["TestDemoSeedEndToEnd"]


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Flask]:
    yield from postgres_app(monkeypatch, tmp_path)


def test_concurrent_visitors_cannot_exceed_last_demo_slot(app, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta
    from threading import Barrier

    from demo_seed import reserve_slot, seed
    from models import DemoSlot

    monkeypatch.setenv("OPENHANGAR_ENV", "demo")
    monkeypatch.setenv("OPENHANGAR_DEMO_SLOT_COUNT", "1")
    monkeypatch.setenv("OPENHANGAR_DEMO_MAX_SLOTS", "2")
    window = timedelta(minutes=30)
    barrier = Barrier(2)
    with app.app_context():
        seed()
        first, _ = reserve_slot(window)
        assert first.id == 1

    def visit():
        with app.app_context():
            barrier.wait(timeout=10)
            slot, pool_exists = reserve_slot(window)
            assert pool_exists
            return slot.id if slot else None

    with ThreadPoolExecutor(max_workers=2) as visitors:
        results = [visitors.submit(visit) for _ in range(2)]
        assert {visit.result(timeout=30) for visit in results} == {2, None}
    with app.app_context():
        assert DemoSlot.query.count() == 2
