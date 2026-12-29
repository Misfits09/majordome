"""From a parsed event to mission runs: which organization it belongs to, which missions take it,
and whether this delivery was already handled.

Forge webhooks carry no Majordome identity: the organization is the one that mapped the installation
the event came through (only an unmapped installation falls back to ``MAJORDOME_WEBHOOK_ORG_ID``).
Every enabled mission with a trigger that takes the event starts a run, each claimed once per
delivery id and once per signed body in ``webhook_deliveries`` (unique per organization, source and delivery), so several
replicas receiving the same delivery start each run once. A claim is settled once its run has
started or waits: one whose start failed may be taken again, by the forge's redelivery, under the
same run id. An organization with no team or organization mission switched on for a forge's events
keeps the deployment's built-in one (``built_in_missions``), run as the event's author.
"""

from __future__ import annotations

import hashlib
import logging
import os
import time
import uuid
from dataclasses import replace
from typing import Any

from fastapi import FastAPI
from sqlalchemy import delete, update
from sqlalchemy.dialects.postgresql import insert

from api.db.models import WebhookDeliveryModel
from api.services.built_in_missions import built_in_mission, ensure_built_in, is_built_in
from api.services.git_credentials import author_may_develop
from api.services.github_installations import installation_org
from api.services.mission_delays import start_or_delay
from api.services.mission_delivery import mission_store
from api.services.mission_runs import RunOutcome
from specifications.interfaces.automation import (
    OWN_SOURCES,
    Mission,
    TriggerEvent,
    event_for,
)

logger = logging.getLogger(__name__)

_FORGE_PREFIX = {
    "github": "gh",
    "gitlab": "gl",
    "bitbucket": "bb",
    "jira": "jira",
    "linear": "linear",
}
# Deliveries are remembered this long: the forges retry a delivery for minutes, not days.
DELIVERY_RETENTION_SECONDS = 24 * 3600
# The delivery id under which ``chat_listening`` keeps when a platform was first listened to.
FIRST_LISTENED = "first-listened"
# A delivery still marked as starting after this long: its server stopped before its run started.
STALE_START_SECONDS = 600
# Without a database (development and tests): the claimed deliveries, when and whether started.
_claimed: dict[tuple[str, str, str], tuple[float, str]] = {}


def default_webhook_org() -> str:
    """The organization of a delivery that names none."""
    return os.getenv("MAJORDOME_WEBHOOK_ORG_ID") or "default_org"


async def webhook_identity(
    app: FastAPI, sender_login: str, installation_id: int | None, forge: str = "github"
) -> tuple[str, str]:
    """The organization an event belongs to, and the member made for its author."""
    db_mgr = getattr(app.state, "db_manager", None)
    mapped = (
        await installation_org(db_mgr, installation_id) if installation_id is not None else None
    )
    org_id: str = mapped or default_webhook_org()
    safe_login = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in sender_login)
    return org_id, f"{_FORGE_PREFIX.get(forge, forge)}_{safe_login}"


async def missions_for(app: FastAPI, org_id: str, event: TriggerEvent) -> list[Mission]:
    """The organization's enabled missions that take ``event`` (the built-in one when it has none
    of its own on forge events)."""
    store = mission_store(app)
    stored = await store.all_for(org_id)
    configured = [m for m in stored if not is_built_in(m)]
    # An author the payload says nothing about is asked for only once a mission would take it.
    wanted = replace(event, trusted=True) if event.unverified_author else event
    taking = _taking(configured, wanted)
    forge = event.source.split("_", 1)[0]
    if any(_replaces_built_in(m, forge) for m in configured):
        return taking
    # Stored, its own triggers decide: an administrator may have changed them.
    if len(stored) == len(configured) and not _taking([built_in_mission(org_id)], wanted):
        return taking
    return taking + _taking([await ensure_built_in(store, org_id)], wanted)


def _replaces_built_in(mission: Mission, forge: str) -> bool:
    """Whether the organization has its own answer to this forge's events: a team's or the
    organization's mission that is on. One member's, or one switched off, takes nothing away
    from everybody else."""
    return (
        mission.enabled
        and mission.scope != "user"
        and any(
            t.source not in OWN_SOURCES and t.source.split("_", 1)[0] == forge
            for t in mission.triggers
        )
    )


def _taking(missions: list[Mission], event: TriggerEvent) -> list[Mission]:
    return [m for m in missions if m.enabled and event_for(m, event) is not None]


async def _confirmed_by_the_forge(
    app: FastAPI, org_id: str, event: TriggerEvent, missions: list[Mission]
) -> list[Mission]:
    """The missions whose own access confirms that the event's author may write to the
    repository; the forge not answering is a refusal."""
    taking = []
    for mission in missions:
        member = mission.user_id if mission.scope == "user" else mission.run_as
        if await author_may_develop(
            getattr(app.state, "db_manager", None),
            getattr(app.state, "git_engine", None),
            event.unverified_author,
            event.repository,
            event.source.split("_", 1)[0],
            member or "",
            org_id,
        ):
            taking.append(mission)
    return taking


async def receive_trigger_event(
    app: FastAPI, event: TriggerEvent, org_id: str | None = None
) -> RunOutcome:
    """Start (or wake) the run of every mission that takes the event, once per delivery; the
    first run's outcome is reported to the forge."""
    forge = event.source.split("_", 1)[0]
    mapped_org, author = await webhook_identity(app, event.actor, event.installation_id, forge)
    org_id = org_id or mapped_org
    missions = await missions_for(app, org_id, event)
    if missions and event.unverified_author:
        missions = await _confirmed_by_the_forge(app, org_id, event, missions)
        event = replace(event, trusted=True, unverified_author="")
    if not missions:
        return RunOutcome("ignored", reason="No mission of the organization takes this event")
    outcomes: list[RunOutcome] = []
    failure: Exception | None = None
    for mission in missions:
        try:
            outcomes.append(await _start_for(app, mission, event, org_id, forge, author))
        except Exception as err:  # the other missions still take the event
            logger.exception("Mission %s could not take an event", mission.id)
            failure = err
    if failure is not None:
        # Nothing was kept for that mission: the forge's redelivery starts it, and only it.
        raise failure
    return next(
        (o for o in outcomes if o.status in ("created", "resumed", "scheduled", "queued")),
        outcomes[0],
    )


