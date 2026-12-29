"""A mission's result: the ``deliver`` tool that takes it, and the platform that publishes it.

The agent never posts a mission's result itself. It calls ``deliver`` with an ``output`` that
must follow the run's schema (``delivery_schema``: one part per delivery), checked here with
JSON Schema; a refusal says why and the agent calls again. The output is kept in the session's
metadata. When the turn ends, ``complete_run`` queues one ``mission_deliveries`` row per
delivery the run handed a result for, before any attempt (a delivery is never made from the
run's final answer: without its ``deliver`` part it fails, or is skipped when optional), then
each row is posted (Slack, a signed webhook, a GitHub review, comment or check run, with the
organization's App) and retried with backoff by any replica until it lands or runs out of
attempts. A ``github_check`` is the exception to "nothing without ``deliver``": it fails closed,
so a run without a verdict, or one that failed, still queues its check, as ``failure``
(``mission_checks``). So the agent of a review mission can run read-only, and the platform still
posts the review. An optional delivery the run gave nothing for is ``skipped``, not failed. A
``pull_request`` delivery is the agent's own ``git_open_pr`` (recorded on the session when it
succeeds): it is ``delivered`` when the run opened one, and nothing is sent afterwards.
"""

from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import posixpath
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any

import jsonschema
from agent_core.context import current_execution_ctx
from agent_core.tools import forge, github_prs
from agent_core.tools.safe_http import safe_post
from config_engine.crypto import CredentialCipher
from fastapi import FastAPI
from git_engine.engine import pick_installation
from sandbox_driver.blobs import read_bytes
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert

from api.db.models import MissionDeliveryModel
from api.db.session import current_tenant_org_id
from api.services.fair_share import fair_share_of
from api.services.forge_access import mission_forge_access
from api.services.git_credentials import app_may_act_on
from api.services.git_gateway_env import github_api_url_of
from api.services.github_installations import installations_for_org
from api.services.live.records import LiveCallStore, LiveRunStore
from api.services.live.wake import wake_of
from api.services.mission_alerts import DELIVERY_FAILED, RunFailure, alert_owner, failure_of
from api.services.mission_checks import (
    CHECK_KEY,
    IN_PROGRESS_SUMMARY,
    IN_PROGRESS_TITLE,
    checks_commit,
    details_url,
    may_report_check,
    no_verdict,
    of_another_run,
    verdict,
)
from api.services.mission_delayed import postpone_run, retry_id_of
from api.services.mission_outcomes import outcome_of, reconcile, status_of
from api.services.mission_records import (
    MISSION_TOOLSET,
    REVIEWED_SHA_KEY,
    RUN_ID_KEY,
    SCHEMA_KEY,
    START_FAILED,
    STARTING_KEY,
    RunStore,
    drop_output,
    keep_output,
    output_of,
    pull_requests_of,
)
from api.services.missions import MissionStore
from api.services.outbound_webhooks import next_attempt_delay, sign
from api.services.run_credentials import RunCredentialStore
from api.services.settings import effective_settings
from api.turns.attention import LAST_TURN_STATUS_KEY
from api.turns.failure import FAILED_ANSWER_PREFIX
from specifications.interfaces.agent import GithubAccess
from specifications.interfaces.automation import (
    DEFAULT_CHECK_NAME,
    LIVE_SOURCE,
    Delivery,
    DeliveryKind,
    Mission,
    MissionRun,
    MissionRunStatus,
    TriggerEvent,
    check_delivery,
    check_name_of,
    confines_posts,
    forge_of_source,
)
from specifications.interfaces.llm import ToolDefinition
from specifications.interfaces.session import RESTRICTED_KEY, SessionRecord, restriction_of

logger = logging.getLogger(__name__)

MAX_OUTPUT_CHARS = 60_000
MAX_ATTEMPTS = 6
SEND_TIMEOUT_SECONDS = 15
STOPPED_REASON = "The run's turn was stopped before it had a result."
COST_LIMIT_REASON = "The run reached the turn's cost limit before it had a result."
_cipher = CredentialCipher()
_memory: dict[str, dict[str, Any]] = {}

DELIVER_TOOL = ToolDefinition(
    name="deliver",
    description=(
        "Hand this mission's result to the platform, which publishes it after the run (to the "
        "chat, webhook, pull request review or comment the mission names). Call it once you "
        "have the result, with `output` following the JSON Schema in the mission's request; a "
        "result that does not fit is refused with the reason, so fix it and call again."
    ),
    parameters_json_schema={
        "type": "object",
        "properties": {
            "output": {"type": "object", "description": "The result, per the mission's schema."}
        },
        "required": ["output"],
    },
)


def reset_memory() -> None:
    _memory.clear()


# -- the deliver tool ------------------------------------------------------------------------


def register_deliver_tool(app: FastAPI, registry: Any) -> None:
    """Offer ``deliver`` to the turns of mission runs with something to deliver (its toolset)."""

    async def deliver(output: dict[str, Any]) -> str:
        ctx = current_execution_ctx.get()
        if ctx is None or not ctx.session_id:
            return "Error: `deliver` belongs to a mission run, and this call has none."
        return await accept_output(app, ctx.tenant_org_id, ctx.session_id, output)

    registry.register_dynamic_tool(DELIVER_TOOL, deliver, toolset=MISSION_TOOLSET)


