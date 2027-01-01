"""The attributes every part of the Slack assistant shares.

``SlackAssistant`` is assembled from mixins (toolset, gates, admission, turn stream), each in
its own module. They all read the same collaborators and per-process caches, declared once
here so the type checker can follow them; ``SlackAssistant.__init__`` assigns them.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from agent_core.tools.registry import ToolRegistry
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp, AsyncAssistant

from slack_assistant.bot import ClassifyRequest, FollowUpRequest, RouteDecision, SlackBot
from slack_assistant.caches import BoundedCache
from slack_assistant.config import SlackAssistantSettings
from slack_assistant.file_ingestion import FileDownloader
from slack_assistant.guardrails import FailureTracker, WorkspaceQuotaGate
from slack_assistant.health import EventDeduplicator, SocketHealth
from slack_assistant.policy import SlackOrgPolicy
from slack_assistant.ratelimit import BoundedRateLimiter
from specifications.interfaces.agent import AgentOrchestratorProtocol
from specifications.interfaces.automation import SlackBinding
from specifications.interfaces.events import EventBusProtocol
from specifications.interfaces.sandbox import SandboxDriverProtocol
from specifications.interfaces.session import SessionRecord, SessionStoreProtocol

if TYPE_CHECKING:
    from slack_assistant.private_threads import PrivateThread

RunTurnFn = Callable[..., Awaitable[None]]
HoldMessageFn = Callable[..., Awaitable[str | bool]]
# The classifier's decision for a message, or None when it could not decide (the router's
# fallback applies).
ClassifyFn = Callable[[ClassifyRequest], Awaitable[RouteDecision | None]]
# Whether a thread reply without a mention asks the bot for something (``RESPOND``/``IGNORE``),
# or None when the classifier could not decide (the reply is then left to the others).
FollowUpFn = Callable[[FollowUpRequest], Awaitable[RouteDecision | None]]
# (session id) -> how many queued messages were withdrawn; also closes the session's open
# waits, so nothing restarts the work the person stopped.
StopSessionFn = Callable[[str], Awaitable[int]]


class SlackAssistantState:
    settings: SlackAssistantSettings
    orchestrator: AgentOrchestratorProtocol
    sandbox_driver: SandboxDriverProtocol | None
    tool_registry: ToolRegistry | None
    quota_gate: WorkspaceQuotaGate | None
    event_bus: EventBusProtocol | None
    session_store: SessionStoreProtocol | None
    db_manager: Any
    resolve_user_fn: Callable[..., Any] | None
    app: AsyncApp
    assistant: AsyncAssistant
    handler: AsyncSocketModeHandler | None

    bot_user_id: str | None
    bot_user_name: str | None
    team_name: str | None
    team_id: str | None
    enterprise_id: str | None

    _clock: Callable[[], float]
    _ingest_attachment_fn: Callable[..., Any] | None
    _file_downloader: FileDownloader | None
    _run_turn_fn: RunTurnFn | None
    # (session, prompt, author, message id) -> whether a running turn's queue kept the message.
    _hold_message_fn: HoldMessageFn | None
    _bind_tenant_fn: Callable[[str], None] | None
    _member_name_fn: Callable[[str, str], Awaitable[str]] | None
    _resolve_agent_fn: Callable[[str, str, str], Awaitable[str | None]] | None
    _resolve_workspace_org_fn: Callable[[str], Awaitable[str | None]] | None
    # (org id, member id) -> the member's connected Slack user token, or None.
    _member_token_fn: Callable[[str, str], Awaitable[str | None]] | None
    # (org id, member id, mission id, the channel, bind/unbind) -> the answer for the person;
    # the API layer holds who may bind what.
    _bind_mission_fn: Callable[[str, str, str, SlackBinding, bool], Awaitable[str]] | None
    _resolve_slack_policy_fn: Callable[[str], Awaitable[SlackOrgPolicy]] | None
    _audit_fn: Callable[[str, dict[str, Any]], Awaitable[None]] | None
    _read_file_bytes_fn: Callable[[str, str], Awaitable[bytes]] | None
    # (session id, question id, chosen options, free text) -> the prompt that continues the
    # work, or None when no such question is stored (it was answered, or never existed).
    _answer_stored_question_fn: (
        Callable[[str, str, list[str], str | None], Awaitable[str | None]] | None
    )
    _clear_stored_question_fn: Callable[[str, str], Awaitable[None]] | None
    _answer_approval_fn: Callable[[str, str, bool, str, str, str | None], Awaitable[None]] | None
    # (organization, member or guest id) -> who that is in Slack, None for nobody there.
    _slack_user_fn: Callable[[str, str], Awaitable[str | None]] | None

    _last_policies: BoundedCache[str, SlackOrgPolicy]
    _gate_owners: BoundedCache[str, tuple[str, str | None]]
    _background: set[asyncio.Task[Any]]
    _active_turns: set[str]
    _question_options: BoundedCache[str, list[str]]
    _channel_kinds: BoundedCache[str, str]
    _left_running_fn: Callable[[str], Awaitable[list[str]]] | None
    # Turns their requester stopped from Slack, and who stopped them.
    _stopped_by: BoundedCache[str, str]
    # The sessions whose events this replica shows in a thread.
    _watchers: dict[str, asyncio.Task[None]]
    # Turns stopped for another reason (their request was edited or deleted): what to say.
    _stop_notices: BoundedCache[str, str]
    # Assistant threads ("channel:thread") -> the channel the person is viewing.
    _viewing_channels: OrderedDict[str, str]
    _rate_counters: dict[str, int]
    _user_rate_limiter: BoundedRateLimiter | None
    _channel_rate_limiter: BoundedRateLimiter | None
    _failures: FailureTracker
    # Slack's view of a person, and the (channel, thread) of a session.
    _slack_user_cache: BoundedCache[str, dict[str, Any]]
    _session_meta: BoundedCache[str, tuple[str, str]]
    bot: SlackBot | None
    _classify_fn: ClassifyFn | None
    _follow_up_fn: FollowUpFn | None
    _stop_session_fn: StopSessionFn | None
    _slack_api_ready: bool
    _dedupe: EventDeduplicator
    _health: SocketHealth
    _watchdog: asyncio.Task[None] | None

    # Implemented by SlackAssistant itself; declared so the mixins can call them.
    async def _session_record(self, session_id: str) -> SessionRecord | None:
        raise NotImplementedError

    async def _asker_of(self, record: SessionRecord) -> str | None:
        raise NotImplementedError

    async def _linked_member(
        self, slack_user_id: str, org_id: str, org_policy: SlackOrgPolicy
    ) -> tuple[str, str] | None:
        raise NotImplementedError

    def _awaiting_requesters(self, session_id: str) -> set[str | None]:
        raise NotImplementedError

    def _bind_tenant(self, org_id: str) -> None:
        raise NotImplementedError

    # Implemented by the direct requests mixin.
    async def _may_answer_directly(
        self, gate_id: str, session_id: str, slack_user: str, team_id: str
    ) -> bool | None:
        raise NotImplementedError

    async def _answer_directly(
        self,
        session_id: str,
        question_id: str,
        options: list[str],
        custom_text: str | None,
        body: dict[str, Any],
    ) -> bool | None:
        raise NotImplementedError

    async def _workspace_org(self, team_id: str) -> str:
        raise NotImplementedError

    @property
    def bot_name(self) -> str:
        raise NotImplementedError

    def _listens_to(self, event: dict[str, Any]) -> bool:
        raise NotImplementedError

    async def _report_stop(self, view: Any) -> bool:
        raise NotImplementedError

    async def _set_session_status(self, channel_id: str, thread_ts: str, status: str) -> None:
        raise NotImplementedError

    async def _request_refusal(self, user_id: str, team_id: str) -> str | None:
        raise NotImplementedError

    async def _load_org_policy(self, org_id: str) -> SlackOrgPolicy:
        raise NotImplementedError

    def _session_link(self, org_policy: SlackOrgPolicy, session_id: str) -> str | None:
        raise NotImplementedError

    def _web_base(self, org_policy: SlackOrgPolicy) -> str:
        raise NotImplementedError

    # Implemented by the private threads mixin; declared so the gates can call it.
    async def _private_thread_at(
        self, channel_id: str, thread_ts: str, team_id: str
    ) -> PrivateThread | None:
        raise NotImplementedError

    async def _dm_session_thread(self, channel_id: str, thread_ts: str, team_id: str) -> str:
        raise NotImplementedError

    async def _remember_continued_dm(
        self,
        org_id: str,
        *,
        channel_id: str,
        thread_ts: str,
        key_ts: str,
        session_id: str,
        user_id: str,
    ) -> None:
        raise NotImplementedError

    async def _ask_in_private_thread(
        self, thread: PrivateThread, text: str, *, team_id: str | None, **request: Any
    ) -> None:
        raise NotImplementedError

    # Implemented by the gates mixin; declared so edits and deletions can call it.
    async def _is_working(self, session_id: str) -> bool:
        raise NotImplementedError

    async def _stop_theirs(self, session_id: str, user: str) -> bool:
        raise NotImplementedError

    async def _left_running_note(self, *session_ids: str) -> str:
        raise NotImplementedError

    async def _stopped_for_good(self, session_id: str) -> str:
        raise NotImplementedError

    # Implemented by the entry points mixin; declared so a stop can call it.
    async def _running_in(self, org_id: str, channel_id: str) -> list[str]:
        raise NotImplementedError

    # Implemented by the toolset mixin; declared so the directory tools can call them.
    async def _current_slack_context(self) -> tuple[str, str] | None:
        raise NotImplementedError

    async def _outbound_channel_allowed(self, channel_id: str) -> bool:
        raise NotImplementedError

    async def _bot_is_member(self, channel_id: str) -> bool:
        raise NotImplementedError

    # Implemented by the read access mixin; declared so the entrypoints can call it.
    async def _channel_info(self, channel: str) -> dict[str, Any]:
        raise NotImplementedError

    async def _conversation_kind(self, channel: str) -> str | None:
        raise NotImplementedError

    async def _is_public_channel(self, channel: str) -> bool:
        raise NotImplementedError

    async def _resolve_slack_user_name(self, user_id: str) -> str:
        raise NotImplementedError

    def _thread_say(self, channel_id: str) -> Any:
        raise NotImplementedError

    async def process_incoming_request(
        self,
        channel_id: str,
        thread_ts: str,
        raw_text: str,
        say_fn: Callable[..., Any],
        status_fn: Callable[..., Any] | None = None,
        user_id: str | None = None,
        channel_type: str | None = None,
        team_id: str | None = None,
        files: list[dict[str, Any]] | None = None,
        ephemeral_fn: Callable[..., Any] | None = None,
        message_ts: str | None = None,
        session_thread_ts: str | None = None,
        private_thread: PrivateThread | None = None,
        edited_from: str | None = None,
        delivery: str = "",
    ) -> None:
        raise NotImplementedError

    def get_session_id(
        self, channel_id: str, thread_ts: str, private_for: str | None = None
    ) -> str:
        """The thread's session id (Docker-name safe). Each bot has its own sessions, so two
        bots answering in one thread never share a conversation; a private request gets the
        requester's own session, which nobody else in the thread can reach."""
        sanitized_ts = thread_ts.replace(".", "_")
        bot = getattr(self, "bot", None)
        prefix = f"slack_{bot.session_key}_" if bot is not None else "slack_"
        suffix = f"_{private_for}" if private_for else ""
        return f"{prefix}{channel_id}_{sanitized_ts}{suffix}"
