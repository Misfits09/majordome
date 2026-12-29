"""When a mission's schedule fires: five cron fields read in the mission's time zone.

The clock changes twice a year in most zones, and a schedule keeps its meaning through both. One
that runs every hour follows real time (the repeated hour has its own firings); one that names
its hours fires once per time it names: in the first of two repeated hours, and later by the
skipped hour for a time that does not exist that day.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter

MIN_INTERVAL_SECONDS = 300
MINUTES_PER_DAY = 24 * 60
# Further than any clock change: firings this close may come in another order than their local times.
CLOCK_CHANGE = timedelta(hours=3)


class MissionError(ValueError):
    """The mission is not acceptable as submitted; ``field`` names the part that is wrong
    (``triggers.0``), when one is."""

    def __init__(self, message: str, field: str = "") -> None:
        super().__init__(message)
        self.field = field


def _zone(timezone: str) -> ZoneInfo:
    try:
        return ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError, OSError) as err:
        raise MissionError(f"Unknown timezone '{timezone}'.") from err


def _times_of_day(cron: str) -> tuple[list[int], bool]:
    """(the minutes of a day the schedule names, whether it names every hour)."""
    if not croniter.is_valid(cron) or len(cron.split()) != 5:
        raise MissionError("The schedule must be a five-field cron expression, e.g. '0 9 * * 1-5'.")
    minutes, hours = croniter.expand(cron)[0][:2]
    of_hour = range(60) if "*" in minutes else sorted({int(m) for m in minutes})
    of_day = range(24) if "*" in hours else sorted({int(h) for h in hours})
    return [hour * 60 + minute for hour in of_day for minute in of_hour], len(of_day) == 24


def check_schedule(cron: str, timezone: str) -> None:
    """Refuse a schedule that cannot be read, never fires, or fires more often than every five
    minutes: an unattended agent on a one-minute loop is a cost incident, not a feature. The
    whole day is checked, so the answer does not depend on when it is asked."""
    _zone(timezone)
    times, _ = _times_of_day(cron)
    following = [*times[1:], times[0] + MINUTES_PER_DAY]
    closest = min(after - before for before, after in zip(times, following, strict=True))
    if closest * 60 < MIN_INTERVAL_SECONDS:
        raise MissionError("A mission may not run more often than every 5 minutes.")
    next_firing(cron, timezone, datetime.now().timestamp())


def next_firing(cron: str, timezone: str, after: float) -> int:
    """The first firing strictly after ``after`` (epoch seconds) of a schedule that can be read."""
    zone = _zone(timezone)
    _, every_hour = _times_of_day(cron)
    start = datetime.fromtimestamp(after, tz=zone).replace(tzinfo=None) - CLOCK_CHANGE
    found: tuple[datetime, float] | None = None
    for local in _local_times(cron, start):
        if found is not None and local > found[0] + CLOCK_CHANGE:
            break
        for instant in _instants(local, zone, every_hour):
            if instant > after and (found is None or instant < found[1]):
                found = (found[0] if found is not None else local, instant)
    if found is None:
        raise MissionError("The schedule never fires: its date does not exist.")
    return int(found[1])


def _local_times(cron: str, start: datetime) -> Iterator[datetime]:
    """The local times the schedule names, from ``start``; none for a date that never comes."""
    times = croniter(cron, start)
    while True:
        try:
            yield times.get_next(datetime)
        except ValueError:  # croniter found no such date in fifty years
            return


def _instants(local: datetime, zone: ZoneInfo, every_hour: bool) -> list[float]:
    """When a local time happens: once, unless the clock repeats or skips it."""
    if not every_hour:
        # The first of two; a skipped time reads as the same time after the gap.
        return [local.replace(tzinfo=zone).timestamp()]
    both = {local.replace(tzinfo=zone, fold=fold).timestamp() for fold in (0, 1)}
    return [t for t in both if datetime.fromtimestamp(t, zone).replace(tzinfo=None) == local]
