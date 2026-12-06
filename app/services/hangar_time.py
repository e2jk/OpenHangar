"""The hangar's civil time and conversions at UTC storage boundaries."""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import current_app, g, has_app_context

TIME_ZONE_SETTING = "hangar_time_zone"


def hangar_zone() -> ZoneInfo:
    if not has_app_context() or "sqlalchemy" not in current_app.extensions:
        return ZoneInfo("UTC")
    zone: ZoneInfo | None = g.get("hangar_zone")
    if zone is None:
        from models import AppSetting, db

        setting = db.session.get(AppSetting, TIME_ZONE_SETTING)
        try:
            zone = ZoneInfo(setting.value if setting and setting.value else "UTC")
        except (ValueError, ZoneInfoNotFoundError):
            zone = ZoneInfo("UTC")
        g.hangar_zone = zone
    return zone


def hangar_today() -> date:
    return datetime.now(hangar_zone()).date()


def hangar_local(value: datetime) -> datetime:
    # SQLite drops the UTC offset when it returns stored timestamps.
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(hangar_zone())


def booking_time(raw: str, existing: datetime | None = None) -> datetime | None:
    """Parse local wall time, rejecting DST gaps and newly ambiguous times."""
    try:
        local = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if local.tzinfo is not None or "T" not in raw:
        return None
    zone = hangar_zone()
    try:
        first = local.replace(tzinfo=zone).astimezone(UTC)
        second = local.replace(tzinfo=zone, fold=1).astimezone(UTC)
    except OverflowError:
        return None
    if first == second:
        return first
    # Retain the stored instant when an old booking in a repeated hour is edited.
    if (
        existing is not None
        and hangar_local(existing).strftime("%Y-%m-%dT%H:%M") == raw
    ):
        return hangar_local(existing).astimezone(UTC)
    return None
