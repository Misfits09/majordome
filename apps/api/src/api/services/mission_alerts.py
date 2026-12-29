"""Why a mission run failed, and telling its owner.

A failed run keeps its error (``mission_runs.error``, ``error_kind``), read from the turn's own
record of its failure. Its owner hears of it in a Slack direct message when they linked Slack
(the cockpit's run list shows the error either way), once per cause:

* a harness credential its provider refused: once per credential, however many missions it pays
  for (five scheduled runs on one revoked token are one alert);
* any other failure: on the first failed run after one that did not fail, so a mission that keeps
  failing for the same reason does not alert at every run.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI

from api.services.harness.credentials import SUBSCRIPTION_KIND
from api.services.mission_records import RunStore
from api.services.model_credentials import StoredCredential, shared_credential_store
from api.services.slack_link import linked_slack_user
from api.turns.failure import FAILED_ANSWER_PREFIX
from specifications.interfaces.automation import Mission, MissionRun
from specifications.interfaces.harness import HARNESS_PROVIDERS, HARNESS_TITLES
from specifications.interfaces.session import SessionRecord
from specifications.interfaces.turn_marks import LAST_TURN_ERROR_KEY

logger = logging.getLogger(__name__)

NO_ANSWER = "The run ended without an answer."
# The kind of failure, and the run status, of a result that could not be delivered.
DELIVERY_FAILED = "delivery_failed"
_PROVIDER_TITLES = {provider: HARNESS_TITLES[kind] for kind, provider in HARNESS_PROVIDERS.items()}


@dataclass(frozen=True)
class RunFailure:
    """Why a run failed: the turn's error, its ``TurnErrorKind`` and, for a usage limit, when
    the limit resets."""

    error: str
    kind: str | None = None
    resets_at: int | None = None


def failure_of(record: SessionRecord | None, run: MissionRun, answer: str) -> RunFailure:
    """Why a run whose turn left no usable answer failed."""
    if not answer.startswith(FAILED_ANSWER_PREFIX):
        return RunFailure(NO_ANSWER)
    error = answer[len(FAILED_ANSWER_PREFIX) :].strip() or NO_ANSWER
    metadata = record.metadata if record is not None and isinstance(record.metadata, dict) else {}
    noted = metadata.get(LAST_TURN_ERROR_KEY)
    # An older run's failure is not this one's.
    if isinstance(noted, dict) and int(noted.get("at") or 0) >= run.started_at:
        resets_at = int(noted.get("resets_at") or 0) or None
        return RunFailure(error, str(noted.get("kind") or "") or None, resets_at)
    return RunFailure(error)


def owner_of(mission: Mission) -> str:
    """Who hears of a mission's failures: its owner, or whoever created a shared one."""
    return mission.user_id or mission.created_by or ""


async def _refused_credentials(app: FastAPI, org_id: str, user_id: str) -> list[StoredCredential]:
    store = shared_credential_store(getattr(app.state, "db_manager", None))
    return [
        c
        for c in await store.list(org_id, owner_user_id=user_id, owner_kind="member")
        if c.kind == SUBSCRIPTION_KIND and (c.health or {}).get("status") == "rejected"
    ]


async def _credential_alert(app: FastAPI, mission: Mission) -> str | None:
    """The alert for a refused subscription not alerted yet (marking it alerted), ``""`` when
    every refused one was, ``None`` when the run's principal has none refused."""
    refused = await _refused_credentials(app, mission.org_id, run_principal(mission))
    if not refused:
        return None
    fresh = [c for c in refused if not (c.health or {}).get("alerted_at")]
    if not fresh:
        return ""
    store = shared_credential_store(getattr(app.state, "db_manager", None))
    for credential in fresh:
        await store.set_harness_fields(
            mission.org_id,
            credential.id,
            health={**(credential.health or {}), "alerted_at": int(time.time())},
        )
    credential = fresh[0]
    title = _PROVIDER_TITLES.get(credential.provider, credential.provider)
    reason = str((credential.health or {}).get("error") or "refused")[:300]
    return (
        f":warning: *{mission.name}* failed: your {title} subscription "
        f"(`{credential.fingerprint}`) was refused ({reason}). Every run it pays for fails until "
        "you connect a new token in *Settings → Subscriptions & runners*."
    )


def run_principal(mission: Mission) -> str:
    """Whose credentials the mission's runs use."""
    return mission.run_as or mission.user_id or ""


async def _first_failure(
    app: FastAPI, mission: Mission, run: MissionRun, error_kind: str | None
) -> bool:
    """Whether the run before this one did not fail the same way."""
    runs = await RunStore(getattr(app.state, "db_manager", None)).of_mission(
        mission.org_id, mission.id, limit=10
    )
    earlier = [r for r in runs if r.id != run.id and r.started_at <= run.started_at]
    failed = DELIVERY_FAILED if error_kind == DELIVERY_FAILED else "failed"
    # Only a run whose deliveries are over says whether results get through; one that never
    # worked says nothing about whether the mission does.
    over: tuple[str, ...] = ("delivered", DELIVERY_FAILED)
    if error_kind != DELIVERY_FAILED:
        over = (*over, "completed", "failed", "cancelled")
    previous = next((r for r in earlier if r.status in over), None)
    return previous is None or previous.status != failed


async def alert_text(
    app: FastAPI, mission: Mission, run: MissionRun, error: str, error_kind: str | None
) -> str | None:
    """What the owner is told about this failed run, or ``None`` when they were already."""
    if error_kind == "harness_auth":
        credential = await _credential_alert(app, mission)
        if credential is not None:
            return credential or None
    if not await _first_failure(app, mission, run, error_kind):
        return None
    return f":warning: *{mission.name}* failed: {error[:500]}"


async def alert_owner(
    app: FastAPI, mission: Mission, run: MissionRun, error: str, error_kind: str | None
) -> bool:
    """Tell the mission's owner about a failed run, once per cause; whether a message went."""
    text = await alert_text(app, mission, run, error, error_kind)
    owner = owner_of(mission)
    if text is None or not owner:
        return False
    db_mgr = getattr(app.state, "db_manager", None)
    slack_user = await linked_slack_user(db_mgr, mission.org_id, owner)
    manager: Any = getattr(app.state, "slack_bot_manager", None)
    if not slack_user or manager is None:
        return False
    for assistant in manager.for_org(mission.org_id):
        if await assistant.post_member_alert(
            slack_user_id=slack_user, text=text, session_id=run.session_id
        ):
            return True
    logger.info("No Slack bot could alert %s about mission %s", owner, mission.id)
    return False
