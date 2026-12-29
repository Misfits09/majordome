"""Microsoft Teams, Mattermost and Discord through ``chat_bridges`` (Slack has its own integration).

Each platform is on when its operator variables are set. Mattermost's and Discord's sockets run on
the elected leader (one reply per message whatever the number of replicas); Teams posts each activity to
``POST /v1/chat/teams/messages`` on any replica. Turns run through the same guarded pipeline as
the web app and Slack.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from collections.abc import Callable, Coroutine
from contextlib import suppress
from functools import partial
from typing import Any

from chat_bridges import BridgeCallbacks, ChatBridge, PendingGate
from chat_bridges.bridge import StopOutcome
from chat_bridges.discord import API_URL as DISCORD_API_URL
from chat_bridges.discord import DiscordPlatform
from chat_bridges.mattermost import CATCH_UP_SECONDS, MattermostPlatform
from chat_bridges.teams import TeamsPlatform
from fastapi import FastAPI

from api.bootstrap.core import CoreServices
from api.db.session import current_tenant_org_id
from api.db.store import TurnTraceStore
from api.services import chat_links
from api.services.chat_listening import catch_up_since
from api.services.chat_policy import chat_policy
from api.services.cluster import LeaderElection
from api.services.decision_answer import decision_answer_prompt
from api.services.pending_gates import pending_gates
from api.services.queued_messages import hold_for_running_turn, turn_running
from api.services.slack_link import chat_guest_id, ensure_chat_guest
from api.services.trigger_intake import claim_delivery
from api.services.waits import get_wait_store
from api.turns.gates import answer_approval, publish_question_answer, take_stored_question
from api.turns.limits import guest_platform
from api.turns.stop import subagents_left_running, withdraw_what_follows
from api.turns.tasks import run_guarded_turn
from specifications.interfaces.agent import TurnOverlay
from specifications.interfaces.chat import (
    CHAT_PLATFORMS,
    ChatMember,
    ChatPolicy,
    IncomingChatMessage,
)
from specifications.interfaces.events import EventType, organization_channel
from specifications.interfaces.session import (
    FORKED_FROM_KEY,
    PUBLIC_THREAD_KEY,
    SessionRecord,
    SessionSource,
    add_collaborators,
    earlier_requester,
    turn_author,
    who_may_stop,
)

logger = logging.getLogger(__name__)


class _Callbacks:
    """What the bridges need from the platform, bound to one organization."""

    def __init__(self, core: CoreServices, org_id: str) -> None:
        self._core = core
        self.org_id = org_id

    def _bind(self) -> None:
        current_tenant_org_id.set(self.org_id)

    async def guest(self, platform: str, tenant: str, user_id: str, name: str) -> str:
        self._bind()
        return await ensure_chat_guest(
            self._core.db_manager, self.org_id, platform, tenant, user_id, name
        )

    async def member(self, platform: str, user_id: str) -> ChatMember | None:
        self._bind()
        link = await chat_links.link_of(self._core.db_manager, self.org_id, platform, user_id)
        return ChatMember(link.member_id, link.may_publish) if link is not None else None

    async def first_delivery(self, message: IncomingChatMessage) -> bool:
        """Whether no replica has taken this message yet (a platform may send one again)."""
        if not message.message_id:
            return True
        self._bind()
        key = f"{message.conversation_id}\n{message.message_id}"
        first = await claim_delivery(
            self._core.db_manager,
            self.org_id,
            f"chat:{message.platform}",
            hashlib.sha256(key.encode()).hexdigest(),
        )
        if not first:
            logger.info("A %s message delivered again is ignored", message.platform)
        return first

    async def link(self, platform: str, user_id: str, name: str, code: str) -> str | None:
        self._bind()
        try:
            await chat_links.link_with_code(
                self._core.db_manager, self.org_id, platform, user_id, name, code
            )
        except chat_links.ChatLinkError as err:
            return str(err)
        return None

    async def discard_code(self, code: str) -> None:
        self._bind()
        await chat_links.spend_code(self._core.db_manager, self.org_id, code)

    async def unlink(self, platform: str, member_id: str) -> None:
        self._bind()
        await chat_links.unlink(self._core.db_manager, self.org_id, member_id, platform)

    async def continuing_session(
        self, message: IncomingChatMessage, fresh: str, restart: bool
    ) -> str:
        self._bind()
        return await chat_links.continuing_session(
            self._core.db_manager,
            self.org_id,
            message.platform,
            message.conversation_id,
            fresh,
            restart=restart,
            busy=self._unfinished,
            shared=not message.direct,
        )

    async def _unfinished(self, session_id: str) -> bool:
        """Whether something of the session still runs, or will resume it."""
        waits = get_wait_store(self._core.db_manager)
        if await waits.list_active_waits(session_id, self.org_id):
            return True
        return await self.still_working(session_id)

    async def _asked_by(
        self, session_id: str, message: IncomingChatMessage, *, to_stop: bool = False
    ) -> SessionRecord | None:
        """The session, when its latest turn is the message's sender's to answer (or to stop): as
        the member they are linked to, or as the platform's guest."""
        self._bind()
        record = await self._core.session_store.get_session(session_id, include_history=False)
        if record is None:
            return None
        author = turn_author(record)
        people = who_may_stop(record) if to_stop else (author,)
        if author is None:
            # Its latest turn ran before turns kept whose they are.
            with_history = await self._core.session_store.get_session(session_id)
            earlier = earlier_requester(with_history) if with_history is not None else None
            if earlier is None or earlier.chat_user_id != message.user_id:
                return None
            if earlier.then_member is None:
                return record
            people = (earlier.then_member,)
        if chat_guest_id(message.platform, message.tenant_id, message.user_id) in people:
            return record
        member = await self.member(message.platform, message.user_id)
        return record if member is not None and member.member_id in people else None

    async def asked_here(self, session_id: str, platform: str) -> bool:
        self._bind()
        record = await self._core.session_store.get_session(session_id, include_history=False)
        author = turn_author(record) if record is not None else None
        if author is None:
            return False
        if guest_platform(author) == platform:
            return True
        links = await chat_links.links_of_member(self._core.db_manager, self.org_id, author)
        return any(link.platform == platform for link in links)

    async def pending_gate(
        self, session_id: str, message: IncomingChatMessage
    ) -> PendingGate | None:
        """Read from the session's events, which every replica has, not from the replica that
        happened to show the question; after a restart, from the question's stored copy."""
        if await self._asked_by(session_id, message) is None:
            return None
        history, _ = self._core.event_bus.replay_since(session_id, 0)
        gates = pending_gates(history)
        decision = gates.decision
        if decision is None and gates.approval is None and self._core.db_manager is not None:
            decision = await TurnTraceStore(self._core.db_manager).latest_pending_decision(
                session_id, self.org_id
            )
        if decision is not None:
            return PendingGate(
                "question",
                str(decision.get("question_id") or ""),
                tuple(str(option) for option in decision.get("options") or []),
            )
        if gates.approval is not None:
            return PendingGate("approval", str(gates.approval.get("action_id") or ""))
        return None

    async def stop_turn(self, session_id: str, message: IncomingChatMessage) -> StopOutcome:
        record = await self._asked_by(session_id, message, to_stop=True)
        if record is None:
            return "nothing"
        withdrawn = await withdraw_what_follows(
            db_mgr=self._core.db_manager,
            orchestrator=self._core.orchestrator,
            event_bus=self._core.event_bus,
            waits=get_wait_store(self._core.db_manager),
            org_id=self.org_id,
            session_id=session_id,
        )
        if await turn_running(
            self._core.session_store,
            self._core.orchestrator,
            self._core.db_manager,
            self.org_id,
            session_id,
        ):
            await self._core.orchestrator.cancel_turn(session_id)
            return "running"
        return "paused" if withdrawn else "nothing"

    async def policy(self) -> ChatPolicy:
        self._bind()
        return await chat_policy(self._core.db_manager, self.org_id)

    async def known_session(self, session_id: str) -> bool:
        self._bind()
        store = self._core.session_store
        return await store.get_session(session_id, include_history=False) is not None

    async def ensure_session(
        self,
        session_id: str,
        owner: str,
        title: str,
        metadata: dict[str, Any],
        participant: str | None = None,
    ) -> str:
        self._bind()
        store = self._core.session_store
        existing = await store.get_session(session_id, include_history=False)
        # A direct chat is its owner's alone, and nobody takes part in it but them.
        joining = [participant] if participant and not metadata.get("chat_direct") else []
        if existing is not None:
            await self._join_thread(existing, metadata, joining)
            return str(existing.tenant_user_id)
        await store.create_session(
            SessionRecord(
                session_id=session_id,
                tenant_org_id=self.org_id,
                tenant_user_id=owner,
                title=title,
                source=SessionSource.CHAT,
                collaborators=[m for m in joining if m != owner],
                metadata={
                    **metadata,
                    "title_source": "auto",
                    "link_access": not metadata.get("chat_direct"),
                    "collaborators": [m for m in joining if m != owner],
                },
            )
        )
        return owner

    async def _join_thread(
        self, record: SessionRecord, metadata: dict[str, Any], joining: list[str]
    ) -> None:
        """Keep who may read the thread's session up to date: what the channel is now, and who
        took part."""
        public = bool(metadata.get(PUBLIC_THREAD_KEY))
        new = [m for m in joining if m != record.tenant_user_id and m not in record.collaborators]
        if not new and bool((record.metadata or {}).get(PUBLIC_THREAD_KEY)) == public:
            return

        def update(stored: SessionRecord) -> None:
            add_collaborators(stored, new)
            stored.metadata = {**stored.metadata, PUBLIC_THREAD_KEY: public}

        await self._core.session_store.mutate_session(record.session_id, self.org_id, update)

    async def run_turn(
        self,
        *,
        session_id: str,
        prompt: str,
        overlay: TurnOverlay,
        author_user_id: str,
        message_id: str,
    ) -> None:
        self._bind()
        core = self._core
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
        )

    async def hold_message(
        self,
        *,
        session_id: str,
        prompt: str,
        author_user_id: str,
        message_id: str,
        overlay: TurnOverlay,
    ) -> str | bool:
        self._bind()
        core = self._core
        held = await hold_for_running_turn(
            session_store=core.session_store,
            orchestrator=core.orchestrator,
            event_bus=core.event_bus,
            db_mgr=core.db_manager,
            org_id=self.org_id,
            session_id=session_id,
            prompt=prompt,
            delivery="steer",
            message_id=message_id,
            author_user_id=author_user_id,
            overlay=overlay,
        )
        return (held.reason or True) if held is not None else False

    async def submit_approval(
        self, session_id: str, gate_id: str, approved: bool, platform: str, user_id: str
    ) -> None:
        member = await self.member(platform, user_id)
        await answer_approval(
            orchestrator=self._core.orchestrator,
            session_store=self._core.session_store,
            event_bus=self._core.event_bus,
            db_mgr=self._core.db_manager,
            org_id=self.org_id,
            session_id=session_id,
            action_id=gate_id,
            approved=approved,
            decided_by=member.member_id if member is not None else f"{platform}:{user_id}",
        )

    async def submit_answer(
        self, session_id: str, question_id: str, options: list[str], text: str | None
    ) -> str | None:
        self._bind()
        carry_on: str | None = None
        try:
            await self._core.orchestrator.submit_question_answer(
                session_id=session_id,
                question_id=question_id,
                selected_options=options,
                custom_text=text,
            )
        except KeyError:
            # The turn that asked ended with its server; its question was kept.
            stored = await take_stored_question(
                self._core.db_manager, session_id, self.org_id, question_id
            )
            if stored is None:
                raise
            carry_on = decision_answer_prompt(str(stored.get("question_text") or ""), options, text)
        await publish_question_answer(self._core.event_bus, session_id, question_id, options, text)
        return carry_on

    async def stored_answer(self, session_id: str) -> str | None:
        self._bind()
        record = await self._core.session_store.get_session(session_id)
        for message in reversed(record.conversation_history if record else []):
            if message.role == "user":
                return None
            if message.role == "assistant" and message.content and not message.tool_calls:
                return message.content
        return None

    async def still_working(self, session_id: str) -> bool:
        self._bind()
        core = self._core
        # Another replica's turn reaches this one's queues only once the session is attached.
        await core.event_bus.attach(session_id)
        return await turn_running(
            core.session_store, core.orchestrator, core.db_manager, self.org_id, session_id
        )

    def bridge_callbacks(self) -> BridgeCallbacks:
        return BridgeCallbacks(
            guest=self.guest,
            member=self.member,
            first_delivery=self.first_delivery,
            link=self.link,
            discard_code=self.discard_code,
            unlink=self.unlink,
            continuing_session=self.continuing_session,
            pending_gate=self.pending_gate,
            asked_here=self.asked_here,
            stop_turn=self.stop_turn,
            left_running=partial(subagents_left_running, self._core.db_manager, self.org_id),
            policy=self.policy,
            known_session=self.known_session,
            ensure_session=self.ensure_session,
            run_turn=self.run_turn,
            hold_message=self.hold_message,
            submit_approval=self.submit_approval,
            submit_answer=self.submit_answer,
            stored_answer=self.stored_answer,
            still_working=self.still_working,
            event_bus=self._core.event_bus,
            org_id=self.org_id,
            web_base_url=os.getenv("MAJORDOME_PUBLIC_URL", ""),
        )


