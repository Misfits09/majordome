"""Deleting a session with everything derived from it: its workspaces, their snapshots, its files,
transcript and caches.

Every way a session is deleted ends here: a person's deletion or reset, an administrator's
clean-up, retention, a mission's helper sessions. The rows go first, with a note of what is kept
elsewhere (``purge_log``); that is deleted next, and again later when it could not be.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from agent_core.tools.offload import forget_session_offloads
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from api.db.models import AttachmentModel, OrganizationModel, SessionModel, SpendCounterModel
from api.db.session import DatabaseSessionManager
from api.db.store import PostgresSessionStore
from api.services.attachment_retention import BlobName, delete_unnamed_files
from api.services.attachments import AttachmentService
from api.services.blob_store import BlobStore, blob_store_from_env
from api.services.purge_log import Leftovers, PurgeLog, write_down
from api.services.queued_messages import turn_running
from api.services.waits import get_wait_store
from api.services.workspace_snapshots import snapshots_in
from api.turns.stop import withdraw_what_follows
from specifications.interfaces.sandbox import SandboxDriverProtocol, WorkspaceSnapshotter
from specifications.interfaces.session import (
    KEPT_SANDBOXES_KEY,
    SessionRecord,
    SessionStoreProtocol,
)

logger = logging.getLogger(__name__)

# How long a deletion waits for the session's turn to end.
STOPPING_SECONDS = 15.0
PURGES_PER_ROUND = 20

# Whether a session that is locked for deletion may go after all.
StillAllowed = Callable[[AsyncSession, SessionModel], Awaitable[bool]]


def _sandboxes_of(session_id: str, metadata: dict[str, Any] | None) -> list[str]:
    """The session's sandbox and those its subagents left with work in them."""
    kept = (metadata or {}).get(KEPT_SANDBOXES_KEY) or []
    return [*(str(sandbox_id) for sandbox_id in kept), session_id]


async def destroy_workspaces(driver: SandboxDriverProtocol, record: SessionRecord) -> None:
    """Delete the session's workspace and those its subagents left with work in them."""
    metadata = record.metadata if isinstance(record.metadata, dict) else {}
    *kept, own = _sandboxes_of(record.session_id, metadata)
    for sandbox_id in kept:
        try:
            await driver.destroy_workspace(sandbox_id)
        except Exception as err:
            logger.warning("Could not delete the subagent sandbox %s: %s", sandbox_id, err)
    await driver.destroy_workspace(own)


async def _stop_its_work(state: Any, record: SessionRecord) -> None:
    """Stop everything that works for the session, on every replica, and wait for its turn to be
    over: what went on would write to a workspace, and open one again, that nobody can see."""
    orchestrator = getattr(state, "orchestrator", None)
    if orchestrator is None:
        return
    org_id, session_id = record.tenant_org_id, record.session_id
    db_mgr = getattr(state, "db_manager", None)
    try:
        await withdraw_what_follows(
            db_mgr=db_mgr,
            orchestrator=orchestrator,
            event_bus=state.event_bus,
            waits=getattr(state, "wait_store", None) or get_wait_store(db_mgr),
            org_id=org_id,
            session_id=session_id,
        )
        await orchestrator.cancel_turn(session_id)
        await orchestrator.subagent_runner.cancel_session(session_id)
        deadline = time.monotonic() + STOPPING_SECONDS
        while await turn_running(state.session_store, orchestrator, db_mgr, org_id, session_id):
            if time.monotonic() > deadline:
                logger.warning("Session %s is deleted before its turn has stopped", session_id)
                return
            await asyncio.sleep(0.1)
    except Exception:
        logger.exception("The work of deleted session %s could not be stopped", session_id)


async def purge_session(state: Any, record: SessionRecord) -> bool:
    """Delete one session, whatever it is doing, with everything derived from it; whether it was
    still there. ``state`` is the API application's state (``app.state``)."""
    await _stop_its_work(state, record)
    return await delete_session(state, record.tenant_org_id, record.session_id)


async def delete_session(
    state: Any, org_id: str, session_id: str, allowed: StillAllowed | None = None
) -> bool:
    """Delete a session that nothing works for; whether it was deleted. ``allowed`` has the last
    word, with the session locked, on what may have started since the caller looked."""
    orchestrator = getattr(state, "orchestrator", None)
    store: SessionStoreProtocol = state.session_store
    if isinstance(store, PostgresSessionStore):
        left = await _delete_rows(store.manager, org_id, session_id, allowed)
        log = PurgeLog(store.manager)
    else:
        left = await _delete_in_memory(store, org_id, session_id)
        log = PurgeLog(None)
    if left is None:
        return False
    # A coding CLI kept warm between turns, on any replica: nothing else would stop it soon.
    if orchestrator is not None:
        await orchestrator.forget_conversation(session_id)
    await _forget_derived(state, org_id, session_id)
    await _clean_up(state, log, left, int(time.time()))
    return True