async def accept_output(app: FastAPI, org_id: str, session_id: str, output: Any) -> str:
    """Check ``output`` against the run's schema and keep it for the deliveries."""
    store = app.state.session_store
    record: SessionRecord | None = await store.get_session(session_id, include_history=False)
    metadata = record.metadata if record is not None and isinstance(record.metadata, dict) else {}
    schema = metadata.get(SCHEMA_KEY)
    if not isinstance(schema, dict):
        return "Error: this session has nothing to deliver; answer normally instead."
    if len(json.dumps(output, default=str)) > MAX_OUTPUT_CHARS:
        return f"Rejected: the result is over {MAX_OUTPUT_CHARS:,} characters. Shorten it and call again."
    run_id = str(metadata.get(RUN_ID_KEY) or "")
    if of_another_run(output, run_id, schema):
        # Never says which run is current: the agent would copy it, and its verdict on the old
        # commit would pass for the new one.
        return (
            "Rejected: `run` is not the session's current run. A newer push or a new base branch "
            "may have replaced this review: its verdict is no longer wanted, so end the run. "
            "Otherwise copy `run` exactly from the JSON Schema in the request."
        )
    problem = schema_problem(output, schema)
    if problem:
        return f"Rejected: {problem}. Call `deliver` again with a corrected `output`."
    try:
        output = await _keep_chat_files(app, org_id, session_id, output)
    except DeliveryError as err:
        return f"Rejected: {err} Call `deliver` again with files that exist."

    def keep(target: SessionRecord) -> None:
        known = dict(target.metadata) if isinstance(target.metadata, dict) else {}
        keep_output(known, run_id, output)
        target.metadata = known

    await store.mutate_session(session_id, org_id, keep)
    return (
        "Result received: the platform publishes it when this run ends. It does not replace your "
        "final answer: end the run with the answer your instructions ask for."
    )


async def _keep_chat_files(app: FastAPI, org_id: str, session_id: str, output: Any) -> Any:
    """Store the chat message's files now: the run's sandbox may be gone when it is posted.
    Their paths become the stored attachments' ids."""
    chat = output.get("chat") if isinstance(output, dict) else None
    if not isinstance(chat, dict) or not chat.get("files"):
        return output
    paths = chat["files"]
    driver = getattr(app.state, "sandbox_driver", None)
    service = getattr(app.state, "attachment_service", None)
    if driver is None or service is None:
        raise DeliveryError("Files cannot be attached in this deployment.")
    kept: list[dict[str, str]] = []
    for path in paths:
        try:
            content = await read_bytes(driver, session_id, str(path))
            name = posixpath.basename(str(path)) or "file"
            mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
            record = await service.store_content(
                session_id=session_id, org_id=org_id, name=name, mime=mime, content=content
            )
        except Exception as err:
            raise DeliveryError(f"`{path}` could not be attached ({err}).") from err
        kept.append({"attachment_id": record.id, "name": record.name})
    return {**output, "chat": {**chat, "files": kept}}


async def _chat_files(app: FastAPI, org_id: str, kept: Any) -> list[tuple[str, bytes]]:
    if not kept:
        return []
    service = getattr(app.state, "attachment_service", None)
    if service is None:
        raise DeliveryError("The attached files cannot be read in this deployment.")
    files: list[tuple[str, bytes]] = []
    for item in kept if isinstance(kept, list) else []:
        record = await service.get(str(item.get("attachment_id")), org_id)
        if record is None:
            raise DeliveryError(f"The attached file {item.get('name')} is no longer stored.")
        files.append((record.name, await service.read_bytes(record)))
    return files


def schema_problem(output: Any, schema: dict[str, Any]) -> str | None:
    """The first way ``output`` breaks ``schema`` (where and why), or ``None``."""
    validator = jsonschema.Draft202012Validator(schema)
    error = next(iter(sorted(validator.iter_errors(output), key=lambda e: list(e.path))), None)
    if error is None:
        return None
    where = "/".join(str(part) for part in error.absolute_path) or "output"
    return f"`{where}`: {error.message}"[:600]


# -- the end of a run ------------------------------------------------------------------------


def _answer_of(record: SessionRecord | None) -> str:
    answers = [m for m in (record.conversation_history if record else []) if m.role == "assistant"]
    return str(answers[-1].content or "") if answers else ""


def _how_its_turn_ended(record: SessionRecord | None) -> str:
    metadata = record.metadata if record is not None and isinstance(record.metadata, dict) else {}
    return str(metadata.get(LAST_TURN_STATUS_KEY) or "")