async def _start_for(
    app: FastAPI, mission: Mission, event: TriggerEvent, org_id: str, forge: str, author: str
) -> RunOutcome:
    """The run one mission starts of the event, once per delivery id and once per signed body."""
    db_mgr = getattr(app.state, "db_manager", None)
    claims = await _claim_both(db_mgr, org_id, forge, mission.id, event)
    if claims is None:
        return RunOutcome("duplicate", mission_id=mission.id)
    # The same delivery is the same run: one taken again after its server stopped finds it.
    digest = hashlib.sha256(f"{org_id}:{forge}:{''.join(claims[:1])}".encode()).hexdigest()
    run_id = f"run_{digest[:24]}" if claims else ""
    taken = event_for(mission, event) or event
    kept = False
    try:
        outcome = await start_or_delay(
            app, mission, taken, fallback_owner=author, run_id=run_id, retry="platform"
        )
        kept = not outcome.refused
        return outcome
    finally:
        for claim in claims:
            await settle_delivery(db_mgr, org_id, forge, claim, kept)


async def _claim_both(
    db_mgr: Any, org_id: str, forge: str, mission_id: str, event: TriggerEvent
) -> list[str] | None:
    """What the mission holds the event by (its delivery id, the digest of its signed body), or
    ``None`` when either was taken: a copy sent under another id is the same event."""
    wanted = [
        f"{mission_id}:{event.delivery_id}" if event.delivery_id else "",
        f"{mission_id}:body:{event.body_digest}" if event.body_digest else "",
    ]
    held: list[str] = []
    for claim in filter(None, wanted):
        if not await claim_delivery(db_mgr, org_id, forge, claim, starting=True):
            for mine in held:
                await settle_delivery(db_mgr, org_id, forge, mine, False)
            return None
        held.append(claim)
    return held


async def claim_delivery(
    db_mgr: Any, org_id: str, source: str, delivery_id: str, *, starting: bool = False
) -> bool:
    """Whether this replica is the first to handle the delivery (a delivery without an id is
    always handled: the source gave nothing to recognise it by). ``starting``: the claim holds
    once ``settle_delivery`` says that what it is for has started."""
    if not delivery_id:
        return True
    state, now = "starting" if starting else "started", time.time()
    if db_mgr is None or getattr(db_mgr, "session_factory", None) is None:
        key = (org_id, source, delivery_id)
        for stale in [
            k for k, (at, _) in _claimed.items() if now - at > DELIVERY_RETENTION_SECONDS
        ]:
            _claimed.pop(stale, None)
        at, held = _claimed.get(key, (0.0, "starting"))
        if held == "started" or now - at < STALE_START_SECONDS:
            return False
        _claimed[key] = (now, state)
        return True
    row = WebhookDeliveryModel
    claim = insert(row).values(
        id=f"dlv_{uuid.uuid4().hex[:16]}",
        org_id=org_id,
        source=source,
        delivery_id=delivery_id[:128],
        state=state,
        created_at=int(now),
    )
    claim = claim.on_conflict_do_update(
        constraint="uq_webhook_deliveries",
        set_={"state": state, "created_at": int(now)},
        where=(row.state == "starting") & (row.created_at < int(now) - STALE_START_SECONDS),
    )
    async with db_mgr.session(tenant_org_id=org_id) as session:
        return (await session.execute(claim.returning(row.id))).first() is not None


async def settle_delivery(
    db_mgr: Any, org_id: str, source: str, delivery_id: str, started: bool
) -> None:
    """Keep the claim of a delivery whose run started, or give it back: the same one, sent again,
    is then handled. Never raises: a claim left as starting lapses, and the run it may have
    started is found by its id."""
    if not delivery_id:
        return
    if db_mgr is None or getattr(db_mgr, "session_factory", None) is None:
        key = (org_id, source, delivery_id)
        if started:
            _claimed[key] = (time.time(), "started")
        else:
            _claimed.pop(key, None)
        return
    row = WebhookDeliveryModel
    mine = (
        row.org_id == org_id,
        row.source == source,
        row.delivery_id == delivery_id[:128],
        row.state == "starting",
    )
    change = (
        update(row).where(*mine).values(state="started") if started else (delete(row).where(*mine))
    )
    try:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            await session.execute(change)
    except Exception:
        logger.exception("The claim of a %s delivery could not be settled", source)


async def forget_old_deliveries(admin_db: Any) -> int:
    """Retention: deliveries older than a day are not redelivered any more. Every
    organization's, on the schema-owner connection. When a chat platform was first listened to
    (``FIRST_LISTENED``) is no delivery, and stays."""
    if admin_db is None:
        return 0
    cutoff = int(time.time()) - DELIVERY_RETENTION_SECONDS
    async with admin_db.session() as session:
        result = await session.execute(
            delete(WebhookDeliveryModel).where(
                WebhookDeliveryModel.created_at < cutoff,
                WebhookDeliveryModel.delivery_id != FIRST_LISTENED,
            )
        )
        return int(getattr(result, "rowcount", 0) or 0)


def reset_memory() -> None:
    _claimed.clear()
