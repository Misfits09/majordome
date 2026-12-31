"""Embedded Slack Socket Mode assistant: dependency wiring and its background listener."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from functools import partial
from typing import Any

from agent_core.context import current_execution_ctx
from fastapi import FastAPI
from sandbox_driver.blobs import read_bytes
from slack_assistant.assistant import SlackAssistant
from slack_assistant.bot import ClassifyRequest, FollowUpRequest, RouteDecision, SlackBot
from slack_assistant.config import SlackAssistantSettings
from slack_assistant.health import SlackConnectionError
from slack_assistant.policy import SlackOrgPolicy
from slack_assistant.state import ClassifyFn

from api.bootstrap.core import CoreServices
from api.db.session import DatabaseSessionManager, current_tenant_org_id
from api.services.artifacts import get_artifact_store
from api.services.audit import AuditService
from api.services.budgets import BudgetService
from api.services.cluster import STEADY_SECONDS, LeaderElection, retry_delay
from api.services.decision_answer import decision_answer_prompt
from api.services.default_agent import resolve_default_agent
from api.services.input_requests import DirectInputRequests
from api.services.memberships import member_display_name
from api.services.mission_delivery import mission_store
from api.services.missions import MissionStore
from api.services.personas import list_personas
from api.services.queued_messages import hold_for_running_turn
from api.services.quota import SlackWorkspaceQuotaService
from api.services.slack_bot_status import (
    REPORT_SECONDS,
    UNREADABLE_TOKENS,
    observe,
    report,
    report_failure,
)
from api.services.slack_bots import (
    SlackBotRecord,
    SlackBotStore,
    SlackTokens,
    runtime_bot,
)
from api.services.slack_connection import member_slack_token
from api.services.slack_limits import slack_policy
from api.services.slack_link import (
    ensure_slack_guest,
    find_member,
    linked_slack_user,
    member_may_write,
    slack_guest_id,
    workspace_org,
)
from api.services.slack_mission_binding import bind_mission
from api.services.slack_private_threads import SqlPrivateThreads
from api.services.slack_routing import classify_follow_up, classify_slack_message
from api.services.waits import WaitStoreProtocol, get_wait_store
from api.turns.context import TurnSelection
from api.turns.gates import _forget_pending_decisions, answer_approval, take_stored_question
from api.turns.stop import subagents_left_running, withdraw_what_follows
from api.turns.tasks import run_guarded_turn
from api.turns.waits import checks_of_head
from specifications.interfaces.agent import TurnOverlay
from specifications.interfaces.automation import SlackBinding
from specifications.interfaces.events import EventType, SessionEvent
from specifications.interfaces.llm import ModelScope

logger = logging.getLogger(__name__)


@dataclass
class SlackRuntime:
    """One bot's assistant, the task that keeps its socket open, and the configuration it
    was started with (a change restarts it)."""

    assistant: SlackAssistant
    task: asyncio.Task[None]
    fingerprint: str = ""

    async def stop(self) -> None:
        if not self.task.done():
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        logger.info("Shutting down Slack Assistant Socket Mode...")
        await self.assistant.close()


RESYNC_SECONDS = 30.0
# Deprecated: bots are configured in the cockpit. Listed in the start-up warning when set.
_DEPRECATED_ENV = (
    "SLACK_BOT_TOKEN",
    "SLACK_APP_TOKEN",
    "SLACK_TEAM_ID",
    "SLACK_DEFAULT_ORG_ID",
    "SLACK_DM_POLICY",
    "SLACK_OUTBOUND_CHANNELS",
    "SLACK_ALLOWED_TOOLS",
    "SLACK_WEB_BASE_URL",
)


class SlackBotManager:
    """Runs one assistant per enabled bot of every organization.

    Every replica runs the same set (each learns its bot's identity), and per-bot leader
    election keeps one socket per bot across replicas. A change made in the cockpit restarts
    the bot at once on the replica that saved it, and within ``RESYNC_SECONDS`` elsewhere.
    """

    def __init__(
        self,
        app: FastAPI,
        core: CoreServices,
        bot_store: SlackBotStore,
        owner_db: DatabaseSessionManager | None = None,
        settings: SlackAssistantSettings | None = None,
    ) -> None:
        self._app = app
        self._core = core
        self._bot_store = bot_store
        self._owner_db = owner_db
        self._settings = settings or SlackAssistantSettings()
        self._callbacks = _SlackCallbacks(
            core, getattr(app.state, "wait_store", None), lambda: mission_store(app)
        )
        self._runtimes: dict[str, SlackRuntime] = {}
        self._lock = asyncio.Lock()
        self._resync: asyncio.Task[None] | None = None

    def all(self) -> list[SlackAssistant]:
        return [r.assistant for r in self._runtimes.values()]

    def for_org(self, org_id: str) -> list[SlackAssistant]:
        return [a for a in self.all() if a.bot is not None and a.bot.org_id == org_id]

    def start(self) -> None:
        _warn_about_deprecated_env()
        self._resync = asyncio.create_task(self._resync_forever())

    async def on_github_event(self, org_id: str, session_id: str, event: dict[str, Any]) -> None:
        """Bring the pull request cards of a session's Slack thread up to date (CI, merge)."""
        for assistant in self.for_org(org_id):
            try:
                checks = partial(checks_of_head, self._app)
                if await assistant.update_pull_request_cards(session_id, org_id, event, checks):
                    return
            except Exception as err:
                logger.warning("Pull request card update failed for %s: %s", session_id, err)

    async def sync(self) -> None:
        """Start new bots, restart changed ones and stop removed or disabled ones. A bot that
        cannot start is reported to its administrators and keeps no other one from starting."""
        async with self._lock:
            enabled = await self._bot_store.enabled_bots(self._owner_db)
            wanted = {record.id: (record, tokens) for record, tokens in enabled.ready}
            unreadable = {record.id: record for record in enabled.unreadable}
            for bot_id in list(self._runtimes):
                runtime = self._runtimes[bot_id]
                if bot_id in unreadable and not runtime.task.done():
                    continue  # It runs on the tokens it was started with.
                found = wanted.get(bot_id)
                if (
                    found is None
                    or runtime.task.done()
                    or runtime.fingerprint != _fingerprint(*found)
                ):
                    await self._stop_locked(bot_id)
            for record in unreadable.values():
                if record.id not in self._runtimes:
                    await report_failure(
                        self._bot_store, record.org_id, record.id, UNREADABLE_TOKENS
                    )
            for bot_id, (record, tokens) in wanted.items():
                if bot_id in self._runtimes:
                    continue
                try:
                    self._start_locked(record, tokens)
                except Exception as err:
                    logger.exception("Slack bot %s could not be started", bot_id)
                    await report_failure(
                        self._bot_store,
                        record.org_id,
                        bot_id,
                        f"Its configuration cannot be used ({type(err).__name__}).",
                    )

    async def stop(self) -> None:
        if self._resync is not None:
            self._resync.cancel()
            with suppress(asyncio.CancelledError):
                await self._resync
        async with self._lock:
            for bot_id in list(self._runtimes):
                await self._stop_locked(bot_id)
        if self._owner_db is not None:
            await self._owner_db.close()

    async def _resync_forever(self) -> None:
        while True:
            try:
                await self.sync()
            except Exception as err:
                logger.warning("Slack bot synchronisation failed: %s", err)
            await asyncio.sleep(RESYNC_SECONDS)

    def _start_locked(self, record: SlackBotRecord, tokens: SlackTokens) -> None:
        assistant = _build_assistant(
            self._app,
            self._core,
            self._settings,
            bot=runtime_bot(record, tokens),
            classify_fn=self._callbacks.classify,
            callbacks=self._callbacks,
        )
        task = asyncio.create_task(
            _listen(assistant, self._core.cluster_dsn, self._bot_store, record)
        )
        self._runtimes[record.id] = SlackRuntime(assistant, task, _fingerprint(record, tokens))
        logger.info("Started Slack bot %s (@%s)", record.id, record.handle or record.name)

    async def _stop_locked(self, bot_id: str) -> None:
        runtime = self._runtimes.pop(bot_id, None)
        if runtime is not None:
            await runtime.stop()


def _fingerprint(record: SlackBotRecord, tokens: SlackTokens) -> str:
    """What a running bot depends on: any change restarts it (tokens only as a hash)."""
    state = json.dumps(vars(record), sort_keys=True, default=str) + tokens.bot_token
    return hashlib.sha256((state + tokens.app_token).encode()).hexdigest()


def _warn_about_deprecated_env() -> None:
    present = [name for name in _DEPRECATED_ENV if os.getenv(name)]
    if present:
        logger.warning(
            "Deprecated Slack environment variables are set and ignored: %s. Configure Slack "
            "bots in Settings > Slack instead.",
            ", ".join(present),
        )


def start_slack(
    app: FastAPI, core: CoreServices, settings: SlackAssistantSettings
) -> SlackBotManager:
    """Run the organizations' Slack bots. Listing every organization's bots crosses tenants,
    so it reads on the schema-owner connection like the other cross-tenant jobs."""
    bot_store = SlackBotStore(core.db_manager)
    owner_db = (
        DatabaseSessionManager.for_maintenance(core.database_url)
        if core.db_manager is not None
        else None
    )
    manager = SlackBotManager(app, core, bot_store, owner_db, settings)
    app.state.slack_bot_store = bot_store
    app.state.slack_bot_manager = manager
    app.state.github_event_listeners = [
        *getattr(app.state, "github_event_listeners", []),
        manager.on_github_event,
    ]
    manager.start()
    return manager


def _build_assistant(
    app: FastAPI,
    core: CoreServices,
    settings: SlackAssistantSettings | None = None,
    bot: SlackBot | None = None,
    classify_fn: ClassifyFn | None = None,
    callbacks: _SlackCallbacks | None = None,
) -> SlackAssistant:
    callbacks = callbacks or _SlackCallbacks(
        core, getattr(app.state, "wait_store", None), lambda: mission_store(app)
    )
    assistant = SlackAssistant(
        orchestrator=core.orchestrator,
        settings=settings,
        sandbox_driver=core.sandbox_driver,
        tool_registry=core.tool_registry,
        session_store=core.session_store,
        db_manager=core.db_manager,
        event_bus=core.event_bus,
        run_turn_fn=callbacks.run_turn,
        hold_message_fn=callbacks.hold_message,
        bind_tenant_fn=callbacks.bind_tenant,
        resolve_workspace_org_fn=callbacks.workspace_org,
        resolve_user_fn=callbacks.resolve_user,
        guest_user_fn=callbacks.guest_user,
        member_name_fn=callbacks.member_name,
        resolve_agent_fn=callbacks.resolve_agent,
        member_token_fn=callbacks.member_slack_token,
        bind_mission_fn=callbacks.bind_mission,
        # Unauthenticated Slack is bounded before any turn starts and ingests files
        # through the same attachment pipeline as the web cockpit.
        quota_gate=SlackWorkspaceQuotaService(
            db_manager=core.db_manager, spend=callbacks.workspace_over_limit
        ),
        ingest_attachment_fn=core.attachment_service.store_bytes,
        resolve_slack_policy_fn=lambda org_id: callbacks.resolve_policy(org_id, bot),
        audit_fn=callbacks.audit,
        read_file_bytes_fn=callbacks.read_sandbox_file,
        list_artifacts_fn=get_artifact_store(core.db_manager).list_artifacts,
        answer_stored_question_fn=callbacks.answer_stored_question,
        clear_stored_question_fn=callbacks.clear_stored_question,
        answer_approval_fn=callbacks.answer_approval,
        slack_user_fn=callbacks.slack_user_of,
        bot=bot,
        classify_fn=classify_fn,
        follow_up_fn=callbacks.classify_follow_up,
        stop_session_fn=callbacks.stop_session,
        member_writes_fn=callbacks.member_writes,
        left_running_fn=callbacks.left_running,
        private_thread_store=(
            SqlPrivateThreads(core.db_manager) if core.db_manager is not None else None
        ),
    )
    assistant.direct_requests = DirectInputRequests(app.state)
    return assistant


# How soon a bot that connected, or lost its connection, is shown as such.
STATUS_CHECK_SECONDS = 2.0
FIRST_RETRY_SECONDS = 5.0


async def _listen(
    assistant: SlackAssistant,
    cluster_dsn: str | None,
    store: SlackBotStore,
    record: SlackBotRecord,
) -> None:
    """Keep the bot connected for as long as it is enabled: a listener that fails is reported to
    the bot's administrators and started again, later and later."""

    async def connect() -> None:
        reporter = asyncio.create_task(_report_connection(assistant, store, record))
        try:
            await assistant.start_socket_mode()
        except Exception as err:
            error = assistant.connection_error or f"The listener failed ({type(err).__name__})."
            await report_failure(store, record.org_id, record.id, error)
            raise
        finally:
            reporter.cancel()
            with suppress(asyncio.CancelledError):
                await reporter

    lock_key = f"slack:{record.id}"
    failures = 0
    while True:
        started = time.monotonic()
        try:
            if cluster_dsn:
                # Every replica learns the bot's identity, as any of them runs its turns; only the
                # leader holds its socket, otherwise each event would be answered once per replica.
                if not await assistant.authenticate():
                    raise SlackConnectionError(assistant.connection_error)
                logger.info(
                    "Slack bot %s connects on its elected leader (%s).", record.id, lock_key
                )
                await LeaderElection(cluster_dsn, lock_key).run(connect, assistant.stop_socket_mode)
            else:
                logger.info("Connecting Slack bot %s.", record.id)
                await connect()
        except SlackConnectionError as err:
            logger.warning("Slack bot %s is not connected: %s", record.id, err)
            await report_failure(store, record.org_id, record.id, str(err))
        except Exception:
            logger.exception("The listener of Slack bot %s failed", record.id)
        with suppress(Exception):
            await assistant.stop_socket_mode()
        failures = 1 if time.monotonic() - started >= STEADY_SECONDS else failures + 1
        await asyncio.sleep(retry_delay(failures, FIRST_RETRY_SECONDS))


async def _report_connection(
    assistant: SlackAssistant, store: SlackBotStore, record: SlackBotRecord
) -> None:
    """Report the bot's state from the replica that connects it: when it changes, and often enough
    for the others to know it still holds."""
    shown: tuple[str, str] | None = None
    reported_at = 0.0
    while True:
        await asyncio.sleep(STATUS_CHECK_SECONDS)
        status = await observe(assistant)
        due = time.monotonic() - reported_at >= REPORT_SECONDS
        if due or (status.state, status.error) != shown:
            await report(store, record.org_id, record.id, status)
            shown, reported_at = (status.state, status.error), time.monotonic()


class _SlackCallbacks:
    """The platform services the assistant calls back into, bound to one set of core services."""

    def __init__(
        self,
        core: CoreServices,
        wait_store: WaitStoreProtocol | None = None,
        missions: Callable[[], MissionStore] | None = None,
    ) -> None:
        self._core = core
        self._wait_store = wait_store or get_wait_store(core.db_manager)
        # The app's mission store when there is one (without a database it holds the missions).
        self._missions = missions or (lambda: MissionStore(core.db_manager))
        self._audit_service = AuditService(core.db_manager)

    @staticmethod
    def bind_tenant(org_id: str) -> None:
        """Scope this task's database access to the Slack workspace's organization."""
        current_tenant_org_id.set(org_id)

    async def classify(self, request: ClassifyRequest) -> RouteDecision | None:
        """Route a message with the bot's classifier (billed to the bot's organization)."""
        return await classify_slack_message(
            self._core.orchestrator.gateway,
            request,
            self._core.db_manager,
            default_model=self._core.orchestrator.default_model,
        )

    async def classify_follow_up(self, request: FollowUpRequest) -> RouteDecision | None:
        """Whether a thread reply without a mention is for the bot (billed like routing)."""
        return await classify_follow_up(
            self._core.orchestrator.gateway,
            request,
            self._core.db_manager,
            default_model=self._core.orchestrator.default_model,
        )

    async def stop_session(self, session_id: str) -> int:
        """Withdraw what would start a stopped session again: its queued messages and its
        open waits. How many of either there were."""
        core = self._core
        record = await core.session_store.get_session(session_id, include_history=False)
        if record is None:
            return 0
        return await withdraw_what_follows(
            db_mgr=core.db_manager,
            orchestrator=core.orchestrator,
            event_bus=core.event_bus,
            waits=self._wait_store,
            org_id=record.tenant_org_id,
            session_id=session_id,
        )

    async def resolve_user(
        self, slack_user_id: str, email: str | None, org_id: str
    ) -> tuple[str, str] | None:
        """The Majordome member linked to a Slack user, within the workspace's own org."""
        try:
            return await find_member(self._core.db_manager, slack_user_id, org_id, email)
        except Exception as err:
            logger.warning("Error resolving slack user %s: %s", slack_user_id, err)
            return None

    async def member_name(self, org_id: str, member_id: str) -> str:
        """The name App Home shows for a linked member, instead of their id."""
        try:
            return await member_display_name(self._core.db_manager, org_id, member_id)
        except Exception as err:
            logger.info("No name for member %s: %s", member_id, err)
            return ""

    async def left_running(self, session_id: str) -> list[str]:
        record = await self._core.session_store.get_session(session_id, include_history=False)
        if record is None:
            return []
        return await subagents_left_running(self._core.db_manager, record.tenant_org_id, session_id)

    async def member_writes(self, org_id: str, member_id: str) -> bool:
        """A role that cannot be read lets nothing be published."""
        try:
            return await member_may_write(self._core.db_manager, org_id, member_id)
        except Exception as err:
            logger.warning("Could not read the role of %s: %s", member_id, err)
            return False

    async def guest_user(self, org_id: str, team_id: str, slack_user_id: str | None) -> str:
        """The guest member that owns what an unlinked Slack user (or a shared thread) starts."""
        return await ensure_slack_guest(self._core.db_manager, org_id, team_id, slack_user_id)

    async def member_slack_token(self, org_id: str, member_id: str) -> str | None:
        """The member's connected Slack token, for a read of their own session's turn."""
        return await member_slack_token(self._core.db_manager, org_id, member_id)

    async def bind_mission(
        self, org_id: str, member_id: str, mission_id: str, binding: SlackBinding, bind: bool
    ) -> str:
        """Bind or unbind a mission to a channel on behalf of the person who ran the command."""
        return await bind_mission(
            self._core.db_manager, self._missions(), org_id, member_id, mission_id, binding, bind
        )

    async def workspace_over_limit(self, org_id: str, team_id: str) -> bool:
        """Whether a block spend limit on this Slack workspace has no room left."""
        budgets = getattr(self._core.orchestrator.gateway, "budget_guard", None)
        if not isinstance(budgets, BudgetService):
            return False
        status = await budgets.status(
            ModelScope(org_id=org_id, user_id=slack_guest_id(team_id, None))
        )
        return any(
            item.limit.mode == "block"
            and item.limit.subject_kind == "slack_workspace"
            and item.remaining_usd <= 0
            for item in status.limits
        )

    async def workspace_org(self, team_id: str) -> str | None:
        return await workspace_org(self._core.db_manager, team_id)

    async def hold_message(
        self,
        *,
        session_id: str,
        prompt: str,
        author_user_id: str,
        message_id: str,
        overlay: TurnOverlay,
    ) -> str | bool:
        """Hand a Slack message sent while a turn of its session runs to that turn (steering).

        It is stored durably first, so no restart or replica loses it; the running turn takes
        it at its next step and answers once, in the thread it already shows. One that arrives
        as the turn ends is started as the next turn, which the bot's delivery shows.
        """
        core = self._core
        record = await core.session_store.get_session(session_id, include_history=False)
        if record is None:
            return False
        held = await hold_for_running_turn(
            session_store=core.session_store,
            orchestrator=core.orchestrator,
            event_bus=core.event_bus,
            db_mgr=core.db_manager,
            org_id=record.tenant_org_id,
            session_id=session_id,
            prompt=prompt,
            delivery="steer",
            message_id=message_id,
            author_user_id=author_user_id,
            overlay=overlay,
        )
        return (held.reason or True) if held is not None else False

    async def resolve_agent(self, org_id: str, user_id: str, name: str) -> str | None:
        """The id of the agent named ``name`` (or with that id) that the member may use."""
        wanted = name.strip().lower()
        try:
            personas = await list_personas(self._core.db_manager, org_id, user_id)
        except Exception as err:
            logger.warning("Could not list the agents of %s: %s", user_id, err)
            return None
        return next(
            (
                p.id
                for p in personas
                if p.enabled is not False and wanted in (p.id.lower(), p.name.lower())
            ),
            None,
        )

    async def run_turn(
        self,
        *,
        session_id: str,
        prompt: str,
        overlay: TurnOverlay,
        author_user_id: str,
        message_id: str | None = None,
        reasoning_effort: str | None = None,
        agent_id: str | None = None,
    ) -> None:
        """Run a Slack message through the same guarded turn the web cockpit uses. A shortcut's
        effort and agent are the turn's choices, resolved and checked like the web app's."""
        core = self._core
        if not agent_id and not overlay.default_agent_id:
            overlay = await self._with_member_default(session_id, overlay, author_user_id)
        await run_guarded_turn(
            session_id=session_id,
            prompt=prompt,
            message_id=message_id,
            orchestrator=core.orchestrator,
            event_bus=core.event_bus,
            driver=core.sandbox_driver,
            registry=core.tool_registry,
            store=core.session_store,
            git_engine=core.git_engine,
            db_mgr=core.db_manager,
            author_user_id=author_user_id,
            attachment_service=core.attachment_service,
            concurrency_gate=core.concurrency_gate,
            session_locks=core.session_locks,
            overlay=overlay,
            reasoning_effort=reasoning_effort,
            selection=TurnSelection(agent_id=agent_id) if agent_id else None,
        )

    async def _with_member_default(
        self, session_id: str, overlay: TurnOverlay, requester_id: str
    ) -> TurnOverlay:
        """A direct message to a bot without an agent (of its own, or routed) runs the
        requester's default agent (``default_agent``), unless the session already has one."""
        record = await self._core.session_store.get_session(session_id, include_history=False)
        metadata = record.metadata if record is not None else {}
        if record is None or not metadata.get("slack_is_dm") or metadata.get("agent_id"):
            return overlay
        choice = await resolve_default_agent(
            self._core.db_manager, record.tenant_org_id, requester_id
        )
        return replace(overlay, default_agent_id=choice.agent_id) if choice.agent_id else overlay

    async def answer_stored_question(
        self, session_id: str, question_id: str, options: list[str], text: str | None
    ) -> str | None:
        """Continue a Slack thread whose turn died while it waited for an answer."""
        core = self._core
        record = await core.session_store.get_session(session_id, include_history=False)
        if record is None:
            return None
        stored = await take_stored_question(
            core.db_manager, session_id, record.tenant_org_id, question_id
        )
        if stored is None:
            return None
        await core.event_bus.publish(
            SessionEvent(
                session_id=session_id,
                event_type=EventType.DECISION_SUBMITTED,
                payload={
                    "question_id": question_id,
                    "selected_options": options,
                    "custom_text": text,
                },
            )
        )
        return decision_answer_prompt(
            str(stored.get("question_text") or "your question"), options, text
        )

    async def slack_user_of(self, org_id: str, member_id: str) -> str | None:
        """Who a member or a workspace guest is in Slack; None for someone it does not know."""
        if member_id.startswith("slack:"):
            # ``slack:<team>:<user>``; a workspace's own guest (``slack:<team>``) is nobody.
            parts = member_id.split(":", 2)
            return parts[2] if len(parts) == 3 else None
        return await linked_slack_user(self._core.db_manager, org_id, member_id)

    async def answer_approval(
        self,
        session_id: str,
        action_id: str,
        approved: bool,
        slack_user_id: str,
        team_id: str,
        member_id: str | None,
    ) -> None:
        """A click on an approval's buttons, recorded as the member it is, else as their guest."""
        core = self._core
        record = await core.session_store.get_session(session_id, include_history=False)
        if record is None:
            raise KeyError(f"Session {session_id} does not exist")
        await answer_approval(
            orchestrator=core.orchestrator,
            session_store=core.session_store,
            event_bus=core.event_bus,
            db_mgr=core.db_manager,
            org_id=record.tenant_org_id,
            session_id=session_id,
            action_id=action_id,
            approved=approved,
            decided_by=member_id or slack_guest_id(team_id, slack_user_id),
        )

    async def clear_stored_question(self, session_id: str, org_id: str) -> None:
        """Clear any pending question for this session in the database."""
        await _forget_pending_decisions(self._core.db_manager, session_id, org_id)

    async def read_sandbox_file(self, session_id: str, path: str) -> bytes:
        return await read_bytes(self._core.sandbox_driver, session_id, path)

    async def resolve_policy(self, org_id: str, bot: SlackBot | None = None) -> SlackOrgPolicy:
        """The org's Slack policy (the ``slack`` settings), with the bot's overrides as a
        preset: a key the organization locked keeps the organization's value."""
        if bot is None:
            return await slack_policy(self._core.db_manager, org_id)
        return await slack_policy(self._core.db_manager, org_id, bot.id, bot.policy)

    async def audit(self, event_type: str, payload: dict[str, Any]) -> None:
        ctx = current_execution_ctx.get()
        await self._audit_service.record(
            "tool_call",
            org_id=ctx.tenant_org_id if ctx else "default_org",
            session_id=ctx.session_id if ctx else None,
            actor_user_id=ctx.tenant_user_id if ctx else None,
            tool_name=event_type,
            result_summary=str(payload)[:500],
            metadata=payload,
        )