async def complete_run(app: FastAPI, org_id: str, run_id: str) -> str:
    """Queue the run's deliveries and send them; the run's status afterwards."""
    token = current_tenant_org_id.set(org_id)
    try:
        runs = RunStore(getattr(app.state, "db_manager", None))
        found = await runs.get(org_id, run_id)
        if found is None:
            return "gone"
        run, item = found
        missions = mission_store(app)
        mission = await missions.get(org_id, run.mission_id)
        record = await app.state.session_store.get_session(run.session_id, run.org_id)
        answer = _answer_of(record)
        ended = _how_its_turn_ended(record)
        if ended == "cancelled":
            # What was written until then is not a result: nothing is delivered.
            await _end_without_result(app, mission, run, item, "cancelled", STOPPED_REASON)
            await missions.mark_run(org_id, run.mission_id, run.session_id, "cancelled")
            return "cancelled"
        if ended == "cost_limit":
            failure = RunFailure(COST_LIMIT_REASON, "cost_limit")
            return await settle_failure(app, mission, run, item, failure)
        if mission is None or not answer or answer.startswith(FAILED_ANSWER_PREFIX):
            return await settle_failure(app, mission, run, item, failure_of(record, run, answer))
        metadata = record.metadata if record and isinstance(record.metadata, dict) else {}
        output = output_of(metadata, run_id)
        queued = await _queue(app, mission, run, item, output, pull_requests_of(metadata, run.id))
        queued.extend(_opened_pull_requests(mission, run, metadata))
        return await _send_and_settle(app, mission, run, queued, _payload_for("caller", output))
    except Exception:
        logger.exception("Mission run %s could not be completed", run_id)
        return "failed"
    finally:
        current_tenant_org_id.reset(token)


async def settle_failure(
    app: FastAPI,
    mission: Mission | None,
    run: MissionRun,
    item: dict[str, Any],
    failure: RunFailure,
) -> str:
    """Record why the run failed. A run that never worked is tried again: once the limit allows
    when a harness limit kept it from starting, a little later when its start failed and nobody
    else can repeat it. Any other failure is told to the owner."""
    error = failure.error
    retry_at = None
    # A live run's caller is there now, not when the limit is over.
    again = failure.kind == "harness_limit" or (
        failure.kind == START_FAILED and item.get(STARTING_KEY) == "platform"
    )
    if mission is not None and again and run.source != LIVE_SOURCE:
        retry_id = retry_id_of(run.id)
        retry_at = await postpone_run(_db(app), mission, item, failure.resets_at, retry_id)
        if retry_at is not None:
            await RunCredentialStore(_db(app)).move(run.org_id, run.id, retry_id)
            when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(retry_at))
            error = f"{error} The run starts again at {when}."
    status = "failed" if retry_at is None else "postponed"
    await _forget_review(app, run, item)
    reason = f"The review run failed ({failure.kind or 'error'}) before it reached a verdict."
    checked = await _fail_check(app, mission, run, item, reason)
    runs = RunStore(getattr(app.state, "db_manager", None))
    await runs.finish(run.org_id, run.id, status, checked, error=error, error_kind=failure.kind)
    await _bring_up_to_date(app, run.org_id, run.id)
    await _forget_credentials(app, run)
    if mission is None:
        return status
    await mission_store(app).mark_run(run.org_id, mission.id, run.session_id, status)
    if retry_at is None:
        failed = replace(run, status="failed", error=error, error_kind=failure.kind)
        await alert_owner(app, mission, failed, error, failure.kind)
    return status


async def _forget_review(app: FastAPI, run: MissionRun, item: dict[str, Any]) -> None:
    """A review that failed reviewed nothing: its commit is left to review, from the last one
    that was. The session marks the commit when the run starts, so two events about one commit
    start one review."""
    sha = item.get("head_sha")
    if not sha:
        return

    def restore(record: SessionRecord) -> None:
        known = dict(record.metadata) if isinstance(record.metadata, dict) else {}
        if known.get(REVIEWED_SHA_KEY) != sha:
            return
        if before := item.get("reviewed_before"):
            known[REVIEWED_SHA_KEY] = before
        else:
            known.pop(REVIEWED_SHA_KEY)
        record.metadata = known

    await app.state.session_store.mutate_session(run.session_id, run.org_id, restore)


async def _forget_credentials(app: FastAPI, run: MissionRun) -> None:
    """The run is over: what its caller supplied goes, its session takes messages again (its
    next turns have none of those servers), and the run that waits for it may start."""
    await RunCredentialStore(_db(app)).delete(run.org_id, run.id)
    if run.source == LIVE_SOURCE:
        await _tell_live_caller(app, run)

    def release(record: SessionRecord) -> None:
        known = dict(record.metadata) if isinstance(record.metadata, dict) else {}
        restriction = restriction_of(known)
        if restriction is not None and known.get(RUN_ID_KEY) == run.id:
            known[RESTRICTED_KEY] = {"readers": list(restriction.readers), "running": False}
        drop_output(known, run.id)
        record.metadata = known

    record = await app.state.session_store.get_session(
        run.session_id, run.org_id, include_history=False
    )
    if record is not None and (
        restriction_of(record.metadata) is not None or output_of(record.metadata or {}, run.id)
    ):
        await app.state.session_store.mutate_session(run.session_id, run.org_id, release)
    # Imported here: what starts runs imports this module, which only ends them.
    from api.services.mission_delays import start_next_runs

    start_next_runs(app, run.org_id, run.mission_id)


async def _tell_live_caller(app: FastAPI, run: MissionRun) -> None:
    """The run ended: its record says so, and its connection, wherever it is, reports it."""
    await LiveRunStore(_db(app)).change(
        run.org_id, run.id, lambda held, _status: (replace(held, state="over"), "")
    )
    await LiveCallStore(_db(app)).cancel_open(run.org_id, run.id)
    await wake_of(app.state.event_bus).changed(run.id)