class ChatBridges:
    """The configured chat platforms; ``stop`` ends their listeners."""

    def __init__(self) -> None:
        self.teams: ChatBridge | None = None
        self.mattermost: ChatBridge | None = None
        self.discord: ChatBridge | None = None
        # The organization they all work for.
        self.org_id = ""
        self._tasks: list[asyncio.Task[None]] = []

    def configured(self) -> tuple[str, ...]:
        """The platforms that are on."""
        return tuple(name for name in CHAT_PLATFORMS if getattr(self, name) is not None)

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


def _listed(variable: str) -> frozenset[str]:
    """A comma-separated operator list."""
    return frozenset(v.strip() for v in os.getenv(variable, "").split(",") if v.strip())


def start_chat_bridges(app: FastAPI, core: CoreServices) -> ChatBridges:
    bridges = ChatBridges()
    org_id = (
        os.getenv("CHAT_BRIDGE_ORG_ID") or os.getenv("MAJORDOME_WEBHOOK_ORG_ID") or "default_org"
    )
    bridges.org_id = org_id
    callbacks = _Callbacks(core, org_id).bridge_callbacks()
    if (app_id := os.getenv("TEAMS_APP_ID")) and (password := os.getenv("TEAMS_APP_PASSWORD")):
        teams = TeamsPlatform(
            app_id,
            password,
            tenant_id=os.getenv("TEAMS_TENANT_ID", "").strip(),
            allowed_tenants=_listed("TEAMS_ALLOWED_TENANT_IDS"),
        )
        bridges.teams = ChatBridge(teams, callbacks)
    if (url := os.getenv("MATTERMOST_URL")) and (token := os.getenv("MATTERMOST_BOT_TOKEN")):
        platform = MattermostPlatform(url, token)
        bridges.mattermost = ChatBridge(platform, callbacks)
        bridges._tasks.append(
            asyncio.create_task(_listen_mattermost(core, platform, bridges.mattermost))
        )
    if discord_token := os.getenv("DISCORD_BOT_TOKEN"):
        discord = DiscordPlatform(
            discord_token,
            guild_ids=_listed("DISCORD_GUILD_IDS"),
            api_url=os.getenv("DISCORD_API_URL") or DISCORD_API_URL,
        )
        bridges.discord = ChatBridge(discord, callbacks)
        bridges._tasks.append(asyncio.create_task(_listen_discord(core, discord, bridges.discord)))
    if bridges.configured():
        bridges._tasks.append(asyncio.create_task(_follow_sessions(core, bridges)))
    app.state.chat_bridges = bridges
    return bridges


