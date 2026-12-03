"""Convert elapsed time to the tenths of an hour stored in the logbook."""

from decimal import Decimal


def _round_tenths(numerator: int, denominator: int) -> float:
    tenths, remainder = divmod(abs(numerator), denominator)
    tenths += 2 * remainder >= denominator
    return (-tenths if numerator < 0 else tenths) / 10


def round_hours(hours: float | Decimal) -> float:
    """Round decimal hours to the nearest tenth, with ties away from zero."""
    numerator, denominator = Decimal(str(hours)).as_integer_ratio()
    return _round_tenths(numerator * 10, denominator)


def round_seconds(seconds: float | Decimal) -> float:
    """Round elapsed seconds directly so a half-tenth stays exact."""
    numerator, denominator = Decimal(str(seconds)).as_integer_ratio()
    return _round_tenths(numerator, denominator * 360)