async def replace_run(app: FastAPI, mission: Mission, run_id: str) -> None:
    """End a gate mission's run a newer one of the same pull request takes over from: its check
    fails, before the newer run opens its own (a new base reviews the same commit again, and the
    last check reported on a commit is the one that counts)."""
    reason = "A newer run of this pull request replaced this review."
    await end_run(app, mission, run_id, "failed", reason)


async def end_run(
    app: FastAPI,
    mission: Mission,
    run_id: str,
    status: MissionRunStatus,
    reason: str,
    stop: Callable[[MissionRun], Awaitable[None]] | None = None,
) -> MissionRun | None:
    """End a running run without its result (its check, if any, fails); the run, or ``None`` when
    it is over already. ``stop`` ends its work, once its end is taken (its turn's own end would
    settle it as a run that failed) and before the run that waits for it may start."""
    runs = RunStore(_db(app))
    found = await runs.get(mission.org_id, run_id) if run_id else None
    if found is None or not await runs.claim_end(mission.org_id, run_id, ("running", "paused")):
        return None
    run, item = found
    if stop is not None:
        await stop(run)
    await _end_without_result(app, mission, run, item, status, reason)
    return run


async def fail_late_check(app: FastAPI, mission: Mission, run: MissionRun, reason: str) -> None:
    """The run was ended while it was starting: the check it opened meanwhile must not stay in
    progress."""
    found = await RunStore(_db(app)).get(run.org_id, run.id)
    if found is not None and found[1].get(CHECK_KEY):
        await _fail_check(app, mission, run, found[1], reason, "late")


async def _end_without_result(
    app: FastAPI,
    mission: Mission | None,
    run: MissionRun,
    item: dict[str, Any],
    status: MissionRunStatus,
    reason: str,
) -> None:
    if status == "cancelled":
        await _forget_review(app, run, item)
    checked = await _fail_check(app, mission, run, item, reason)
    await RunStore(_db(app)).finish(run.org_id, run.id, status, checked, error=reason)
    await _bring_up_to_date(app, run.org_id, run.id)
    await _forget_credentials(app, run)


async def _fail_check(
    app: FastAPI,
    mission: Mission | None,
    run: MissionRun,
    item: dict[str, Any],
    reason: str,
    which: str = "failure",
) -> list[dict[str, str]]:
    """A failed run's check reports ``failure`` (fail closed): its result, or none when the run
    has no check (the mission reports none, or the run is about no pull request's commit)."""
    delivery = check_delivery(mission)
    opened = item.get(CHECK_KEY)
    if delivery is None and not isinstance(opened, dict):
        return []
    if item.get("source") != "github_pr" or not item.get("head_sha"):
        return []
    name = (
        check_name_of(delivery)
        if delivery is not None
        else str((opened or {}).get("name") or DEFAULT_CHECK_NAME)
    )
    has_pre_checks = bool(mission is not None and mission.pre_checks)
    output, _ = verdict(no_verdict(reason), item, has_pre_checks=has_pre_checks)
    row_id = delivery_id_of(run.id, f"github_check:{which}")
    stored = _stored(
        {"id": run.mission_id, "name": mission.name if mission else ""},
        {"check_name": name},
        run,
        item,
        output,
    )
    await _insert(app, run.org_id, row_id, run.id, "github_check", stored, int(time.time()))
    status = await attempt(app, run.org_id, row_id)
    return [
        {
            "kind": "github_check",
            "status": status,
            "error": await _error_of(app, run.org_id, row_id),
        }
    ]


def _stored(
    mission: dict[str, str],
    target: dict[str, str],
    run: MissionRun,
    item: dict[str, Any],
    output: dict[str, Any],
    pull_requests: list[str] | None = None,
) -> dict[str, Any]:
    """A queued delivery's row: everything its sender needs, the run's sandbox gone or not."""
    return {
        "output": output,
        "target": target,
        "mission": mission,
        "run": {"id": run.id, "session_id": run.session_id},
        "item": item,
        # A Slack message links the pull requests the run opened (see ``_send_chat``).
        "pull_requests": pull_requests or [],
    }


@dataclass(frozen=True)
class _Queued:
    """One delivery of a run: its stored row (empty when nothing is sent), or how it settled
    without one (``status`` and ``error``)."""

    delivery: Delivery
    row_id: str = ""
    status: str = ""
    error: str = ""
    url: str = ""


def _opened_pull_requests(
    mission: Mission, run: MissionRun, metadata: dict[str, Any]
) -> list[_Queued]:
    """The ``pull_request`` delivery is the agent's own work: it settles on whether the run
    opened one, and nothing is sent afterwards."""
    found: list[_Queued] = []
    for delivery in mission.deliveries:
        if delivery.kind != "pull_request":
            continue
        urls = pull_requests_of(metadata, run.id)
        if urls:
            found.append(_Queued(delivery, status="delivered", url=urls[-1]))
        elif delivery.optional:
            found.append(_Queued(delivery, status="skipped"))
        else:
            found.append(_Queued(delivery, status="failed", error="the run opened no pull request"))
    return found


def _payload_for(kind: DeliveryKind, output: Any) -> dict[str, Any] | None:
    """What one delivery publishes: its part of the run's ``deliver`` output, or ``None``."""
    part = output.get(kind) if isinstance(output, dict) else None
    return part if isinstance(part, dict) else None