async def _follow_sessions(core: CoreServices, bridges: ChatBridges) -> None:
    """Post the turns no chat message started (a wait that ended, a pull request's review, a
    queued message) in the thread of their session, from one replica."""
    followed: dict[str, asyncio.Task[None]] = {}
    # Sessions whose next turn began while the last one was still being posted.
    again: set[str] = set()

    async def show(session_id: str) -> None:
        record = await core.session_store.get_session(
            session_id, bridges.org_id, include_history=False
        )
        metadata = record.metadata if record is not None else None
        # A fork answers no thread, but one made by an earlier release still names its original's.
        if not isinstance(metadata, dict) or FORKED_FROM_KEY in metadata:
            return
        platform = str(metadata.get("chat_platform") or "")
        bridge = getattr(bridges, platform, None) if platform in CHAT_PLATFORMS else None
        if bridge is not None:
            await core.event_bus.attach(session_id)
            await bridge.follow(session_id, metadata)

    async def show_quietly(session_id: str) -> None:
        try:
            await show(session_id)
        except Exception:
            logger.exception("Could not show the turn of %s in its thread", session_id)
        finally:
            if session_id in again:
                again.discard(session_id)
                followed[session_id] = asyncio.create_task(show_quietly(session_id))
            else:
                followed.pop(session_id, None)

    async def listen() -> None:
        current_tenant_org_id.set(bridges.org_id)
        channel = organization_channel(bridges.org_id)
        await core.event_bus.attach(channel)
        queue, close = core.event_bus.open_queue(channel, maxsize=0)
        try:
            while True:
                event = await queue.get()
                session_id = str(event.payload.get("session_id") or "")
                if not (
                    session_id
                    and event.event_type is EventType.SESSION_UPDATED
                    and event.payload.get("is_processing")
                ):
                    continue
                if session_id in followed:
                    again.add(session_id)
                else:
                    followed[session_id] = asyncio.create_task(show_quietly(session_id))
        finally:
            close()

    await _lead(core, "chat-follow", listen)