async def _delete_rows(
    manager: DatabaseSessionManager, org_id: str, session_id: str, allowed: StillAllowed | None
) -> Leftovers | None:
    async with manager.session(tenant_org_id=org_id) as session:
        # Locked before ``allowed`` looks: a message or a wait that is being stored for the
        # session holds its row, so it is seen, or it finds the session gone.
        row = await session.scalar(
            select(SessionModel)
            .where(SessionModel.id == session_id, SessionModel.org_id == org_id)
            .options(defer(SessionModel.conversation_history))
            .with_for_update()
        )
        if row is None or (allowed is not None and not await allowed(session, row)):
            return None
        files = await session.execute(
            select(AttachmentModel.sha256, AttachmentModel.name).where(
                AttachmentModel.org_id == org_id, AttachmentModel.session_id == session_id
            )
        )
        left = Leftovers.of(
            org_id,
            session_id,
            _sandboxes_of(session_id, row.metadata_json),
            snapshots_in(row.metadata_json, session_id),
            [(sha256, name) for sha256, name in files],
        )
        write_down(session, left)
        await session.execute(
            delete(SpendCounterModel).where(
                SpendCounterModel.org_id == org_id,
                SpendCounterModel.subject_key.endswith(f"|session:{session_id}", autoescape=True),
            )
        )
        await session.execute(
            delete(SessionModel).where(SessionModel.id == session_id, SessionModel.org_id == org_id)
        )
        return left


async def _delete_in_memory(
    store: SessionStoreProtocol, org_id: str, session_id: str
) -> Leftovers | None:
    record = await store.get_session(session_id, tenant_org_id=org_id, include_history=False)
    if record is None or not await store.delete_session(session_id, tenant_org_id=org_id):
        return None
    metadata = record.metadata if isinstance(record.metadata, dict) else {}
    left = Leftovers.of(
        org_id,
        session_id,
        _sandboxes_of(session_id, metadata),
        snapshots_in(metadata, session_id),
        sorted(AttachmentService.forget_in_memory(org_id, session_id)),
    )
    PurgeLog(None).remember(left)
    return left


async def _forget_derived(state: Any, org_id: str, session_id: str) -> None:
    # The workspace the semantic index described is gone, and holding it would keep derived data
    # alive for a session that no longer exists.
    code_index_cache = getattr(state, "code_index_cache", None)
    if code_index_cache is not None:
        code_index_cache.invalidate(session_id)
    forget_session_offloads(session_id)
    event_bus = getattr(state, "event_bus", None)
    if event_bus is not None and hasattr(event_bus, "evict"):
        event_bus.evict(session_id)
    transcripts = getattr(state, "transcript_store", None)
    if transcripts is not None:
        await transcripts.delete(session_id, org_id)


# -- what is kept elsewhere ------------------------------------------------------------------


# Deletes those files that nothing names any more; those that are still there.
FileDeleter = Callable[[tuple[BlobName, ...]], Awaitable[set[BlobName]]]


async def _clean_up(
    state: Any,
    log: PurgeLog,
    before: Leftovers,
    now: int,
    delete_files: FileDeleter | None = None,
) -> bool:
    """Delete what the session left; whether nothing is left. Files wait for the retry job
    (``delete_files``), which alone can see whether another organization names them too."""
    errors: list[str] = []

    async def gone(what: str, deletion: Awaitable[None]) -> bool:
        try:
            await deletion
            return True
        except Exception as err:
            errors.append(f"{what}: {err}")
            return False

    driver: SandboxDriverProtocol | None = getattr(state, "sandbox_driver", None)
    left = before
    if driver is None:
        left = replace(left, workspaces=(), snapshots=())
    else:
        workspaces = [
            sandbox_id
            for sandbox_id in before.workspaces
            if not await _is_in_use_again(state, before, sandbox_id)
            and not await gone(f"workspace {sandbox_id}", driver.destroy_workspace(sandbox_id))
        ]
        snapshots = [
            snapshot
            for snapshot in before.snapshots
            if isinstance(driver, WorkspaceSnapshotter)
            and not await gone(f"snapshot {snapshot.location}", driver.delete_snapshot(snapshot))
        ]
        left = replace(left, workspaces=tuple(workspaces), snapshots=tuple(snapshots))
    if delete_files is not None and before.files:
        left = replace(left, files=tuple(sorted(await delete_files(before.files))))
    if errors:
        logger.warning(
            "Deleted session %s left something behind, to try again: %s",
            before.session_id,
            "; ".join(errors),
        )
    await log.settle(before, left, "; ".join(errors), now)
    return left.is_empty


async def _is_in_use_again(state: Any, left: Leftovers, sandbox_id: str) -> bool:
    """A chat thread's session has the thread's id: a message there may have made it anew."""
    if sandbox_id != left.session_id:
        return False
    store: SessionStoreProtocol = state.session_store
    record = await store.get_session(
        left.session_id, tenant_org_id=left.org_id, include_history=False
    )
    return record is not None


async def retry_purges(
    state: Any,
    admin_manager: DatabaseSessionManager | None,
    now: int | None = None,
    blobs: BlobStore | None = None,
) -> int:
    """Delete what earlier deletions could not, and the files; how many sessions are now gone
    whole. Every replica may run it: an entry is claimed by one."""
    moment = now if now is not None else int(time.time())
    log = PurgeLog(admin_manager)
    store = blobs or blob_store_from_env()

    async def delete_files(files: tuple[BlobName, ...]) -> set[BlobName]:
        if admin_manager is None:
            unnamed = set(files) - AttachmentService.names_in_memory()
            return await delete_unnamed_files(store, unnamed, moment)
        async with admin_manager.session() as session:
            organizations = list(await session.scalars(select(OrganizationModel.id)))
        return await delete_unnamed_files(store, set(files), moment, admin_manager, organizations)

    finished = 0
    for org_id in await log.organizations_due(moment):
        for left in await log.claim_due(org_id, moment, PURGES_PER_ROUND):
            try:
                finished += await _clean_up(state, log, left, moment, delete_files)
            except Exception:
                logger.exception("The rest of session %s could not be deleted", left.session_id)
    return finished
