"""Old model calls summed up per day.

Past ``governance.usage_detail_months`` the calls of a day become one row for each turn, person,
agent, key and model of that day (``daily_calls`` says how many calls it stands for). Whatever the
ledger answers stays the same: the totals, who and what they are split by, and what each turn of
an old session cost. What is lost is the time and the purpose of each call; those that carry no
turn count for the first turn of their day.
"""

from __future__ import annotations

import calendar
from datetime import UTC, datetime

from sqlalchemy import text

from api.db.session import DatabaseSessionManager

DAY_SECONDS = 86_400
ROLLUP_BATCH = 5_000

# One statement, so a call is never counted twice nor lost: what a replica deletes is what it sums
# up, and a second one finds those rows gone. The calls of a turn are taken together (ORDER BY).
#
# ``part`` splits a sum that would not fit the integer columns. ``created_at`` is the first call's:
# it stays within the turn, the day and the month the calls were made in.
_ROLL_UP = text(
    """
    WITH detail AS (
        DELETE FROM usage_events WHERE id IN (
            SELECT id FROM usage_events
             WHERE org_id = :org AND daily_calls IS NULL
               AND created_at >= :day AND created_at < :day_end
             ORDER BY session_id, turn_id, id LIMIT :batch)
        RETURNING *
    ), parted AS (
        SELECT *, div(sum(prompt_tokens::bigint + completion_tokens + cache_read_tokens
                          + cache_creation_tokens) OVER (
                   PARTITION BY user_id, requester_user_id, agent_id, credential_id, session_id,
                                turn_id, model, key_source
                   ORDER BY created_at, id), 1000000000) AS part
          FROM detail
    ), summed AS (
        INSERT INTO usage_events (
            id, org_id, user_id, requester_user_id, agent_id, credential_id, session_id, turn_id,
            model, key_source, prompt_tokens, completion_tokens, cache_read_tokens,
            cache_creation_tokens, cost_usd, estimated, created_at, daily_calls)
        SELECT 'day_' || replace(gen_random_uuid()::text, '-', ''), org_id, user_id,
               requester_user_id, agent_id, credential_id, session_id, turn_id, model, key_source,
               sum(prompt_tokens), sum(completion_tokens), sum(cache_read_tokens),
               sum(cache_creation_tokens), sum(cost_usd), bool_or(estimated), min(created_at),
               count(*)
          FROM parted
         GROUP BY org_id, user_id, requester_user_id, agent_id, credential_id, session_id,
                  turn_id, model, key_source, part
    )
    SELECT count(*) FROM detail
    """
)
_OLDEST = text(
    "SELECT min(created_at) FROM usage_events "
    "WHERE org_id = :org AND daily_calls IS NULL AND created_at < :before"
)


def detail_cutoff(months: int, now: float) -> int | None:
    """The start of the day ``months`` calendar months before ``now`` (UTC); ``None`` for 0."""
    if months <= 0:
        return None
    today = datetime.fromtimestamp(now, tz=UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    year, month = divmod(today.year * 12 + today.month - 1 - months, 12)
    last_day = calendar.monthrange(year, month + 1)[1]
    return int(today.replace(year=year, month=month + 1, day=min(today.day, last_day)).timestamp())


async def roll_up_usage(
    manager: DatabaseSessionManager, org_id: str, before: int, batch: int = ROLLUP_BATCH
) -> int:
    """Sum up the organization's calls made before ``before``; how many calls that was."""
    rolled = 0
    while True:
        async with manager.session(tenant_org_id=org_id) as session:
            oldest = await session.scalar(_OLDEST, {"org": org_id, "before": before})
            if oldest is None:
                return rolled
            day = int(oldest) - int(oldest) % DAY_SECONDS
            rolled += int(
                await session.scalar(
                    _ROLL_UP,
                    {
                        "org": org_id,
                        "day": day,
                        "day_end": min(day + DAY_SECONDS, before),
                        "batch": batch,
                    },
                )
                or 0
            )