async def _queue(
    app: FastAPI,
    mission: Mission,
    run: MissionRun,
    item: dict[str, Any],
    output: Any,
    pull_requests: list[str],
) -> list[_Queued]:
    """One stored row per delivery the platform sends, before any attempt."""
    queued: list[_Queued] = []
    now = int(time.time())
    for delivery in mission.deliveries:
        if delivery.kind in ("session", "pull_request"):
            continue
        payload = _payload_for(delivery.kind, output)
        error = ""
        if delivery.kind == "github_check":
            payload, error = verdict(payload, item, has_pre_checks=bool(mission.pre_checks))
        if payload is None and delivery.optional:
            queued.append(_Queued(delivery, status="skipped"))
            continue
        if payload is None:
            reason = "the run did not call `deliver` with a result for it"
            queued.append(_Queued(delivery, status="failed", error=reason))
            continue
        if delivery.kind == "caller":
            # Kept with the run (``MissionRun.result``), where its caller reads it.
            queued.append(_Queued(delivery, status="delivered"))
            continue
        row_id = delivery_id_of(run.id, delivery.kind)
        target = {
            "bot_id": delivery.bot_id,
            "channel": delivery.channel,
            "url": delivery.url,
            "check_name": check_name_of(delivery),
        }
        stored = _stored(
            {"id": mission.id, "name": mission.name}, target, run, item, payload, pull_requests
        )
        if error:
            stored["shortfall"] = error
        await _insert(app, mission.org_id, row_id, run.id, delivery.kind, stored, now)
        queued.append(_Queued(delivery, row_id=row_id))
    return queued


def delivery_id_of(run_id: str, what: str) -> str:
    """Always the same for one result of one run: a run settled again, because its replica stopped
    halfway, finds what it queued instead of sending it twice."""
    return f"mdl_{hashlib.sha256(f'{run_id}:{what}'.encode()).hexdigest()[:32]}"


async def _insert(
    app: FastAPI,
    org_id: str,
    row_id: str,
    run_id: str,
    kind: str,
    payload: dict[str, Any],
    now: int,
) -> None:
    db_mgr = _db(app)
    row = {
        "id": row_id, "org_id": org_id, "run_id": run_id, "kind": kind, "payload": payload,
        "status": "pending", "attempts": 0, "next_attempt_at": now, "last_error": "",
        "created_at": now,
    }  # fmt: skip
    if db_mgr is None:
        _memory.setdefault(row_id, row)
        return
    async with db_mgr.session(tenant_org_id=org_id) as session:
        await session.execute(
            insert(MissionDeliveryModel).values(**row).on_conflict_do_nothing(index_elements=["id"])
        )


async def _send_and_settle(
    app: FastAPI,
    mission: Mission,
    run: MissionRun,
    queued: list[_Queued],
    result_for_caller: dict[str, Any] | None,
) -> str:
    results: list[dict[str, str]] = []
    for one in queued:
        if not one.row_id:
            result = {"kind": one.delivery.kind, "status": one.status, "error": one.error}
            results.append({**result, "url": one.url} if one.url else result)
            continue
        await attempt(app, mission.org_id, one.row_id)
        row = await _load(app, mission.org_id, one.row_id)
        results.append(outcome_of(row) if row else {"kind": one.delivery.kind, "status": "gone"})
    return await _settle(app, mission, run, results, result_for_caller)


async def _settle(
    app: FastAPI,
    mission: Mission,
    run: MissionRun,
    results: list[dict[str, str]],
    result_for_caller: dict[str, Any] | None,
) -> str:
    status = status_of(results)
    await RunStore(_db(app)).finish(
        mission.org_id, run.id, status, results, result=result_for_caller
    )
    await _forget_credentials(app, run)
    await mission_store(app).mark_run(mission.org_id, mission.id, run.session_id, status)
    if status == "delivery_failed":
        await _alert_undelivered(app, mission, run.id)
    else:
        # A retry may have ended one while the others were still being sent.
        await _bring_up_to_date(app, mission.org_id, run.id)
    return status


async def _bring_up_to_date(app: FastAPI, org_id: str, run_id: str) -> None:
    """Show on the run, its mission and to its owner what its deliveries have come to."""
    failed = await reconcile(_db(app), list(_memory.values()), org_id, run_id)
    found = await RunStore(_db(app)).get(org_id, run_id)
    if found is None or found[0].status == "running":
        return
    run = found[0]
    mission = await mission_store(app).get(org_id, run.mission_id)
    if mission is None:
        return
    latest = await RunStore(_db(app)).of_mission(org_id, mission.id, limit=1)
    # Runs of one second have no order between them.
    if latest and latest[0].started_at <= run.started_at:
        await mission_store(app).note_status(org_id, mission.id, run.session_id, run.status)
    if failed:
        await _alert_undelivered(app, mission, run.id)


async def _alert_undelivered(app: FastAPI, mission: Mission, run_id: str) -> None:
    found = await RunStore(_db(app)).get(mission.org_id, run_id)
    if found is None:
        return
    run = found[0]
    lost = [f"{d['kind']}: {d.get('error') or 'not sent'}" for d in run.deliveries
            if d["status"] == "failed"]  # fmt: skip
    error = f"the result was not delivered ({'; '.join(lost)})"
    await alert_owner(app, mission, run, error, DELIVERY_FAILED)


# -- attempts --------------------------------------------------------------------------------


