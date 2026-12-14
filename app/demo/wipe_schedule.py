"""When the demo is reset next, from the cron line that resets it (#893).

The demo is reset by recreating its container, from a cron entry such as
``7 */3 * * * …/openhangar-launcher.sh refresh``. ``refresh.sh`` passes that
entry's schedule as ``OPENHANGAR_DEMO_WIPE_CRON``; the next reset of *this*
container is the first time the schedule matches after the container
started. That stays right across unrelated restarts, and once that time has
passed the container keeps reporting it until it is recreated, which is how
the pages see that the reset is done (the reported time changes).

Cron's own rules: ``*/5`` in the hour field is 0, 5, 10, 15, 20 every day,
so nothing drifts whatever the interval. Only the minute and hour fields
are used; the day fields must be ``*``. Times are UTC (the server's cron
should run on UTC).
"""

from __future__ import annotations

import logging
import os
import time
from datetime import UTC, datetime, timedelta

log = logging.getLogger(__name__)

CRON_ENV = "OPENHANGAR_DEMO_WIPE_CRON"
LEGACY_ENV = "OPENHANGAR_DEMO_NEXT_WIPE_UTC"
# A reset that hasn't happened this long after its time failed: count from
# now again instead of announcing it for ever.
OVERDUE = timedelta(minutes=30)

_PROCESS_START = datetime.now(UTC)


def _field(text: str, low: int, high: int) -> set[int] | None:
    values: set[int] = set()
    for part in text.split(","):
        base, _sep, step_text = part.partition("/")
        if step_text and not step_text.isdigit():
            return None
        step = int(step_text) if step_text else 1
        if step < 1:
            return None
        if base == "*":
            start, end = low, high
        elif "-" in base:
            first, _dash, last = base.partition("-")
            if not (first.isdigit() and last.isdigit()):
                return None
            start, end = int(first), int(last)
        elif base.isdigit():
            start = int(base)
            end = high if step_text else start
        else:
            return None
        if not low <= start <= end <= high:
            return None
        values.update(range(start, end + 1, step))
    return values


def parse(line: str) -> tuple[set[int], set[int]] | None:
    """The minutes and hours a cron schedule runs at, or None if it isn't one
    this can follow."""
    fields = line.split()
    if len(fields) != 5 or fields[2:] != ["*", "*", "*"]:
        return None
    minutes = _field(fields[0], 0, 59)
    hours = _field(fields[1], 0, 23)
    if not minutes or not hours:
        return None
    return minutes, hours


def first_after(schedule: tuple[set[int], set[int]], moment: datetime) -> datetime:
    """The first time the schedule matches strictly after ``moment``."""
    minutes, hours = schedule
    day = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    # Every schedule matches at least once a day: today or tomorrow has it.
    return min(
        at
        for offset in (0, 1)
        for hour in hours
        for minute in minutes
        if (at := day + timedelta(days=offset, hours=hour, minutes=minute)) > moment
    )


def container_started() -> datetime:
    """When the container started: its first process's start time, else this
    process's (outside a container, or without /proc)."""
    try:
        with open("/proc/1/stat") as stat:
            ticks = int(stat.read().rsplit(")", 1)[1].split()[19])
        with open("/proc/uptime") as uptime:
            up = float(uptime.read().split()[0])
        boot = time.time() - up
        return datetime.fromtimestamp(boot + ticks / os.sysconf("SC_CLK_TCK"), UTC)
    except (OSError, ValueError, IndexError):
        return _PROCESS_START


def next_wipe(line: str, started: datetime, now: datetime) -> datetime | None:
    schedule = parse(line)
    if schedule is None:
        log.warning("%s is not a schedule this can follow: %r", CRON_ENV, line)
        return None
    due = first_after(schedule, started)
    if due < now - OVERDUE:
        due = first_after(schedule, now)
    return due


def next_wipe_utc(now: datetime | None = None) -> str | None:
    """The next reset as ISO-8601 UTC, for the banner; None when unknown."""
    line = os.environ.get(CRON_ENV, "").strip()
    if not line:
        return os.environ.get(LEGACY_ENV) or None
    due = next_wipe(line, container_started(), now or datetime.now(UTC))
    return due.strftime("%Y-%m-%dT%H:%M:%SZ") if due else None