async def _lead(
    core: CoreServices, name: str, listen: Callable[[], Coroutine[Any, Any, None]]
) -> None:
    """Listen on one replica at a time, or here when there is only this one."""

    async def nothing() -> None:
        return None

    if core.cluster_dsn:
        await LeaderElection(core.cluster_dsn, name).run(listen, nothing)
    else:
        await listen()


async def _listen_mattermost(
    core: CoreServices, platform: MattermostPlatform, bridge: ChatBridge
) -> None:
    # Threads whose first message is being answered, and has no stored session yet.
    starting: set[str] = set()
    org_id = bridge.callbacks.org_id

    async def works_in(channel: str, root: str) -> bool:
        thread = IncomingChatMessage(platform.name, channel, root, "", "", "", "")
        session_id = bridge.session_id_of(thread)
        # Read from the store: a restart or another replica's leadership forgets nothing.
        current_tenant_org_id.set(org_id)
        if not (await bridge.callbacks.policy()).answers_in(channel, direct=False):
            return False
        if session_id in starting:
            return True
        record = await core.session_store.get_session(session_id, org_id, include_history=False)
        metadata = (record.metadata or {}) if record is not None else {}
        return (
            metadata.get("chat_conversation_id") == channel
            and metadata.get("chat_thread_id") == root
        )

    async def on_message(message: IncomingChatMessage) -> None:
        session_id = bridge.session_id_of(message)
        starting.add(session_id)
        try:
            await bridge.deliver(message)
        finally:
            starting.discard(session_id)

    async def listen() -> None:
        # With a database, a message is taken once whatever replica sees it: the one that takes
        # over can safely fetch what was posted while nobody listened.
        since = await catch_up_since(core.db_manager, org_id, platform.name, CATCH_UP_SECONDS)
        await platform.listen(on_message, works_in, since)

    await _lead(core, "chat-mattermost", listen)


async def _listen_discord(
    core: CoreServices, platform: DiscordPlatform, bridge: ChatBridge
) -> None:
    async def on_message(message: IncomingChatMessage) -> None:
        await bridge.deliver(message)

    async def listen() -> None:
        await platform.listen(on_message)

    await _lead(core, "chat-discord", listen)
