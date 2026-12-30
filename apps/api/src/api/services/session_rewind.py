"""Taking a conversation back to an earlier turn, and its files too when the person asks.

A rewind changes the conversation only: what the person sees, what the agent remembers of it, and
what was still running on its behalf (waits, a goal). The workspace, its branches and the
session's artifacts stay as they are. Restoring files is a separate choice: each repository goes
back to the snapshot taken before the first removed turn changed it, after its current state was
saved, and a repository without such a snapshot is left alone and named.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Sequence
from dataclasses import dataclass
from typing import Any

from agent_core.tools import git_tools
from agent_core.tools.git_tools import Checkpoint
from sandbox_driver.workspace import WORKSPACE, list_repositories
from sqlalchemy import delete

from api.db.models import TurnTraceModel
from api.services.goals import publish_goal
from api.services.harness.launch import THREADS_KEY
from api.services.subagent_transcripts import get_subagent_transcript_store
from specifications.interfaces.sandbox import SandboxDriverProtocol, SandboxStatus
from specifications.interfaces.session import (
    REWOUND_TO_KEY,
    GoalStatus,
    SessionRecord,
    SessionStoreProtocol,
    rewinds_of,
)

logger = logging.getLogger(__name__)

# The snapshots a turn takes by itself: before its first change, and before its first change
# after each message sent while it ran.
_AUTOMATIC_LABELS = ("turn", "message")
# What describes the conversation as it ended, or work the removed turns planned.
_STALE_METADATA = ("plan_md", "progress_md", "active_context", "suggested_followup", THREADS_KEY)

NOTHING_RECORDED = "No change was recorded in it after this turn, so its files stay as they are."
NO_SNAPSHOT = (
    "It has no snapshot from just before these turns (the oldest are not kept, and taking one can fail), so its files "
    "stay as they are. The Checkpoints panel lists the snapshots there are."
)
NO_REPOSITORY = (
    "There is no git repository in it, and only the files of one are saved, so its files stay as "
    "they are."
)
ADDED_LATER = "It was added after this turn, so its files stay as they are."


class SandboxNotRunning(RuntimeError):
    """Files were to be restored, and there is no running sandbox to restore them in."""


@dataclass(frozen=True)
class RepositoryRestore:
    """What a rewind did to one repository's files."""

    repository: str
    restored: bool
    detail: str
    checkpoint: str = ""
    saved_as: str = ""


def _turn_left_at(record: SessionRecord, kept_turns: int) -> int | None:
    """When turn ``kept_turns`` ended: its last answer, else the message that came after it."""
    kept = truncate_history(record.conversation_history, kept_turns)
    if kept and kept[-1].role != "user":
        return int(kept[-1].created_at)
    following = _message_of_turn(record, kept_turns + 1)
    return int(following.created_at) if following is not None else None


def snapshot_before(
    checkpoints: Sequence[Checkpoint],
    rewinds: Sequence[int],
    kept_turns: int,
    existed: bool | None,
) -> tuple[Checkpoint | None, str]:
    """The snapshot of the workspace as turn ``kept_turns`` left it, or why there is none.

    That is the first one taken for a later message since that turn was asked, whether or not
    the message is still in the conversation: a rewind leaves files alone, so what removed turns
    wrote came after it too. It only counts when an earlier one cannot be missing, since old
    snapshots are pruned, those of older versions do not say their turn, and a turn that adds a
    repository takes none of it. ``existed`` says whether the repository was there when turn
    ``kept_turns`` ended (``None``: not known).
    """
    if existed is False:
        return None, ADDED_LATER
    ordered = sorted(checkpoints, key=lambda c: (c.number, c.created_at))
    # The rewinds that came before turn ``kept_turns`` was asked: a snapshot from before the last
    # of them is older than the turn, whatever its own number of turn says.
    asked_after = max((n for n, kept in enumerate(rewinds, 1) if kept < kept_turns), default=0)

    def later(checkpoint: Checkpoint) -> bool:
        turn = checkpoint.turn
        return turn is not None and turn.index > kept_turns and turn.rewinds >= asked_after

    first = next((n for n, c in enumerate(ordered) if later(c)), len(ordered))
    proven = bool(ordered) and ordered[0].number == 1
    for earlier in reversed(ordered[:first]):
        if earlier.turn is not None:
            proven = True
            break
        if earlier.label == "turn":
            return None, NO_SNAPSHOT
    if first == len(ordered):
        return None, NOTHING_RECORDED if proven or not ordered else NO_SNAPSHOT
    found = ordered[first]
    if not proven or found.label not in _AUTOMATIC_LABELS:
        return None, NO_SNAPSHOT
    asked_next = found.turn is not None and found.turn.index == kept_turns + 1
    if first == 0 and existed is None and not asked_next:
        return None, NO_SNAPSHOT
    return found, ""


async def restore_files(
    driver: SandboxDriverProtocol | None, record: SessionRecord, kept_turns: int
) -> list[RepositoryRestore]:
    """Bring every repository back to its state after turn ``kept_turns`` (branches never move)."""
    session_id = record.session_id
    if driver is None or await driver.get_status(session_id) != SandboxStatus.RUNNING:
        raise SandboxNotRunning(session_id)
    rewinds = rewinds_of(record.metadata)
    left_at = _turn_left_at(record, kept_turns)
    outcomes = []
    folders = await list_repositories(driver, session_id)
    if not folders:
        return [RepositoryRestore(WORKSPACE, False, NO_REPOSITORY)]
    for folder in folders:
        found = await git_tools.list_checkpoints(driver, session_id, folder, missed=True)
        appeared = await git_tools.repository_appeared_at(driver, session_id, folder)
        existed = None if appeared is None or left_at is None else appeared <= left_at
        snapshot, why = snapshot_before(found, rewinds, kept_turns, existed)
        if snapshot is None:
            outcomes.append(RepositoryRestore(folder, False, why))
            continue
        done, detail = await git_tools.restore_checkpoint(
            driver, session_id, snapshot.name, folder, "exact"
        )
        outcomes.append(
            RepositoryRestore(
                folder,
                True,
                f"Its files are back as they were; the state before is saved as {detail}.",
                checkpoint=snapshot.name,
                saved_as=detail,
            )
            if done
            else RepositoryRestore(folder, False, f"Its files could not be restored. {detail}")
        )
    return outcomes


