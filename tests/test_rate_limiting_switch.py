"""RATELIMIT_ENABLED switches every request limit, the general one included."""

import pytest  # pyright: ignore[reportMissingImports]
from extensions import limiter  # pyright: ignore[reportMissingImports]

_GENERAL_LIMIT = 200  # per minute, extensions.py


@pytest.fixture(autouse=True)
def fresh_counters():
    limiter.reset()
    yield
    limiter.reset()


def _statuses(client, count):
    return {client.get("/setup?step=nope").status_code for _ in range(count)}


def test_off_means_no_general_limit(client):
    assert 429 not in _statuses(client, _GENERAL_LIMIT + 1)


def test_on_applies_the_general_limit(app, client, monkeypatch):
    monkeypatch.setitem(app.config, "RATELIMIT_ENABLED", True)
    assert 429 not in _statuses(client, _GENERAL_LIMIT)
    assert _statuses(client, 1) == {429}