async def _load(app: FastAPI, org_id: str, row_id: str) -> dict[str, Any] | None:
    db_mgr = _db(app)
    if db_mgr is None:
        row = _memory.get(row_id)
        return dict(row) if row and row["org_id"] == org_id else None
    async with db_mgr.session(tenant_org_id=org_id) as session:
        found = await session.get(MissionDeliveryModel, row_id)
        if found is None or found.org_id != org_id:
            return None
        return {c.name: getattr(found, c.name) for c in MissionDeliveryModel.__table__.columns}


async def _claim(app: FastAPI, row: dict[str, Any]) -> bool:
    """Move the row's due time past this attempt; a replica that loses the race skips it."""
    lease = int(time.time()) + SEND_TIMEOUT_SECONDS * 4
    db_mgr = _db(app)
    if db_mgr is None:
        held = _memory.get(row["id"])
        if held is None or held["next_attempt_at"] != row["next_attempt_at"]:
            return False
        held["next_attempt_at"] = lease
        return True
    async with db_mgr.session(tenant_org_id=row["org_id"]) as session:
        result = await session.execute(
            update(MissionDeliveryModel)
            .where(
                MissionDeliveryModel.id == row["id"],
                MissionDeliveryModel.next_attempt_at == row["next_attempt_at"],
            )
            .values(next_attempt_at=lease)
        )
        return bool(getattr(result, "rowcount", 0))


async def _record(app: FastAPI, row: dict[str, Any], error: str) -> str:
    attempts = int(row["attempts"]) + 1
    status = "delivered" if not error else ("failed" if attempts >= MAX_ATTEMPTS else "pending")
    values = {
        "status": status,
        "attempts": attempts,
        "last_error": error[:1000],
        "next_attempt_at": int(time.time()) + next_attempt_delay(attempts),
    }
    db_mgr = _db(app)
    if db_mgr is None:
        _memory[row["id"]].update(values)
        return status
    async with db_mgr.session(tenant_org_id=row["org_id"]) as session:
        await session.execute(
            update(MissionDeliveryModel)
            .where(MissionDeliveryModel.id == row["id"])
            .values(**values)
        )
    return status


async def _error_of(app: FastAPI, org_id: str, row_id: str) -> str:
    row = await _load(app, org_id, row_id) if row_id else None
    return str(row["last_error"]) if row else ""


async def attempt(app: FastAPI, org_id: str, row_id: str) -> str:
    """Post one queued result; its status afterwards (delivered, pending or failed)."""
    row = await _load(app, org_id, row_id)
    if row is None or row["status"] != "pending":
        return str(row["status"]) if row else "gone"
    if not await _claim(app, row):
        return "pending"
    try:
        await _SENDERS[row["kind"]](app, org_id, {**row["payload"], "delivery_id": row["id"]})
        error = ""
    except DeliveryError as err:
        error = str(err)
    except Exception as err:
        error = f"{type(err).__name__}: {err}"[:500]
    status = await _record(app, row, error)
    if status != "pending":
        await _bring_up_to_date(app, org_id, str(row["run_id"]))
    return status


# Each organization's share of a round of retries, and of what runs at once: one whose targets
# all hang holds up only its own.
RETRIES_PER_ORG = 24
RETRIES_AT_ONCE = 24
RETRIES_AT_ONCE_PER_ORG = 8


async def retry_due(app: FastAPI, admin_db: Any, patience: float | None = None) -> int:
    """Attempt every organization's due deliveries again (schema-owner read, tenant writes), those
    tried least first. Returns once they are done, or after ``patience`` seconds: the rest go on."""
    due = await _due_deliveries(admin_db)

    def job(org_id: str, row_id: str) -> Callable[[], Awaitable[object]]:
        async def send() -> None:
            token = current_tenant_org_id.set(org_id)
            try:
                await attempt(app, org_id, row_id)
            finally:
                current_tenant_org_id.reset(token)

        return send

    share = fair_share_of(app, "mission_retries", RETRIES_AT_ONCE, RETRIES_AT_ONCE_PER_ORG)
    await share.run([(org_id, row_id, job(org_id, row_id)) for org_id, row_id in due], patience)
    return len(due)


async def _due_deliveries(admin_db: Any) -> list[tuple[str, str]]:
    now = int(time.time())
    if admin_db is None:
        return [
            (r["org_id"], r["id"])
            for r in sorted(_memory.values(), key=lambda r: r["attempts"])
            if r["status"] == "pending" and r["next_attempt_at"] <= now
        ]
    row = MissionDeliveryModel
    place = func.row_number().over(
        partition_by=row.org_id, order_by=(row.attempts, row.next_attempt_at)
    )
    ranked = (
        select(row.org_id, row.id, place.label("place"))
        .where(row.status == "pending", row.next_attempt_at <= now)
        .subquery()
    )
    async with admin_db.session() as session:
        rows = await session.execute(
            select(ranked.c.org_id, ranked.c.id)
            .where(ranked.c.place <= RETRIES_PER_ORG)
            .order_by(ranked.c.place)
        )
        return [(org_id, row_id) for org_id, row_id in rows]


# -- senders ---------------------------------------------------------------------------------


class DeliveryError(RuntimeError):
    """A delivery that could not be posted, with a reason a person can act on."""