async def rewind_conversation(
    state: Any, record: SessionRecord, kept_turns: int
) -> SessionRecord | None:
    """Remove every turn after ``kept_turns`` from the conversation (the caller holds the
    session's lock). ``record`` is the session as read under that lock."""
    session_id, org_id = record.session_id, record.tenant_org_id
    first_removed = _message_of_turn(record, kept_turns + 1)
    if first_removed is None:
        return record  # no later turn: the checklist and the plan are still the last turn's
    # First what the agent remembers: a rewind that fails here has changed nothing the person
    # sees, while the other order would leave the agent knowing turns they removed.
    transcripts = getattr(state, "transcript_store", None)
    if transcripts is not None:
        await transcripts.truncate_to_turn(session_id, org_id, kept_turns)
    compactions = getattr(state, "compaction_store", None)
    if compactions is not None:
        await compactions.delete_compactions(session_id, org_id)
    orchestrator = getattr(state, "orchestrator", None)
    if orchestrator is not None:
        await orchestrator.forget_conversation(session_id)

    def truncate(stored: SessionRecord) -> None:
        known = stored.metadata if isinstance(stored.metadata, dict) else {}
        kept = {key: value for key, value in known.items() if key not in _STALE_METADATA}
        # The database keeps the checklist in the metadata only.
        kept["checklist"] = []
        kept[REWOUND_TO_KEY] = [*rewinds_of(known), kept_turns]
        stored.metadata = kept
        stored.checklist = []
        stored.conversation_history = truncate_history(stored.conversation_history, kept_turns)

    store: SessionStoreProtocol = state.session_store
    updated = await store.mutate_session(session_id, org_id, truncate)
    if updated is not None:
        await _end_removed_work(state, record, kept_turns, first_removed.created_at)
    return updated


def truncate_history(history: Sequence[Any], up_to_turn: int | None) -> list[Any]:
    """Return the leading history that belongs to the first ``up_to_turn`` user turns.

    The cut is made *before* the next user message, so a fork never starts mid-turn with
    an assistant answer whose question was left behind.
    """
    if up_to_turn is None:
        return list(history)
    seen_user_turns = 0
    for position, message in enumerate(history):
        if getattr(message, "role", "") == "user":
            seen_user_turns += 1
            if seen_user_turns > up_to_turn:
                return list(history[:position])
    return list(history)


def _message_of_turn(record: SessionRecord, turn: int) -> Any:
    asked = [m for m in record.conversation_history if m.role == "user"]
    return asked[turn - 1] if turn <= len(asked) else None


async def _end_removed_work(state: Any, record: SessionRecord, kept_turns: int, since: int) -> None:
    """Stop what the removed turns left running and drop their records. Each is independent: the
    conversation is already back, and one failure must not keep the others."""
    db_mgr = getattr(state, "db_manager", None)
    for name, work in (
        ("waits", _cancel_waits(getattr(state, "wait_store", None), record, since)),
        ("goal", _cancel_goal(state, record, since)),
        ("traces", _delete_traces(db_mgr, record, kept_turns)),
        (
            "subagent transcripts",
            get_subagent_transcript_store(db_mgr).delete_since(
                record.session_id, record.tenant_org_id, since
            ),
        ),
    ):
        await _best_effort(name, record.session_id, work)


async def _best_effort(name: str, session_id: str, work: Awaitable[None]) -> None:
    try:
        await work
    except Exception:
        logger.exception("Rewind of %s: its %s were not cleaned up", session_id, name)


async def _cancel_waits(waits: Any, record: SessionRecord, since: int) -> None:
    if waits is None:
        return
    for wait in await waits.list_active_waits(record.session_id, record.tenant_org_id):
        if wait.created_at >= since:
            await waits.resolve_wait(
                record.session_id, wait.id, record.tenant_org_id, status="cancelled"
            )


async def _cancel_goal(state: Any, record: SessionRecord, since: int) -> None:
    goals = getattr(state, "goal_store", None)
    if goals is None:
        return
    goal = await goals.get_goal(record.session_id, record.tenant_org_id)
    if goal is None or goal.created_at < since:
        return
    if goal.status in (GoalStatus.ACTIVE, GoalStatus.PAUSED):
        goal.status = GoalStatus.CANCELLED
        await goals.update_goal(goal)
        bus = getattr(state, "event_bus", None)
        if bus is not None:
            await publish_goal(bus, goal)


async def _delete_traces(db_mgr: Any, record: SessionRecord, kept_turns: int) -> None:
    if db_mgr is None or not getattr(db_mgr, "session_factory", None):
        return
    async with db_mgr.session(tenant_org_id=record.tenant_org_id) as session:
        await session.execute(
            delete(TurnTraceModel).where(
                TurnTraceModel.session_id == record.session_id,
                TurnTraceModel.turn_index > kept_turns,
            )
        )
        await session.commit()
