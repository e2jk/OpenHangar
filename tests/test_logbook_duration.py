"""The conversion used for durations saved to the logbook."""

import pytest
from services.logbook_duration import round_hours, round_seconds


@pytest.mark.parametrize(
    ("seconds", "hours"),
    [(4499.999, 1.2), (4500, 1.3), (6300, 1.8), (0, 0.0), (-4500, -1.3)],
)
def test_round_elapsed_seconds(seconds: float, hours: float) -> None:
    assert round_seconds(seconds) == hours


@pytest.mark.parametrize(
    ("raw", "rounded"),
    [(1.249999, 1.2), (1.25, 1.3), (1.75, 1.8), (999.95, 1000.0), (1e100, 1e100)],
)
def test_round_decimal_hours(raw: float, rounded: float) -> None:
    assert round_hours(raw) == rounded