async def _send_chat(app: FastAPI, org_id: str, payload: dict[str, Any]) -> None:
    channel = str(payload["target"].get("channel") or "")
    mission = await mission_store(app).get(org_id, str(payload["mission"]["id"]))
    allowed = confines_posts(mission.slack_bindings) if mission is not None else None
    if allowed is not None and channel not in allowed:
        # A run that read a private channel reports only in channels bound from inside them.
        raise DeliveryError(
            "The mission is bound to a private channel: it reports only in its bound channels."
        )
    manager = getattr(app.state, "slack_bot_manager", None)
    bots = manager.for_org(org_id) if manager is not None else []
    wanted = str(payload["target"].get("bot_id") or "")
    bot = next((b for b in bots if not wanted or getattr(b.bot, "id", "") == wanted), None)
    if bot is None:
        raise DeliveryError("No running Slack bot of the organization can post it.")
    posted = await bot.post_mission_report(
        org_id=org_id,
        channel_id=channel,
        mission_name=str(payload["mission"]["name"]),
        session_id=str(payload["run"]["session_id"]),
        answer=str(payload["output"].get("text") or ""),
        succeeded=True,
        pull_requests=[str(url) for url in payload.get("pull_requests") or []],
        files=await _chat_files(app, org_id, payload["output"].get("files")),
        custom_blocks=payload["output"].get("blocks") or [],
    )
    if not posted:
        raise DeliveryError("Slack refused the message (channel not allowed, or bot not in it).")


_WEBHOOK_ITEM_FIELDS = (
    "source",
    "repository",
    "number",
    "key",
    "url",
    "head_sha",
    "actor",
)


