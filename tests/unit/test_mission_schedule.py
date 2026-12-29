"""When a mission's schedule fires, through the days the clock changes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from api.services.mission_schedule import MissionError, check_schedule, next_firing

PARIS = "Europe/Paris"
SPRING, AUTUMN = datetime(2026, 3, 29), datetime(2026, 10, 25)


def _local_firings(cron: str, day: datetime, timezone: str = PARIS) -> list[str]:
    """The local times (with their UTC offset) the schedule fires at on ``day``."""
    zone = ZoneInfo(timezone)
    now = day.replace(tzinfo=zone).timestamp() - 1
    end = (day + timedelta(days=1)).replace(tzinfo=zone).timestamp()
    fired = []
    while (now := next_firing(cron, timezone, now)) < end:
        fired.append(datetime.fromtimestamp(now, zone).strftime("%H:%M%z"))
    return fired


@pytest.mark.parametrize("cron, day, count", [
    ("0 * * * *", SPRING, 23),
    ("0 * * * *", AUTUMN, 25),
    ("*/5 * * * *", SPRING, 23 * 12),
    ("*/5 * * * *", AUTUMN, 25 * 12),
])  # fmt: skip
def test_a_schedule_of_every_hour_follows_real_time(cron: str, day: datetime, count: int) -> None:
    fired = _local_firings(cron, day)
    assert len(fired) == count == len(set(fired))


@pytest.mark.parametrize("cron, day, fired", [
    ("30 2 * * *", AUTUMN, ["02:30+0200"]),
    ("30 2 * * *", SPRING, ["03:30+0200"]),
    ("0 3 * * *", SPRING, ["03:00+0200"]),
    ("0 9 * * *", AUTUMN, ["09:00+0100"]),
    ("0 1,2,3 * * *", AUTUMN, ["01:00+0200", "02:00+0200", "03:00+0100"]),
])  # fmt: skip
def test_a_schedule_that_names_its_hours_fires_once_for_each(
    cron: str, day: datetime, fired: list[str]
) -> None:
    assert _local_firings(cron, day) == fired


def test_whether_a_schedule_is_accepted_does_not_depend_on_the_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:  # type: ignore[override]
            return moment

    monkeypatch.setattr("api.services.mission_schedule.datetime", Clock)
    start = datetime(2026, 10, 24, 22, 0, tzinfo=UTC)
    for minute in range(0, 60 * 12, 7):
        moment = start + timedelta(minutes=minute)
        check_schedule("0 * * * *", PARIS)
        check_schedule("30 2 * * *", PARIS)
        with pytest.raises(MissionError, match="5 minutes"):
            check_schedule("0,1 9 * * *", PARIS)
        with pytest.raises(MissionError, match="5 minutes"):
            check_schedule("0,58 23,0 * * *", PARIS)
        with pytest.raises(MissionError):
            check_schedule("0 9 30 2 *", PARIS)