async def _send_webhook(app: FastAPI, org_id: str, payload: dict[str, Any]) -> None:
    mission_id = str(payload["mission"]["id"])
    sealed = (await mission_store(app).secrets(org_id, mission_id)).get("webhook")
    if not sealed:
        raise DeliveryError("The webhook's signing secret is missing; save the mission again.")
    item = payload["item"]
    body = json.dumps(
        {
            "mission": payload["mission"],
            "run": payload["run"],
            # What the run is about, never what the platform keeps about it (its owner).
            "item": {key: item[key] for key in _WEBHOOK_ITEM_FIELDS if key in item},
            "output": payload["output"],
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    timestamp = int(time.time())
    status, _ = await safe_post(
        str(payload["target"].get("url") or ""),
        content=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Majordome-Missions/1",
            "X-Majordome-Event": "mission.result",
            # The same on every attempt: a receiver recognises a retry by it.
            "X-Majordome-Delivery": str(payload["delivery_id"]),
            "X-Majordome-Timestamp": str(timestamp),
            "X-Majordome-Signature": sign(_cipher.decrypt(str(sealed)), timestamp, body),
        },
        timeout_seconds=SEND_TIMEOUT_SECONDS,
    )
    if not 200 <= status < 300:
        raise DeliveryError(f"The webhook answered HTTP {status}.")


async def _github_access(app: FastAPI, org_id: str, repository: str) -> GithubAccess:
    """The organization's App installation for ``repository`` (the platform publishes, never
    the person who triggered the run)."""
    engine = getattr(app.state, "git_engine", None)
    db_mgr = getattr(app.state, "db_manager", None)
    if engine is None or not app_may_act_on(
        await effective_settings(db_mgr, org_id, "github"), repository
    ):
        raise DeliveryError(f"The organization's GitHub App may not act on {repository}.")
    mapped = await installations_for_org(db_mgr, org_id)
    token = await engine.get_github_access_token(
        repo=repository,
        repositories=[repository.rsplit("/", 1)[-1]],
        installation_id=pick_installation(
            [(i.installation_id, i.account_login) for i in mapped], repository
        ),
        inherit_permissions=True,
    )
    if not token:
        raise DeliveryError(f"No GitHub App installation of the organization covers {repository}.")
    return GithubAccess(token, github_api_url_of(engine), "the organization's GitHub App")


def _item_target(payload: dict[str, Any]) -> tuple[str, int]:
    item = payload.get("item") or {}
    repository, number = str(item.get("repository") or ""), int(item.get("number") or 0)
    if not repository or not number:
        raise DeliveryError("The run is not about a pull request or issue to post on.")
    return repository, number


async def _forge_target(
    app: FastAPI, org_id: str, payload: dict[str, Any], repository: str
) -> forge.ForgeTarget | None:
    """Where to post on a forge besides GitHub; ``None`` when the event came from GitHub."""
    item = payload.get("item") or {}
    kind = forge_of_source(str(item.get("source") or ""))
    if kind in ("", "github"):
        return None
    engine = getattr(app.state, "git_engine", None)
    if engine is None:
        raise DeliveryError("No forge is configured in this deployment.")
    access = await mission_forge_access(
        getattr(app.state, "db_manager", None), engine, org_id, str(item.get("owner") or ""), kind
    )
    return forge.ForgeTarget(engine.forges[kind], repository, access)


async def _send_review(app: FastAPI, org_id: str, payload: dict[str, Any]) -> None:
    repository, number = _item_target(payload)
    output = payload["output"]
    target = await _forge_target(app, org_id, payload, repository)
    if target is not None:
        await forge.submit_review(
            target,
            number,
            event=str(output.get("event") or "comment"),
            body=str(output.get("body") or ""),
            notes=list(output.get("comments") or []),
        )
        return
    await github_prs.submit_review(
        await _github_access(app, org_id, repository),
        repository,
        number,
        event=str(output.get("event") or "comment"),
        body=str(output.get("body") or ""),
        comments=list(output.get("comments") or []),
    )


async def _send_comment(app: FastAPI, org_id: str, payload: dict[str, Any]) -> None:
    repository, number = _item_target(payload)
    body = str(payload["output"].get("body") or "")
    target = await _forge_target(app, org_id, payload, repository)
    if target is not None:
        if _about_an_issue(payload["item"]):
            await target.forge.comment_issue(repository, number, body, target.token)
        else:
            await target.forge.comment(repository, number, body, target.token)
        return
    await github_prs.post_comment(
        await _github_access(app, org_id, repository),
        repository,
        number,
        body,
    )


async def _still_true(
    access: GithubAccess, repository: str, item: dict[str, Any], output: dict[str, Any]
) -> dict[str, Any]:
    """The verdict, or a failure when it passes a pull request that now merges into another
    branch than the one reviewed. The event that says so starts a new run; this holds when it was
    lost, or when a postponed run brings an old base back."""
    event = item.get("event") or {}
    if output.get("conclusion") != "success":
        return output
    reviewed = str(event.get("base_branch") or "")
    base = await github_prs.base_branch(access, repository, int(item.get("number") or 0))
    if base == reviewed:
        return output
    return no_verdict(f"The review was against `{reviewed}`; the pull request targets `{base}`.")


async def _send_check(app: FastAPI, org_id: str, payload: dict[str, Any]) -> None:
    item = payload.get("item") or {}
    repository, head_sha = str(item.get("repository") or ""), str(item.get("head_sha") or "")
    if forge_of_source(str(item.get("source") or "")) != "github" or not repository or not head_sha:
        raise DeliveryError(
            "A check is reported on a GitHub pull request's commit: the run has none."
        )
    await _require_shared_for_check(app, org_id, payload)
    access = await _github_access(app, org_id, repository)
    output = await _still_true(access, repository, item, payload["output"])
    opened = item.get(CHECK_KEY)
    await github_prs.complete_check_run(
        access,
        repository,
        name=str(payload["target"].get("check_name") or DEFAULT_CHECK_NAME),
        head_sha=head_sha,
        conclusion=str(output.get("conclusion") or "failure"),
        title=str(output.get("title") or ""),
        summary=str(output.get("summary") or ""),
        check_run_id=int(opened.get("id") or 0) if isinstance(opened, dict) else 0,
        details_url=details_url(str(payload["run"].get("session_id") or "")),
    )


async def _require_shared_for_check(app: FastAPI, org_id: str, payload: dict[str, Any]) -> None:
    """Missions saved before a personal one was refused a check, and results queued for them."""
    mission = await mission_store(app).get(org_id, str(payload["mission"]["id"]))
    # A deleted mission's owner is unknown: it still fails its check, and passes none.
    gone_passing = mission is None and payload["output"].get("conclusion") == "success"
    if gone_passing or (mission is not None and not may_report_check(mission)):
        raise DeliveryError(
            "A personal mission reports no check: give it to a team or the organization."
        )


async def open_check_run(
    app: FastAPI, mission: Mission, event: TriggerEvent, session_id: str, run_id: str
) -> None:
    """Report the mission's check as running on the event's commit, and keep its id for the
    run's end. Best effort: a check that could not be opened is created completed at the end."""
    delivery = check_delivery(mission)
    if delivery is None or not checks_commit(event) or not may_report_check(mission):
        return
    name = check_name_of(delivery)
    try:
        check_id = await github_prs.open_check_run(
            await _github_access(app, mission.org_id, event.repository),
            event.repository,
            name=name,
            head_sha=event.head_sha,
            title=IN_PROGRESS_TITLE,
            summary=IN_PROGRESS_SUMMARY,
            details_url=details_url(session_id),
        )
    except Exception as err:  # never keeps the run from starting: its end reports the check
        logger.warning("Check %s of run %s could not be opened: %s", name, run_id, err)
        return
    opened = {"id": check_id, "name": name, "head_sha": event.head_sha}
    await RunStore(getattr(app.state, "db_manager", None)).note(
        mission.org_id, run_id, CHECK_KEY, opened
    )


def _about_an_issue(item: dict[str, Any]) -> bool:
    """GitLab numbers issues and merge requests apart: the event says which one it is about."""
    return item.get("source") == "gitlab_issue_label" or "/issues/" in str(item.get("url") or "")


_SENDERS = {
    "chat": _send_chat,
    "webhook": _send_webhook,
    "github_review": _send_review,
    "github_comment": _send_comment,
    "github_check": _send_check,
}


def _db(app: FastAPI) -> Any:
    db_mgr = getattr(app.state, "db_manager", None)
    return db_mgr if db_mgr is not None and getattr(db_mgr, "session_factory", None) else None


def mission_store(app: FastAPI) -> MissionStore:
    """The app's mission store, made on first use and again whenever the app's database changed
    (a store bound to a closed manager would fail every read)."""
    store = getattr(app.state, "mission_store", None)
    db_mgr = getattr(app.state, "db_manager", None)
    if not isinstance(store, MissionStore) or store.bound_to is not db_mgr:
        store = MissionStore(db_mgr)
        app.state.mission_store = store
    return store
