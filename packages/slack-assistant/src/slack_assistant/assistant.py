"""Native Slack Assistant integration using 100% Socket Mode and Slack Bolt."""

import asyncio
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from agent_core.context_policy import NOT_IN_WORKSPACE
from agent_core.permissions import SLACK_READ_TOOLSET
from agent_core.tools.registry import ToolRegistry
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp, AsyncAssistant
from slack_bolt.context.ack.async_ack import AsyncAck
from slack_bolt.context.respond.async_respond import AsyncRespond
from slack_bolt.context.save_thread_context.async_save_thread_context import (
    AsyncSaveThreadContext,
)
from slack_bolt.context.say.async_say import AsyncSay
from slack_bolt.context.set_status.async_set_status import AsyncSetStatus
from slack_bolt.context.set_suggested_prompts.async_set_suggested_prompts import (
    AsyncSetSuggestedPrompts,
)
from slack_bolt.context.set_title.async_set_title import AsyncSetTitle
from slack_bolt.request.async_request import AsyncBoltRequest
from slack_bolt.request.payload_utils import is_other_message_sub_event_in_assistant_thread
from slack_bolt.response import BoltResponse as AsyncBoltResponse
from slack_sdk.http_retry.builtin_async_handlers import (
    AsyncConnectionErrorRetryHandler,
    AsyncRateLimitErrorRetryHandler,
    AsyncServerErrorRetryHandler,
)
from slack_sdk.socket_mode.async_client import AsyncBaseSocketModeClient
from slack_sdk.web.async_client import AsyncWebClient

from slack_assistant.admission import (
    Requester,
    SlackAdmissionMixin,
    turn_limits,
)
from slack_assistant.block_kit import (
    CUSTOM_ACTION_ID,
    QUESTION_CHECKBOXES_ACTION_ID,
    QUESTION_OTHER_ACTION_ID,
    QUESTION_OTHER_CALLBACK_ID,
    QUESTION_SUBMIT_ACTION_ID,
)
from slack_assistant.bot import SlackBot
from slack_assistant.caches import PROFILE_TTL_SECONDS, BoundedCache
from slack_assistant.cards import (
    FOLLOWUP_ACTION_ID,
    OPEN_SESSION_ACTION_ID,
    RETRY_ACTION_ID,
    SHARE_ACTION_ID,
)
from slack_assistant.config import SlackAssistantSettings
from slack_assistant.delivery import SlackDeliveryMixin
from slack_assistant.direct_requests import SlackDirectRequestsMixin
from slack_assistant.entrypoints import SlackEntrypointsMixin
from slack_assistant.failures import slack_error_code
from slack_assistant.file_ingestion import (
    FileDownloader,
    SlackHttpFileDownloader,
    extract_uploaded_files,
    ingest_slack_files,
    missing_files_note,
    needs_lookup,
    unreadable_files,
)
from slack_assistant.gates import SlackGatesMixin
from slack_assistant.guardrails import (
    PLATFORM_FAILURES,
    FailureTracker,
    WorkspaceQuotaGate,
    failure_scope,
)
from slack_assistant.handover import answer_key, request_id, start_posts
from slack_assistant.health import (
    EventDeduplicator,
    SlackConnectionError,
    SocketHealth,
    connection_problem,
)
from slack_assistant.people import confirmed_email
from slack_assistant.policy import (
    ALL_CHANNEL_TYPES,
    LAST_POLICY_SECONDS,
    RULES_UNREADABLE,
    SlackOrgPolicy,
)
from slack_assistant.private_threads import (
    UNAVAILABLE_NOTICE,
    InMemoryPrivateThreads,
    PrivateThread,
    PrivateThreadStore,
    SlackPrivateThreadsMixin,
)
from slack_assistant.pull_requests import SlackPullRequestMixin
from slack_assistant.ratelimit import BoundedRateLimiter
from slack_assistant.refusals import failure_notice
from slack_assistant.revisits import (
    LAST_REQUEST_KEY,
    SlackRevisitsMixin,
    edit_notice,
    remember_request,
)
from slack_assistant.routing import ROUTE_KEY, Routing, SlackRoutingMixin
from slack_assistant.shortcuts import Shortcuts, clean_mention_text, parse_shortcuts
from slack_assistant.state import (
    ClassifyFn,
    FollowUpFn,
    HoldMessageFn,
    RunTurnFn,
    SlackAssistantState,
    StopSessionFn,
)
from slack_assistant.stream import TurnStream
from slack_assistant.toolset import SlackToolsetMixin
from slack_assistant.turn_stream import TurnOutcome, TurnView
from specifications.interfaces.agent import (
    AgentOrchestratorProtocol,
    TurnOverlay,
)
from specifications.interfaces.automation import SlackBinding
from specifications.interfaces.events import EventBusProtocol
from specifications.interfaces.llm import AttachmentRef
from specifications.interfaces.sandbox import SandboxDriverProtocol
from specifications.interfaces.session import (
    PUBLIC_THREAD_KEY,
    SPEAKER_PREFIX,
    SessionArtifact,
    SessionRecord,
    SessionSource,
    SessionStoreProtocol,
    add_collaborators,
)

logger = logging.getLogger(__name__)

UNKNOWN_CHANNEL_KIND = (
    "I could not check what kind of conversation this is, and your organization lets me answer "
    "in some kinds only. Invite me to the channel, or try again in a moment."
)

# Every Slack Web API call is bounded: a hung call must not hold a turn's reply.
SLACK_API_TIMEOUT_SECONDS = 30


@dataclass(frozen=True)
class _Admitted:
    """A request that passed admission: who it is for and under which policy it runs."""

    prompt: str
    # The request as the person wrote it, without the speaker attribution: what titles use.
    title_text: str
    # Whose failed turns in a row pause further ones (``guardrails.failure_scope``).
    failure_scope: str
    is_dm: bool
    session_user_id: str
    session_org_id: str
    majordome_user_id: str
    org_policy: SlackOrgPolicy
    sandbox_image: str = ""
    team_id: str = ""
    workspace_org: str = ""
    majordome_org_id: str = ""
    # Private response mode: only the requester sees the work and the answer.
    private: bool = False
    # The requester is a member who linked their Slack account (not a guest).
    linked: bool = False
    # That member's role only reads.
    read_only: bool = False
    # What the message asked for with shortcuts (``!deep``, ``!repo``...).
    shortcuts: Shortcuts | None = None
    message_ts: str = ""
    # The text before an edit; set only when this request is an edit of an earlier one.
    edited_from: str | None = None
    # What the agent is told of the message's files when it has none of them.
    missing_files: str = ""

    @property
    def runs_as_member(self) -> bool:
        """The session acts as the linked requester (a DM or their private request)."""
        return self.linked and self.session_user_id == self.majordome_user_id

    @property
    def publishes_as_member(self) -> bool:
        """A linked member of the thread's organization asking in a workspace-owned thread:
        they may publish under their own identity, each publication approved by them."""
        return (
            self.linked and not self.runs_as_member and self.majordome_org_id == self.session_org_id
        )

    @property
    def requester(self) -> Requester:
        return Requester(
            owns_session=self.runs_as_member,
            publishes_as=self.majordome_user_id if self.publishes_as_member else None,
            read_only=self.read_only,
        )


class SlackAssistant(
    SlackEntrypointsMixin,
    SlackToolsetMixin,
    SlackGatesMixin,
    SlackAdmissionMixin,
    SlackRoutingMixin,
    SlackRevisitsMixin,
    SlackPullRequestMixin,
    SlackPrivateThreadsMixin,
    SlackDeliveryMixin,
    SlackDirectRequestsMixin,
    SlackAssistantState,
):
    """
    Manages Slack Assistant lifecycle, Socket Mode connection, Block Kit rendering,
    and bidirectional session mapping to Docker sandbox workspaces.
    """

    def __init__(
        self,
        orchestrator: AgentOrchestratorProtocol,
        settings: SlackAssistantSettings | None = None,
        sandbox_driver: SandboxDriverProtocol | None = None,
        tool_registry: ToolRegistry | None = None,
        session_store: SessionStoreProtocol | None = None,
        db_manager: Any = None,
        event_bus: EventBusProtocol | None = None,
        run_turn_fn: RunTurnFn | None = None,
        hold_message_fn: HoldMessageFn | None = None,
        bind_tenant_fn: Callable[[str], None] | None = None,
        resolve_workspace_org_fn: Callable[[str], Awaitable[str | None]] | None = None,
        resolve_user_fn: Callable[..., Any] | None = None,
        guest_user_fn: Callable[[str, str, str | None], Awaitable[str]] | None = None,
        member_name_fn: Callable[[str, str], Awaitable[str]] | None = None,
        resolve_agent_fn: Callable[[str, str, str], Awaitable[str | None]] | None = None,
        member_token_fn: Callable[[str, str], Awaitable[str | None]] | None = None,
        bind_mission_fn: Callable[[str, str, str, SlackBinding, bool], Awaitable[str]]
        | None = None,
        resolve_slack_policy_fn: Callable[[str], Awaitable[SlackOrgPolicy]] | None = None,
        audit_fn: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
        read_file_bytes_fn: Callable[[str, str], Awaitable[bytes]] | None = None,
        list_artifacts_fn: Callable[[str, str], Awaitable[Sequence[SessionArtifact]]] | None = None,
        answer_stored_question_fn: Callable[
            [str, str, list[str], str | None], Awaitable[str | None]
        ]
        | None = None,
        clear_stored_question_fn: Callable[[str, str], Awaitable[None]] | None = None,
        answer_approval_fn: Callable[[str, str, bool, str, str, str | None], Awaitable[None]]
        | None = None,
        slack_user_fn: Callable[[str, str], Awaitable[str | None]] | None = None,
        quota_gate: WorkspaceQuotaGate | None = None,
        clock: Callable[[], float] | None = None,
        ingest_attachment_fn: Callable[..., Any] | None = None,
        file_downloader: FileDownloader | None = None,
        app: AsyncApp | None = None,
        handler: AsyncSocketModeHandler | None = None,
        bot: SlackBot | None = None,
        classify_fn: ClassifyFn | None = None,
        follow_up_fn: FollowUpFn | None = None,
        stop_session_fn: StopSessionFn | None = None,
        private_thread_store: PrivateThreadStore | None = None,
        member_writes_fn: Callable[[str, str], Awaitable[bool]] | None = None,
        left_running_fn: Callable[[str], Awaitable[list[str]]] | None = None,
    ) -> None:
        base_settings = settings or SlackAssistantSettings()
        # A bot configured in the cockpit brings its own Slack app; the deployment's settings
        # keep only the limits the operator sets for every bot.
        self.settings: SlackAssistantSettings = (
            base_settings.model_copy(
                update={"slack_bot_token": bot.bot_token, "slack_app_token": bot.app_token}
            )
            if bot is not None
            else base_settings
        )
        self.bot: SlackBot | None = bot
        self._classify_fn: ClassifyFn | None = classify_fn
        self._follow_up_fn: FollowUpFn | None = follow_up_fn
        self._stop_session_fn: StopSessionFn | None = stop_session_fn
        self.orchestrator: AgentOrchestratorProtocol = orchestrator
        self.sandbox_driver: SandboxDriverProtocol | None = sandbox_driver
        self.tool_registry: ToolRegistry | None = tool_registry
        # Unauthenticated-path hardening: the per-workspace quota gate is
        # injected by the API layer (a package cannot import application code), the token
        # buckets are built from settings here so they exist even without the gate, and the
        # clock is injectable so tests advance time instead of sleeping.
        self.quota_gate: WorkspaceQuotaGate | None = quota_gate
        self._clock: Callable[[], float] = clock or time.time
        self._ingest_attachment_fn = ingest_attachment_fn
        self._file_downloader: FileDownloader | None = file_downloader
        # Injected by the API layer: the shared turn pipeline (the same one the web cockpit
        # uses) and the bus its events are published on. Slack only renders them.
        self.event_bus: EventBusProtocol | None = event_bus
        self._run_turn_fn = run_turn_fn
        self._hold_message_fn = hold_message_fn
        self._bind_tenant_fn = bind_tenant_fn
        self._resolve_workspace_org_fn = resolve_workspace_org_fn
        # Both are the API layer's, which owns their rules: a member's connected token, and
        # binding a channel to a mission (who may change it, the binding and its audit entry).
        # So is whether a member's role lets them change anything.
        (
            self._member_token_fn,
            self._bind_mission_fn,
            self._member_writes_fn,
            # (session): the background subagents a stop left running, by name.
            self._left_running_fn,
        ) = (member_token_fn, bind_mission_fn, member_writes_fn, left_running_fn)
        # Who may answer each pending question/approval: (session id, requesting Slack user).
        self._last_policies: BoundedCache[str, SlackOrgPolicy] = BoundedCache(
            self._clock, ttl_seconds=LAST_POLICY_SECONDS
        )
        self._gate_owners: BoundedCache[str, tuple[str, str | None]] = BoundedCache(self._clock)
        self._background: set[asyncio.Task[Any]] = set()
        # Injected by the API layer: the organization's Slack policy, read for each message and
        # each tool call that depends on it.
        self._resolve_slack_policy_fn = resolve_slack_policy_fn
        # Injected by the API layer: durable audit for outbound Slack actions.
        self._audit_fn = audit_fn
        # Reads a sandbox file for upload (screenshots); injected by the API layer.
        self._read_file_bytes_fn = read_file_bytes_fn
        self._list_artifacts_fn = list_artifacts_fn
        self._answer_stored_question_fn = answer_stored_question_fn
        # ``answer_approval_fn``: (session, approval, yes or no, Slack user, team, the member
        # they are linked to), audited.
        # ``slack_user_fn``: (organization, member or guest id) -> who that is in Slack, None
        # for nobody there.
        self._clear_stored_question_fn, self._answer_approval_fn, self._slack_user_fn = (
            clear_stored_question_fn,
            answer_approval_fn,
            slack_user_fn,
        )
        self._active_turns: set[str] = set()
        self._init_delivery()
        self._init_conversation_state(private_thread_store)
        self._rate_counters: dict[str, int] = {
            "rate_limit_user_denied": 0,
            "rate_limit_channel_denied": 0,
            "rate_limit_admitted": 0,
        }
        self._user_rate_limiter: BoundedRateLimiter | None = (
            BoundedRateLimiter(
                capacity=float(self.settings.slack_user_turns_per_minute),
                refill_per_second=float(self.settings.slack_user_turns_per_minute) / 60.0,
            )
            if self.settings.slack_user_turns_per_minute > 0
            else None
        )
        self._channel_rate_limiter: BoundedRateLimiter | None = (
            BoundedRateLimiter(
                capacity=float(self.settings.slack_channel_turns_per_minute),
                refill_per_second=float(self.settings.slack_channel_turns_per_minute) / 60.0,
            )
            if self.settings.slack_channel_turns_per_minute > 0
            else None
        )
        self._failures = FailureTracker(
            threshold=self.settings.slack_max_consecutive_failures,
            cooldown_seconds=self.settings.slack_failure_cooldown_seconds,
        )
        self.session_store: SessionStoreProtocol | None = session_store
        self.db_manager: Any = db_manager
        self.resolve_user_fn: Callable[..., Any] | None = resolve_user_fn
        # (org, team, Slack user or None for the workspace) -> the guest member that owns
        # what an unlinked user, or a shared channel thread, starts.
        self.guest_user_fn = guest_user_fn
        # (org, member id) -> the member's name, for App Home.
        self._member_name_fn = member_name_fn
        # (org, member, agent name or id) -> the id of that agent if the member may use it.
        self._resolve_agent_fn = resolve_agent_fn

        self._slack_user_cache: BoundedCache[str, dict[str, Any]] = BoundedCache(
            self._clock, ttl_seconds=PROFILE_TTL_SECONDS
        )
        self._session_meta: BoundedCache[str, tuple[str, str]] = BoundedCache(self._clock)
        self._slack_api_ready: bool = False
        self.bot_user_id: str | None = None
        self.bot_user_name: str | None = None
        self.team_name: str | None = None
        self.team_id: str | None = None
        self.enterprise_id: str | None = None

        bot_token = self.settings.slack_bot_token or "xoxb-test-placeholder"
        self.app: AsyncApp = app or AsyncApp(
            client=AsyncWebClient(
                token=bot_token,
                timeout=SLACK_API_TIMEOUT_SECONDS,
                # Slack answers 429 with a Retry-After under load (a busy thread's updates);
                # a dropped connection or a 5xx is worth one more try before giving up.
                retry_handlers=[
                    AsyncRateLimitErrorRetryHandler(max_retry_count=2),
                    AsyncConnectionErrorRetryHandler(max_retry_count=1),
                    AsyncServerErrorRetryHandler(max_retry_count=1),
                ],
            )
        )
        self.assistant: AsyncAssistant = AsyncAssistant()
        self.handler: AsyncSocketModeHandler | None = handler

        self._dedupe = EventDeduplicator(clock=self._clock)
        self._health = SocketHealth()
        self._watchdog = None
        self._register_handlers()
        self._register_entrypoints()
        self._register_slack_context_tools()
        self._go_live()

    def _init_conversation_state(self, private_threads: PrivateThreadStore | None) -> None:
        """Who stopped which turn and why, continued direct messages, the private DM threads,
        and the channel each assistant thread is viewing."""
        self._private_threads: PrivateThreadStore = private_threads or InMemoryPrivateThreads()
        # Read when the stopped turn ends, moments later.
        self._stopped_by: BoundedCache[str, str] = BoundedCache(self._clock, ttl_seconds=600)
        self._stop_notices: BoundedCache[str, str] = BoundedCache(self._clock, ttl_seconds=600)
        # The options of the questions asked here: a click names them by index.
        self._question_options: BoundedCache[str, list[str]] = BoundedCache(self._clock)
        self._dm_threads: OrderedDict[tuple[str, str], tuple[str, float]] = OrderedDict()
        self._viewing_channels: OrderedDict[str, str] = OrderedDict()
        # What kind of conversation each channel is, asked of Slack and kept a while.
        self._channel_kinds: BoundedCache[str, str] = BoundedCache(self._clock, ttl_seconds=300)

    # -- Slack toolset: discovery + outbound ------------------------------------------

    def _register_handlers(self) -> None:
        """Register Slack Bolt Assistant listeners, mention events, and action gates."""
        self._register_middleware()
        self._register_assistant_panel()
        self._register_message_events()
        self._register_gate_actions()
        self._register_error_handler()
        # Ahead of the assistant, which acknowledges these in its direct message threads and
        # drops them: an edited request is to run again, a deleted one to stop.
        self.app.use(self._edited_or_deleted_in_assistant_thread)
        self.app.assistant(self.assistant)

    async def _edited_or_deleted_in_assistant_thread(
        self, req: AsyncBoltRequest, next_: Callable[[], Awaitable[Any]]
    ) -> AsyncBoltResponse | None:
        body = req.body if isinstance(req.body, dict) else {}
        handlers = {
            "message_changed": self._on_message_changed,
            "message_deleted": self._on_message_deleted,
        }
        event = body.get("event") or {}
        handle = handlers.get(str(event.get("subtype")))
        if handle is None or not is_other_message_sub_event_in_assistant_thread(body):
            await next_()
            return None

        async def run() -> None:
            try:
                await handle(event)
            except Exception:
                logger.exception("Could not act on a %s in a DM thread", event.get("subtype"))

        # Acknowledged now: the edited request may run for minutes.
        task = asyncio.create_task(run())
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return AsyncBoltResponse(status=200, body="")

    def _register_middleware(self) -> None:
        @self.app.middleware
        async def drop_redelivered_events(
            req: AsyncBoltRequest, next_: Callable[[], Awaitable[Any]]
        ) -> AsyncBoltResponse | None:
            # Slack redelivers an event whose acknowledgement came late; handling it twice
            # would answer twice. Commands, shortcuts and clicks carry a unique trigger id.
            body = req.body if isinstance(req.body, dict) else {}
            key = body.get("event_id") or body.get("trigger_id")
            self._health.event_seen(self._clock())
            if key and not self._dedupe.first_time(str(key)):
                self._health.redelivered_events += 1
                return AsyncBoltResponse(status=200, body="")
            await next_()
            return None

    def _register_assistant_panel(self) -> None:
        @self.assistant.thread_started
        async def handle_thread_started(
            say: AsyncSay,
            set_suggested_prompts: AsyncSetSuggestedPrompts,
            event: dict[str, Any],
        ) -> None:
            thread_ts = event.get("thread_ts") or event.get("ts", "")
            await say(
                text=(
                    "Hello! I'm your Majordome coding assistant. "
                    "I have access to your repositories and an isolated sandbox. "
                    "What are we building or fixing today?"
                ),
                thread_ts=thread_ts,
            )
            await set_suggested_prompts(
                prompts=[
                    {
                        "title": "Run test suite",
                        "message": "Run the project test suite and report any failures",
                    },
                    {
                        "title": "Fix open issue",
                        "message": "Investigate and resolve the latest open GitHub issue",
                    },
                    {
                        "title": "Explain architecture",
                        "message": "Give me a high-level overview of this codebase",
                    },
                ],
                thread_ts=thread_ts,
            )

    def _register_message_events(self) -> None:
        @self.assistant.thread_context_changed
        async def handle_context_changed(
            save_thread_context: AsyncSaveThreadContext, event: dict[str, Any]
        ) -> None:
            context = (event.get("assistant_thread") or {}).get("context") or {}
            await save_thread_context(context)
            self._remember_viewing(event, context)

        @self.assistant.user_message
        async def handle_user_message(
            say: AsyncSay,
            set_status: AsyncSetStatus,
            set_title: AsyncSetTitle,
            event: dict[str, Any],
        ) -> None:
            channel_id = event.get("channel", "")
            thread_ts = event.get("thread_ts") or event.get("ts", "")
            text = event.get("text", "")
            user_id = event.get("user", "")
            channel_type = event.get("channel_type")
            if await self._on_private_thread_message(event):
                return
            if not self.should_respond_to_thread_message(text, channel_type, user_id):
                return
            if not self._answers_direct_messages():
                return
            if await self._stop_from_message(event, addressed=True):
                return
            await self._title_thread(set_title, channel_id, thread_ts, text)
            await self.process_incoming_request(
                channel_id=channel_id,
                thread_ts=thread_ts,
                raw_text=text,
                say_fn=say,
                status_fn=set_status,
                user_id=user_id,
                channel_type=channel_type,
                team_id=event.get("team") or event.get("team_id"),
                files=event.get("files"),
                message_ts=event.get("ts"),
            )

        @self.app.event("app_mention")
        async def handle_app_mention(
            say: AsyncSay,
            event: dict[str, Any],
            context: dict[str, Any],
        ) -> None:
            channel_id = event.get("channel", "")
            thread_ts = event.get("thread_ts") or event.get("ts", "")
            text = event.get("text", "")
            user_id = event.get("user", "")
            # Slack's mention event does not say what kind of channel it is.
            channel_type = event.get("channel_type")
            if await self._stop_from_message(event, addressed=True):
                return
            status_fn = context.get("set_status")
            if not status_fn and thread_ts:
                status_fn = AsyncSetStatus(
                    client=self.app.client,
                    channel_id=channel_id,
                    thread_ts=thread_ts,
                )
            await self.process_incoming_request(
                channel_id=channel_id,
                thread_ts=thread_ts,
                raw_text=text,
                say_fn=say,
                status_fn=status_fn,
                user_id=user_id,
                channel_type=channel_type,
                team_id=event.get("team") or event.get("team_id"),
                files=event.get("files"),
                message_ts=event.get("ts"),
            )

        @self.app.event("message")
        async def handle_message(
            say: AsyncSay,
            event: dict[str, Any],
            context: dict[str, Any],
        ) -> None:
            subtype = event.get("subtype")
            if subtype == "message_changed":
                await self._on_message_changed(event)
            elif subtype == "message_deleted":
                await self._on_message_deleted(event)
            # Ignore messages from bots or system subtypes to avoid loops. A person's message
            # with a file (an image, a log) arrives as ``file_share``: it is theirs to answer.
            elif not event.get("bot_id") and subtype in (None, "", "file_share"):
                await self._on_person_message(event, context, say)

    async def _on_person_message(
        self, event: dict[str, Any], context: dict[str, Any], say: AsyncSay
    ) -> None:
        """A person's message without a mention of the bot: a DM, a message in a channel the
        bot listens to, a reply in one of its threads, or a stop."""
        if event.get("channel_type") == "im":
            if await self._on_private_thread_message(event):
                return
            if self._answers_direct_messages() and not await self._stop_from_message(
                event, addressed=True
            ):
                await self._handle_event_request(event, context, say)
        elif await self._stop_from_message(event, addressed=False):
            return
        elif (self._listens_to(event) and await self._is_admitted(event)) or (
            await self._is_thread_follow_up(event)
        ):
            await self._handle_event_request(event, context, say)

    async def _is_admitted(self, event: dict[str, Any]) -> bool:
        """Whether the author of a message not addressed to the bot may use it; one who may not
        is left alone, without a notice."""
        author, team = str(event.get("user") or ""), str(event.get("team") or "")
        return await self._request_refusal(author, team) is None

    async def _request_refusal(self, user_id: str, team_id: str) -> str | None:
        org_id = await self._workspace_org(self.team_id or team_id)
        self._bind_tenant(org_id)
        return await self._refusal_for(user_id, org_id, await self._load_org_policy(org_id))

    async def _refusal_for(
        self, user_id: str | None, org_id: str, policy: SlackOrgPolicy
    ) -> str | None:
        """Why no turn starts for this person, or None when one may."""
        if not policy.readable:
            return RULES_UNREADABLE
        return await self._outsider_refusal(user_id, org_id, policy)

    def _answers_direct_messages(self) -> bool:
        return self.bot is None or self.bot.respond_in_dms

    def _listens_to(self, event: dict[str, Any]) -> bool:
        """A new message (not a thread reply) in a channel the bot listens to, without a
        mention of the bot (a mention arrives as ``app_mention``)."""
        if self.bot is None or event.get("channel", "") not in self.bot.listen_channels:
            return False
        if event.get("thread_ts") and event.get("thread_ts") != event.get("ts"):
            return False
        return not (self.bot_user_id and f"<@{self.bot_user_id}>" in str(event.get("text", "")))

    async def _is_thread_follow_up(self, event: dict[str, Any]) -> bool:
        """A reply, without a mention of the bot, in a channel thread where the bot already
        works, answered as the policy's ``thread_follow_ups`` says. A private session never
        continues from the public thread without a mention: what its requester writes there
        is for the others (often a summary of the private answer)."""
        thread_ts, text = str(event.get("thread_ts") or ""), str(event.get("text", ""))
        user_id = str(event.get("user") or "")
        if (
            not thread_ts
            or thread_ts == event.get("ts")
            or not user_id
            or self.session_store is None
        ):
            return False
        if self.bot_user_id and f"<@{self.bot_user_id}>" in text:
            return False  # arrives as ``app_mention``
        channel_id = str(event.get("channel", ""))
        org_id = await self._workspace_org(str(event.get("team") or self.team_id or ""))
        self._bind_tenant(org_id)
        if not await self._session_record(self.get_session_id(channel_id, thread_ts)):
            return False
        policy = await self._load_org_policy(org_id)
        return await self._answers_follow_up(
            policy,
            org_id=org_id,
            channel_id=channel_id,
            thread_ts=thread_ts,
            user_id=user_id,
            text=text,
            channel_type=event.get("channel_type"),
            is_admitted=lambda: self._is_admitted(event),
        )

    async def _handle_event_request(
        self, event: dict[str, Any], context: dict[str, Any], say: AsyncSay
    ) -> None:
        channel_id = event.get("channel", "")
        thread_ts = event.get("thread_ts") or event.get("ts", "")
        session_thread_ts = await self._session_thread_of_dm(event)
        status_fn = context.get("set_status")
        if not status_fn and thread_ts:
            status_fn = AsyncSetStatus(
                client=self.app.client, channel_id=channel_id, thread_ts=thread_ts
            )
        await self.process_incoming_request(
            channel_id=channel_id,
            thread_ts=thread_ts,
            raw_text=event.get("text", ""),
            say_fn=say,
            status_fn=status_fn,
            user_id=event.get("user", ""),
            channel_type=event.get("channel_type"),
            team_id=event.get("team") or event.get("team_id"),
            files=event.get("files"),
            message_ts=event.get("ts"),
            session_thread_ts=session_thread_ts,
        )

    async def _session_thread_of_dm(self, event: dict[str, Any]) -> str | None:
        """For a top-level direct message, the thread of the conversation it continues."""
        if event.get("channel_type") != "im" or event.get("thread_ts") or not event.get("user"):
            return None
        team = str(event.get("team") or self.team_id or "")
        policy = await self._load_org_policy(await self._workspace_org(team))
        return self._continued_dm_thread(
            str(event.get("channel", "")),
            str(event["user"]),
            str(event.get("ts") or ""),
            policy.dm_continue_minutes,
        )

    def _remember_viewing(self, event: dict[str, Any], context: dict[str, Any]) -> None:
        thread = event.get("assistant_thread") or {}
        key = f"{thread.get('channel_id', '')}:{thread.get('thread_ts', '')}"
        viewing = str(context.get("channel_id") or "")
        if viewing:
            self._viewing_channels[key] = viewing
            while len(self._viewing_channels) > 5000:
                self._viewing_channels.popitem(last=False)

    async def _title_thread(
        self, set_title: AsyncSetTitle, channel_id: str, thread_ts: str, text: str
    ) -> None:
        """Name an assistant thread after its first request (later ones keep the title)."""
        key_ts = await self._dm_session_thread(channel_id, thread_ts, "")
        if await self._session_record(self.get_session_id(channel_id, key_ts)) is not None:
            return
        title = " ".join(clean_mention_text(text).split())[:60]
        if not title:
            return
        try:
            await set_title(title)
        except Exception as err:
            logger.debug("Assistant thread title not set: %s", err)

    def _register_gate_actions(self) -> None:
        @self.app.action("approve_action")
        async def handle_approve_action(
            ack: AsyncAck, body: dict[str, Any], respond: AsyncRespond
        ) -> None:
            await ack()
            await self._resolve_approval(body, respond, approved=True)

        @self.app.action("reject_action")
        async def handle_reject_action(
            ack: AsyncAck, body: dict[str, Any], respond: AsyncRespond
        ) -> None:
            await ack()
            await self._resolve_approval(body, respond, approved=False)

        @self.app.event("agent_session_stopped")
        async def handle_agent_session_stopped(event: dict[str, Any], body: dict[str, Any]) -> None:
            await self._stop_agent_session(event, body)

        @self.app.action(SHARE_ACTION_ID)
        async def handle_share(ack: AsyncAck, body: dict[str, Any]) -> None:
            await ack()
            await self._share_private_answer(body)

        @self.app.action(
            re.compile(
                rf"^({OPEN_SESSION_ACTION_ID}|open_pull_request|"
                rf"{QUESTION_CHECKBOXES_ACTION_ID}(_\d+)?|{CUSTOM_ACTION_ID}_\d+)$"
            )
        )
        async def handle_link_or_toggle(ack: AsyncAck) -> None:
            await ack()

        @self.app.action(re.compile(r"^question_option_select"))
        async def handle_question_option(
            ack: AsyncAck, body: dict[str, Any], respond: AsyncRespond, say: AsyncSay
        ) -> None:
            await ack()
            await self._resolve_question(body, respond, say)

        self._register_question_forms()
        self._register_revisit_actions()

    def _register_question_forms(self) -> None:
        @self.app.action(QUESTION_SUBMIT_ACTION_ID)
        async def handle_question_submit(
            ack: AsyncAck, body: dict[str, Any], respond: AsyncRespond, say: AsyncSay
        ) -> None:
            await ack()
            await self._submit_checked_options(body, respond, say)

        @self.app.action(QUESTION_OTHER_ACTION_ID)
        async def handle_question_other(ack: AsyncAck, body: dict[str, Any]) -> None:
            await ack()
            await self._open_other_answer(body)

        @self.app.view(QUESTION_OTHER_CALLBACK_ID)
        async def handle_other_answer(
            ack: AsyncAck, body: dict[str, Any], view: dict[str, Any]
        ) -> None:
            await ack()
            await self._submit_other_answer(body, view)

    def _register_revisit_actions(self) -> None:
        @self.app.action(RETRY_ACTION_ID)
        async def handle_retry(ack: AsyncAck, body: dict[str, Any]) -> None:
            await ack()
            await self._retry_request(body)

        # Suggested-next-step buttons are no longer posted; those already in threads are
        # acknowledged so a click shows no error, and do nothing.
        @self.app.action(FOLLOWUP_ACTION_ID)
        async def handle_followup(ack: AsyncAck) -> None:
            await ack()

    async def _ingest_slack_attachments(
        self,
        *,
        files: list[dict[str, Any]],
        session_id: str,
        org_id: str,
        user_id: str,
        channel_id: str,
        thread_ts: str,
        is_dm: bool,
        ephemeral_fn: Callable[..., Any] | None,
        say_fn: Callable[..., Any],
    ) -> tuple[str, tuple[AttachmentRef, ...]]:
        """Download attached Slack files and delegate them to the shared service.

        Returns a note for the dynamic prompt listing where each file landed, plus the
        ingested attachments (so images reach the model as vision blocks). Over-cap files
        are reported back to the user instead of being dropped silently.
        """
        if self._ingest_attachment_fn is None:
            return "", ()
        described = await self._described_files(files)
        uploads = extract_uploaded_files({"files": described})
        downloader = self._file_downloader or SlackHttpFileDownloader(
            self.settings.slack_bot_token,
            self.settings.slack_file_download_timeout_seconds,
        )
        result = await ingest_slack_files(
            files=uploads,
            session_id=session_id,
            org_id=org_id,
            user_id=user_id,
            max_attachments=self.settings.slack_max_attachments_per_turn,
            downloader=downloader,
            ingest_attachment_fn=self._ingest_attachment_fn,
        )
        result.failures.extend(unreadable_files(described))
        if result.ignored:
            await self._send_ephemeral(
                text=(
                    f"📎 {result.ignored} attached file(s) were skipped: this workspace "
                    f"ingests at most {self.settings.slack_max_attachments_per_turn} per turn."
                ),
                channel_id=channel_id,
                user_id=user_id,
                thread_ts=thread_ts,
                is_dm=is_dm,
                ephemeral_fn=ephemeral_fn,
                fallback_say=say_fn,
            )
        for failure in result.failures:
            logger.warning("Slack attachment ingestion failed: %s", failure)
        if result.failures:
            listed = "\n".join(f"• {failure[:200]}" for failure in result.failures)
            await self._send_ephemeral(
                text=f"📎 Some attached files were not read:\n{listed}",
                channel_id=channel_id,
                user_id=user_id,
                thread_ts=thread_ts,
                is_dm=is_dm,
                ephemeral_fn=ephemeral_fn,
                fallback_say=say_fn,
            )
        missing = missing_files_note(
            result.failures, result.ignored, self.settings.slack_max_attachments_per_turn
        )
        if not result.attachments:
            return missing, ()
        lines = [
            f"- {a.name} ({a.mime}) → {a.workspace_path or NOT_IN_WORKSPACE}"
            for a in result.attachments
        ]
        note = (
            "Slack files uploaded with this message (read them from the workspace):\n"
            + "\n".join(lines)
        )
        return f"{note}\n{missing}".strip(), tuple(result.attachments)

    async def _described_files(self, files: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The message's files as Slack describes them: from a shared channel, the event may only
        name them."""
        described = []
        for number, raw in enumerate(file for file in files if isinstance(file, dict)):
            known = raw
            if needs_lookup(raw) and number < self.settings.slack_max_attachments_per_turn:
                try:
                    response = await self.app.client.files_info(file=str(raw["id"]))
                    known = {**raw, **(response.get("file") or {})}
                except Exception as err:
                    logger.warning("files.info failed: %s", slack_error_code(err) or err)
            described.append(known)
        return described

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
        """Admit one Slack message, route it, run it through the shared turn pipeline, render
        the result. ``session_thread_ts`` names the session's thread when the reply goes to
        another one (a direct message continuing the last conversation). ``private_thread``
        is the requester's DM thread a message was written in: it continues the private
        session of ``channel_id``'s thread, and is shown there. ``edited_from`` is the previous text when the message is an edit of an
        earlier request: a turn already working on it is told what changed instead of stopped.
        ``delivery`` tells apart requests made of the same message (a shortcut used twice, a
        Retry).

        Admission (channel policy, quota, rate limits), routing and rendering (spinners, Block
        Kit, chunked replies) are Slack's. The turn itself - persona, model routing, tools,
        approvals, tracing, audit, redaction, persistence - is the same pipeline the web
        cockpit uses, so a Slack session is a first-class, cockpit-visible session.
        """
        key_ts = session_thread_ts or (
            thread_ts
            if private_thread is not None
            else await self._dm_session_thread(channel_id, thread_ts, team_id or "")
        )
        admitted = await self._admit(
            channel_id=channel_id,
            thread_ts=thread_ts,
            raw_text=raw_text,
            say_fn=say_fn,
            user_id=user_id,
            channel_type=channel_type,
            team_id=team_id,
            ephemeral_fn=ephemeral_fn,
        )
        if admitted is None:
            return
        admitted = replace(admitted, message_ts=message_ts or "", edited_from=edited_from)
        await self._safely_update_status(status_fn, "Analyzing request...")
        routing = await self._route_request(
            org_id=admitted.workspace_org,
            text=admitted.title_text,
            channel_id=channel_id,
            thread_ts=thread_ts,
            user_id=user_id,
            org_policy=admitted.org_policy,
        )
        if routing is None:
            await self._safely_update_status(status_fn, "")
            return
        admitted = await self._apply_routing(
            admitted, routing, user_id, force_private=private_thread is not None
        )
        session_id = self.get_session_id(
            channel_id, key_ts, private_for=user_id if admitted.private else None
        )
        self._session_meta[session_id] = (channel_id, thread_ts)
        if admitted.is_dm and key_ts != thread_ts:
            await self._remember_continued_dm(
                admitted.workspace_org,
                channel_id=channel_id,
                thread_ts=thread_ts,
                key_ts=key_ts,
                session_id=session_id,
                user_id=user_id or "",
            )
        await self._ensure_session_record(
            session_id=session_id,
            admitted=admitted,
            channel_id=channel_id,
            thread_ts=thread_ts,
            slack_user_id=user_id,
            route=routing.route,
        )
        view = (
            await self._private_view(
                session_id,
                admitted,
                channel_id=channel_id,
                thread_ts=thread_ts,
                channel_type=channel_type,
                user_id=user_id,
                private_thread=private_thread,
            )
            if admitted.private and user_id
            else TurnView(
                session_id=session_id,
                channel_id=channel_id,
                thread_ts=thread_ts,
                requester_slack_id=user_id,
                say_fn=say_fn,
                status_fn=status_fn,
                outcome=TurnOutcome(),
                link_url=self._session_link(admitted.org_policy, session_id),
                request_text=admitted.title_text,
                request_ts=admitted.message_ts,
            )
        )
        if view is not None and message_ts:
            view.message_id = request_id(session_id, user_id, message_ts, raw_text, delivery)
        if view is None:
            await self._safely_update_status(status_fn, "")
            await self._tell_in_thread(channel_id, user_id or "", thread_ts, UNAVAILABLE_NOTICE)
            return
        attachment_note, attachments = await self._attachments_for(
            files, admitted, view, ephemeral_fn
        )
        overlay = await self._build_overlay(
            channel_id=channel_id,
            thread_ts=thread_ts,
            admitted=admitted,
            attachment_note=attachment_note,
            attachments=attachments,
        )
        if attachment_note and not attachments:
            admitted = replace(admitted, missing_files=attachment_note)
        await self._run_and_report(view, admitted, overlay)

    async def _apply_routing(
        self,
        admitted: _Admitted,
        routing: Routing,
        user_id: str | None,
        *,
        force_private: bool = False,
    ) -> _Admitted:
        """The routed agent, and for a private request the requester's own session.

        ``force_private``: a message in the requester's DM thread continues their private
        session whatever a router not sticky to its route now chooses."""
        policy = admitted.org_policy
        if routing.agent_id:
            policy = replace(policy, default_agent_persona=routing.agent_id)
        private = force_private or routing.response_mode == "private"
        if not private or admitted.is_dm or not user_id:
            return replace(admitted, org_policy=policy)
        # The requester's own account when it belongs to this organization, else their guest:
        # never the workspace's shared guest, so the session is theirs alone.
        owner = (
            admitted.majordome_user_id
            if admitted.majordome_org_id == admitted.workspace_org
            else await self._guest(admitted.workspace_org, admitted.team_id, user_id)
        )
        return replace(
            admitted,
            org_policy=policy,
            private=True,
            session_user_id=owner,
            session_org_id=admitted.workspace_org,
        )

    async def _private_view(
        self,
        session_id: str,
        admitted: _Admitted,
        *,
        channel_id: str,
        thread_ts: str,
        channel_type: str | None,
        user_id: str,
        private_thread: PrivateThread | None,
    ) -> TurnView | None:
        """A private request's view: its turn is shown in the requester's DM thread, opened
        for it (or told of the new request) when it was asked in the channel. None when the
        requester cannot be messaged."""
        thread = private_thread
        if thread is None:
            thread = await self._private_thread_for(
                session_id=session_id,
                org_id=admitted.session_org_id,
                origin_channel_id=channel_id,
                origin_thread_ts=thread_ts,
                origin_channel_type=channel_type or "channel",
                user_id=user_id,
                request_text=admitted.title_text,
                request_ts=admitted.message_ts,
                announce=True,
            )
            if thread is None:
                return None
            await self._mark_taken(channel_id, admitted.message_ts)
        return TurnView(
            session_id=session_id,
            channel_id=thread.dm_channel_id,
            thread_ts=thread.dm_thread_ts,
            requester_slack_id=thread.slack_user_id,
            say_fn=self._private_thread_say(thread),
            status_fn=self._private_thread_status(thread),
            outcome=TurnOutcome(),
            link_url=self._session_link(admitted.org_policy, session_id),
            private=True,
            request_text=admitted.title_text,
            request_ts=admitted.message_ts,
        )

    async def _admit(
        self,
        *,
        channel_id: str,
        thread_ts: str,
        raw_text: str,
        say_fn: Callable[..., Any],
        user_id: str | None,
        channel_type: str | None,
        team_id: str | None,
        ephemeral_fn: Callable[..., Any] | None,
    ) -> _Admitted | None:
        """Who is asking, under which organization, and is the request allowed at all."""
        shortcuts = parse_shortcuts(clean_mention_text(raw_text))
        if shortcuts.aside:
            return None
        prompt = shortcuts.text or "Hello! How can I help you today?"
        title_text = prompt
        # The bot's own workspace: in a shared channel the event may carry its author's, whose
        # requests count against this one.
        resolved_team_id = self.team_id or team_id or self.settings.slack_team_id or ""
        is_dm = channel_type == "im"
        workspace_org = await self._workspace_org(resolved_team_id)
        org_policy = await self._load_org_policy(workspace_org)
        kind = channel_type
        if org_policy.readable and org_policy.allowed_channel_types != ALL_CHANNEL_TYPES:
            kind = kind or await self._conversation_kind(channel_id)
            if kind is not None and not org_policy.allows_channel_type(kind):
                logger.info("Ignoring message in disallowed Slack channel type %s", kind)
                return None

        async def refuse(text: str) -> None:
            await self._send_ephemeral(
                text=text,
                channel_id=channel_id,
                user_id=user_id,
                thread_ts=thread_ts,
                is_dm=is_dm,
                ephemeral_fn=ephemeral_fn,
                fallback_say=say_fn,
            )

        if kind is None and org_policy.allowed_channel_types != ALL_CHANNEL_TYPES:
            await refuse(UNKNOWN_CHANNEL_KIND)
            return None
        if refusal := await self._refusal_for(user_id, workspace_org, org_policy):
            await refuse(refusal)
            return None

        majordome_user_id, majordome_org_id, linked = await self._resolve_member(
            user_id, workspace_org, org_policy, resolved_team_id
        )
        if user_id:
            speaker_name = await self._resolve_slack_user_name(user_id)
            prompt = f"{SPEAKER_PREFIX}{speaker_name} (<@{user_id}>)] {prompt}"

        # Private DMs belong to the linked member; shared channel threads belong to the
        # workspace and never borrow a member's credentials.
        session_user_id = (
            majordome_user_id if is_dm else await self._guest(workspace_org, resolved_team_id, None)
        )
        session_org_id = majordome_org_id if is_dm else workspace_org
        self._bind_tenant(session_org_id)
        if session_org_id != workspace_org:
            org_policy = await self._load_org_policy(session_org_id)
            if not org_policy.readable:
                await refuse(RULES_UNREADABLE)
                return None

        denial = await self._pre_dispatch_guard(
            team_id=resolved_team_id,
            session_id=self.get_session_id(channel_id, thread_ts),
            org_id=session_org_id,
            user_id=user_id,
            channel_id=channel_id,
        )
        if denial is not None:
            await refuse(self._denial_text(denial))
            return None
        profile = org_policy.profile_for(channel_id)
        return _Admitted(
            prompt=prompt,
            title_text=title_text,
            failure_scope=failure_scope(
                resolved_team_id or self.get_session_id(channel_id, thread_ts), user_id, channel_id
            ),
            is_dm=is_dm,
            session_user_id=session_user_id,
            session_org_id=session_org_id,
            majordome_user_id=majordome_user_id,
            org_policy=org_policy,
            sandbox_image=profile.sandbox_image if profile and not is_dm else "",
            team_id=resolved_team_id,
            workspace_org=workspace_org,
            majordome_org_id=majordome_org_id,
            linked=linked,
            read_only=linked
            and self._member_writes_fn is not None
            and not await self._member_writes_fn(majordome_org_id, majordome_user_id),
            shortcuts=shortcuts if shortcuts.any else None,
        )

    async def _attachments_for(
        self,
        files: list[dict[str, Any]] | None,
        admitted: _Admitted,
        view: TurnView,
        ephemeral_fn: Callable[..., Any] | None,
    ) -> tuple[str, tuple[AttachmentRef, ...]]:
        if not files:
            return "", ()
        return await self._ingest_slack_attachments(
            files=files,
            session_id=view.session_id,
            org_id=admitted.session_org_id,
            user_id=admitted.session_user_id,
            channel_id=view.channel_id,
            thread_ts=view.thread_ts,
            is_dm=admitted.is_dm,
            ephemeral_fn=ephemeral_fn,
            say_fn=view.say_fn,
        )

    def _web_base(self, org_policy: SlackOrgPolicy) -> str:
        """The web app's address: the organization's, else the deployment's."""
        return (org_policy.web_base_url or self.settings.slack_web_base_url).rstrip("/")

    def _session_link(self, org_policy: SlackOrgPolicy, session_id: str) -> str | None:
        base = self._web_base(org_policy)
        return f"{base}/chat/{session_id}" if base else None

    async def _run_and_report(
        self, view: TurnView, admitted: _Admitted, overlay: TurnOverlay
    ) -> None:
        """Run the turn, its steps streamed into its reply, then post the result."""
        session_id = view.session_id
        view.org_id = admitted.session_org_id
        held_prompt = (
            admitted.prompt
            if admitted.edited_from is None
            else edit_notice(admitted.prompt, admitted.edited_from)
        )
        if admitted.missing_files:
            # A running turn takes the message without this turn's notes.
            held_prompt = f"{held_prompt}\n\n[{admitted.missing_files}]"
        if not overlay.attachments and await self._hold_if_busy(
            view, held_prompt, admitted.majordome_user_id, overlay
        ):
            return
        if self.handler is not None:
            # A workspace bound without a bot record is known only once one of its requests
            # arrives; from then on its other turns reach their threads too.
            self._start_delivery({view.org_id})
        if admitted.org_policy.live_progress and self._slack_api_ready:
            view.stream = TurnStream(
                self.app.client,
                view.channel_id,
                view.thread_ts,
                recipient_user_id=view.requester_slack_id,
                recipient_team_id=admitted.team_id or None,
                clock=self._clock,
            )
        if session_id not in self._active_turns:
            # No Slack turn runs before this one: it is the session's next at once, so deleting
            # its message stops it before its first step too.
            await self._remember_requester(session_id, view.org_id, view.requester_slack_id, view)
        self._active_turns.add(session_id)
        error: str | None = None
        shortcuts = admitted.shortcuts
        try:
            await self._run_shared_turn(
                view,
                prompt=admitted.prompt,
                overlay=overlay,
                author_user_id=admitted.majordome_user_id,
                reasoning_effort=shortcuts.reasoning_effort if shortcuts else None,
                agent_id=await self._shortcut_agent(view, admitted),
            )
            error = view.outcome.error
        except Exception as err:
            error = str(err)
            logger.error("Slack turn failed for session %s: %s", session_id, err, exc_info=True)
        finally:
            self._active_turns.discard(session_id)
            await self._safely_update_status(view.status_fn, "")
            # The legacy status call does not end an agent session; left "processing", Slack
            # keeps its working indicator (and a dead stop button) under the thread.
            await self._set_session_status(view.channel_id, view.thread_ts, "active")

        async def report(shown: TurnView) -> None:
            if await self._report_stop(shown):
                return
            if error or shown.outcome.refusal:
                await self._report_failure(shown, admitted, error)
                return
            self._failures.record_success(admitted.failure_scope)
            await self._post_result(shown, admitted.org_policy)

        shown_here = not view.carried_on and await self._post_once(
            view, answer_key(view.turn_id), report
        )
        if not shown_here and view.stream is not None:
            await view.stream.remove()

    async def _shortcut_agent(self, view: TurnView, admitted: _Admitted) -> str | None:
        """The agent ``!agent <name>`` asked for, when the requester may use it; otherwise
        they are told, and the turn runs with the thread's agent."""
        name = admitted.shortcuts.agent_name if admitted.shortcuts else None
        if not name:
            return None
        agent_id = None
        if self._resolve_agent_fn is not None:
            try:
                agent_id = await self._resolve_agent_fn(
                    admitted.session_org_id, admitted.majordome_user_id, name
                )
            except Exception as err:
                logger.warning("Could not resolve the agent %r: %s", name, err)
        if agent_id is None:
            await view.say_fn(
                text=f"I don't know an agent called *{name}* that you may use; answering with "
                "this thread's agent.",
                thread_ts=view.thread_ts,
            )
        return agent_id

    async def _report_failure(self, view: TurnView, admitted: _Admitted, error: str | None) -> None:
        """Say the turn failed, with a Retry button. A shared thread is told that it failed,
        not the raw error (paths, hosts, provider messages); its details are in the session."""
        # A refusal (a spend limit, an agent not theirs) is policy working, not a failure.
        if view.outcome.refusal is not None:
            notice = view.outcome.refusal
            footer: list[dict[str, Any]] = []
        else:
            if view.outcome.error_kind in PLATFORM_FAILURES:
                self._failures.record_failure(admitted.failure_scope, self._clock())
            notice = failure_notice(error, shared=not (admitted.is_dm or view.private))
            footer = self._summary_blocks(view, failed=True)
        if view.stream is not None:
            await view.stream.remove(failed=True)
        await view.say_fn(
            text=notice,
            blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": notice}}, *footer],
            thread_ts=view.thread_ts,
        )

    async def _thread_permalink(self, channel_id: str, thread_ts: str) -> str:
        """The thread's link in Slack, for "Open in Slack" in the web app."""
        if not self._slack_api_ready:
            return ""
        try:
            response = await self.app.client.chat_getPermalink(
                channel=channel_id, message_ts=thread_ts
            )
        except Exception as err:
            logger.debug("No permalink for %s/%s: %s", channel_id, thread_ts, err)
            return ""
        return str(response.get("permalink") or "")

    async def _report_stop(self, view: TurnView) -> bool:
        """End a turn stopped from Slack (its requester, or their edited or deleted request):
        say so, and leave "processing"."""
        stopped_by = self._stopped_by.pop(view.session_id, None)
        reason = self._stop_notices.pop(view.session_id, None)
        if stopped_by is None and reason is None:
            return False
        notice = reason or f"⏹️ Stopped by <@{stopped_by}>."
        notice = "\n".join(filter(None, [notice, await self._left_running_note(view.session_id)]))
        if view.stream is not None:
            await view.stream.remove(failed=True)
        await view.say_fn(text=notice, thread_ts=view.thread_ts)
        await self._set_session_status(view.channel_id, view.thread_ts, "active")
        return True

    async def _own_turn_started(self, view: TurnView) -> None:
        # Only now: until this turn begins, the request in progress is the one before it.
        await self._remember_requester(view.session_id, view.org_id, view.requester_slack_id, view)

    async def _remember_requester(
        self,
        session_id: str,
        org_id: str,
        slack_user_id: str | None,
        view: TurnView | None = None,
    ) -> None:
        """Record the session's last Slack request and who made it: for Retry, and to know an
        edited or deleted message as this one. Who may answer a turn is not read from here."""
        if self.session_store is None or not slack_user_id:
            return
        request = (
            {LAST_REQUEST_KEY: remember_request(view.request_text, view.request_ts)}
            if view is not None and view.request_text
            else {}
        )

        def remember(record: SessionRecord) -> None:
            known = record.metadata if isinstance(record.metadata, dict) else {}
            record.metadata = {**known, "slack_turn_requester": slack_user_id, **request}
            start_posts(record)

        try:
            await self.session_store.mutate_session(session_id, org_id, remember)
        except Exception as err:
            logger.warning("Could not record the Slack requester of %s: %s", session_id, err)

    async def _workspace_org(self, team_id: str) -> str:
        """The organization that owns this Slack workspace (bound by an administrator)."""
        if self.bot is not None:
            return self.bot.org_id
        if self._resolve_workspace_org_fn is not None and team_id:
            try:
                bound = await self._resolve_workspace_org_fn(team_id)
            except Exception as err:
                logger.warning("Workspace->organization lookup failed for %s: %s", team_id, err)
                bound = None
            if bound:
                return str(bound)
        return self.settings.slack_default_org_id

    def _bind_tenant(self, org_id: str) -> None:
        if self._bind_tenant_fn is not None:
            self._bind_tenant_fn(org_id)

    async def _guest(self, org_id: str, team_id: str, slack_user_id: str | None) -> str:
        """The guest member for an unlinked Slack user, or for the workspace's shared threads.

        Without the platform's callback (tests, no database) the bare Slack identity is used.
        """
        if self.guest_user_fn is None:
            return slack_user_id or "slack_global"
        try:
            return await self.guest_user_fn(org_id, team_id, slack_user_id)
        except Exception as err:
            logger.warning("Could not provision the Slack guest for %s: %s", slack_user_id, err)
            return slack_user_id or "slack_global"

    async def _resolve_identity(
        self,
        slack_user_id: str | None,
        workspace_org: str,
        org_policy: SlackOrgPolicy,
        team_id: str = "",
    ) -> tuple[str, str]:
        """The Majordome member behind a Slack user, or the anonymous workspace identity."""
        member_id, org_id, _ = await self._resolve_member(
            slack_user_id, workspace_org, org_policy, team_id
        )
        return member_id, org_id

    async def _resolve_member(
        self,
        slack_user_id: str | None,
        workspace_org: str,
        org_policy: SlackOrgPolicy,
        team_id: str = "",
    ) -> tuple[str, str, bool]:
        """The Majordome member behind a Slack user and whether they are linked (else a guest).

        Only a Slack account the member connected through Slack's OAuth, or (when the
        organization enables it) a match on the member's e-mail inside this workspace's own
        organization, links the two - never an e-mail typed in Slack.
        """
        if not slack_user_id:
            return "slack_user", workspace_org, False
        resolved = await self._linked_member(slack_user_id, workspace_org, org_policy)
        if not resolved:
            return await self._guest(workspace_org, team_id, slack_user_id), workspace_org, False
        member_id, member_org = resolved
        return member_id, member_org, True

    async def _linked_member(
        self, slack_user_id: str, org_id: str, org_policy: SlackOrgPolicy
    ) -> tuple[str, str] | None:
        """(member, their organization) ``slack_user_id`` is linked to: the one rule for who a
        Slack user is, whether they write, answer, approve or stop."""
        if self.resolve_user_fn is None:
            return None
        resolved = await self.resolve_user_fn(slack_user_id, None, org_id)
        if not resolved and org_policy.auto_link_by_verified_email:
            profile = await self._fetch_slack_user(slack_user_id)
            email = confirmed_email(profile or {}, self._workspace)
            if email:
                resolved = await self.resolve_user_fn(slack_user_id, email, org_id)
        return resolved or None

    async def _ensure_session_record(
        self,
        *,
        session_id: str,
        admitted: _Admitted,
        channel_id: str,
        thread_ts: str,
        slack_user_id: str | None,
        route: str = "",
    ) -> None:
        """Create the thread's cockpit-visible session on first contact."""
        if self.session_store is None:
            return
        public = not (admitted.is_dm or admitted.private) and await self._is_public_channel(
            channel_id
        )
        try:
            existing = await self.session_store.get_session(session_id, include_history=False)
            if existing is not None:
                if bool((existing.metadata or {}).get(PUBLIC_THREAD_KEY)) != public:
                    # What the channel is now: one made private stops being readable by link.
                    await self.session_store.mutate_session(
                        session_id, admitted.session_org_id, _with_visibility(public)
                    )
                joining = [
                    m for m in _participants(admitted) if m not in (existing.collaborators or [])
                ]
                if joining:
                    await self.session_store.mutate_session(
                        session_id, admitted.session_org_id, _with_participants(joining)
                    )
                if (existing.metadata or {}).get("slack_thread_ts") != thread_ts:
                    # A continued direct message: later turns no request waits on are posted
                    # in the newest thread.
                    await self.session_store.mutate_session(
                        session_id, admitted.session_org_id, _in_thread(thread_ts)
                    )
                if route and (existing.metadata or {}).get(ROUTE_KEY) != route:
                    await self.session_store.mutate_session(
                        session_id, admitted.session_org_id, _with_route(route)
                    )
                if "slack_bot_id" not in (existing.metadata or {}):
                    # A thread from before bots were recorded: claim it, so its later turns
                    # are delivered.
                    await self.session_store.mutate_session(
                        session_id, admitted.session_org_id, _with_bot(self.bot)
                    )
                return
            record = _new_session_record(session_id, admitted, channel_id, thread_ts, slack_user_id)
            _with_visibility(public)(record)
            # Which bot owns the thread: only it posts the turns no request waits on.
            _with_bot(self.bot)(record)
            start_posts(record)
            permalink = await self._thread_permalink(channel_id, thread_ts)
            if permalink:
                record.metadata["slack_permalink"] = permalink
            await self.session_store.create_session(record)
            if route:
                await self.session_store.mutate_session(
                    session_id, admitted.session_org_id, _with_route(route)
                )
        except Exception as err:
            logger.warning("Failed saving Slack session %s: %s", session_id, err)

    async def _build_overlay(
        self,
        *,
        channel_id: str,
        thread_ts: str,
        admitted: _Admitted,
        attachment_note: str,
        attachments: tuple[AttachmentRef, ...],
    ) -> TurnOverlay:
        """Slack's additions to the shared prompt, tools and attachments for this turn."""
        is_dm, org_policy = admitted.is_dm, admitted.org_policy
        stable = (
            f"You are responding inside a Slack thread (channel '{channel_id}', thread "
            f"'{thread_ts}'). Each user message is prefixed '[Speaker: <name> (<@id>)]'; attribute statements "
            "to the right person. "
            "Your final answer is delivered to the person by the platform: just write it. Never "
            "use `slack_send_message` or `slack_send_dm` to reply in this conversation; use them "
            "only to reach another channel or person when asked. "
        )
        if is_dm:
            stable += "This is a private 1:1 conversation. "
        elif admitted.private:
            stable += (
                "This request is private: only the requester sees your work and your answer. "
                "Do not post in the channel unless they ask. "
            )
        else:
            stable += (
                "This is a shared team thread: keep answers clear, professional and concise, "
                "formatted for Slack. "
            )
        others_wrote = ""
        thread_context = await self._load_thread_context(channel_id, thread_ts)
        if thread_context:
            others_wrote = (
                "Slack Thread Context (chronological transcript, most recent last):\n"
                f"{thread_context}\n"
                "Use `slack_read_thread` for more thread history and "
                "`slack_read_channel_history` for preceding channel messages when needed."
            )
        dynamic = attachment_note
        profile = None if is_dm else org_policy.profile_for(channel_id)
        if profile and profile.instructions:
            stable += f"House rules for this channel: {profile.instructions} "
        if profile is not None:
            # Part of the stable prompt: it is the same for every turn of the channel.
            stable += _repository_line(profile.repository, profile.branch)
        shortcuts = admitted.shortcuts
        if shortcuts is not None and shortcuts.repository:
            dynamic = f"{dynamic}\n{_repository_line(shortcuts.repository, shortcuts.branch or '')}".strip()
        viewing = self._viewing_channels.get(f"{channel_id}:{thread_ts}")
        if viewing:
            dynamic = f"{dynamic}\nThe person is viewing <#{viewing}> in Slack.".strip()
        limits = turn_limits(
            self.settings, org_policy, "" if is_dm else channel_id, admitted.requester
        )
        return replace(
            limits,
            stable_suffix=stable + limits.stable_suffix,
            dynamic=dynamic,
            others_wrote=others_wrote,
            enabled_toolsets=frozenset({"slack", SLACK_READ_TOOLSET}),
            attachments=attachments,
        )

    async def is_connected(self) -> bool:
        """Check if Socket Mode client is actively connected."""
        if not self.handler or not getattr(self.handler, "client", None):
            return False
        try:
            client = self.handler.client
            if hasattr(client, "is_connected"):
                return await client.is_connected()
            return True
        except Exception:
            return False

    async def authenticate(self) -> bool:
        """Confirm the bot token and learn the workspace identity (no socket needed); whether
        Slack answered (else ``connection_error`` says why).

        Every replica calls this so workspace binding and linking work wherever a request
        lands, even on a replica that does not hold the Socket Mode connection.
        """
        try:
            auth_info = await self.app.client.auth_test()
            self.bot_user_id = auth_info.get("user_id")
            self.bot_user_name = auth_info.get("user")
            self.team_name = auth_info.get("team")
            self.team_id = auth_info.get("team_id")
            self.enterprise_id = auth_info.get("enterprise_id")
            self._slack_api_ready = True
            logger.info(
                "Slack authentication confirmed for team '%s' (%s) as @%s (%s)",
                self.team_name,
                self.team_id,
                self.bot_user_name,
                self.bot_user_id,
            )
        except Exception as err:
            self._health.last_error = connection_problem(err, "bot token")
            logger.warning("Slack bot not authenticated: %s", self._health.last_error)
            return False
        return True

    @property
    def connection_error(self) -> str:
        """Why the bot is not connected; empty when nothing is known to be wrong."""
        return self._health.last_error

    @property
    def holds_connection(self) -> bool:
        """Whether this replica is the one that connects the bot."""
        return self.handler is not None

    async def start_socket_mode(self) -> None:
        """Establish persistent outbound WebSocket connection with Slack."""
        if not self.settings.slack_app_token:
            raise ValueError("SLACK_APP_TOKEN is required for Socket Mode")
        if not self.handler:
            self.handler = AsyncSocketModeHandler(
                app=self.app,
                app_token=self.settings.slack_app_token,
            )
        if not await self.authenticate():
            raise SlackConnectionError(self._health.last_error)
        await self._open_socket_url()
        self._health.last_error = ""
        # Only the connection's holder posts, so each turn reaches its thread once.
        self._start_delivery({self.bot.org_id} if self.bot is not None else set())
        if self.settings.slack_health_check_seconds > 0:
            self._watchdog = asyncio.create_task(self._watch_connection())
        # slack-bolt AsyncSocketModeHandler.start_async method lacks type hints
        await self.handler.start_async()  # type: ignore[no-untyped-call]

    async def _open_socket_url(self) -> None:
        """Ask Slack for the connection's address, which the client then connects to.

        Left to itself the client retries for ever a token Slack refuses, and says so only in
        the log."""
        client = getattr(self.handler, "client", None)
        if not isinstance(client, AsyncBaseSocketModeClient):
            return
        try:
            client.wss_uri = await client.issue_new_wss_url()
        except Exception as err:
            self._health.last_error = connection_problem(err, "app-level token")
            raise SlackConnectionError(self._health.last_error) from None

    async def _watch_connection(self) -> None:
        """Reconnect a Socket Mode client that stopped without telling anyone.

        The client reconnects on its own after most failures, but a half-open connection can
        leave the bot deaf while every process looks healthy; two failed checks in a row
        (not one, so a reconnect in progress is left alone) force a fresh connection.
        """
        interval = self.settings.slack_health_check_seconds
        while True:
            await asyncio.sleep(interval)
            if await self.is_connected():
                self._health.consecutive_unhealthy_checks = 0
                self._health.last_error = ""
                continue
            self._health.consecutive_unhealthy_checks += 1
            if self._health.consecutive_unhealthy_checks < 2 or self.handler is None:
                continue
            logger.warning("Slack Socket Mode is down; reconnecting")
            try:
                await self._open_socket_url()
                # slack-bolt AsyncSocketModeHandler.connect_async method lacks type hints
                await self.handler.connect_async()  # type: ignore[no-untyped-call]
                self._health.reconnects += 1
                self._health.consecutive_unhealthy_checks = 0
            except Exception as err:
                logger.warning("Slack Socket Mode reconnect failed: %s", err)

    async def close(self) -> None:
        """End the bot on this replica: its connection, and the Slack tools of its sessions."""
        self._go_offline()
        await self.stop_socket_mode()

    async def stop_socket_mode(self) -> None:
        """Cleanly close Socket Mode connection. The bot stays: its tools work on every replica,
        whichever holds the connection."""
        self._stop_delivery()
        watchdog, self._watchdog = self._watchdog, None
        if watchdog is not None:
            watchdog.cancel()
        if self.handler:
            handler, self.handler = self.handler, None
            # slack-bolt AsyncSocketModeHandler.close_async method lacks type hints
            await handler.close_async()  # type: ignore[no-untyped-call]


def _new_session_record(
    session_id: str,
    admitted: _Admitted,
    channel_id: str,
    thread_ts: str,
    slack_user_id: str | None,
) -> SessionRecord:
    title_source = admitted.title_text[:30]
    title = f"Slack DM: {title_source}" if admitted.is_dm else f"Slack: {title_source}"
    return SessionRecord(
        session_id=session_id,
        tenant_org_id=admitted.session_org_id,
        tenant_user_id=admitted.session_user_id,
        title=title,
        source=SessionSource.SLACK,
        container_image=admitted.sandbox_image or None,
        # A public thread is not shared with everyone's list: members read it from its link
        # (``link_access``), and it joins the list of those who take part.
        is_shared=False,
        collaborators=_participants(admitted),
        metadata={
            "link_access": not (admitted.is_dm or admitted.private),
            "slack_channel_id": channel_id,
            "slack_thread_ts": thread_ts,
            "slack_user_id": slack_user_id,
            "slack_is_dm": admitted.is_dm,
            "slack_private": admitted.private,
            # A placeholder: the AI titler names the session after the first answer.
            "title_source": "auto",
            # Slack tools stay available for every later turn of this session: the reads
            # (``slack_read``) and the outbound tools (``slack``).
            "toolsets": ["slack", SLACK_READ_TOOLSET],
        },
    )


def _participants(admitted: _Admitted) -> list[str]:
    """The Majordome member behind a message in a public thread, to add to the session's
    collaborators: a linked member of the thread's organization (not its owner, not a guest)."""
    if (
        admitted.is_dm
        or admitted.private
        or not admitted.linked
        or admitted.majordome_org_id != admitted.session_org_id
        or admitted.majordome_user_id == admitted.session_user_id
    ):
        return []
    return [admitted.majordome_user_id]


def _with_participants(members: list[str]) -> Callable[[SessionRecord], None]:
    return lambda record: add_collaborators(record, members)


def _with_visibility(public: bool) -> Callable[[SessionRecord], None]:
    def mark(record: SessionRecord) -> None:
        record.metadata = {**(record.metadata or {}), PUBLIC_THREAD_KEY: public}

    return mark


def _repository_line(repository: str, branch: str) -> str:
    """The repository a channel (or a ``!repo`` shortcut) works on. Sessions start blank: the
    agent is told to clone it rather than the platform cloning it on its behalf."""
    if not repository:
        return ""
    where = f"`{repository}`" + (f" (branch `{branch}`)" if branch else "")
    return (
        f"This conversation works on {where}: unless the person names another repository, "
        "clone it with `clone_repository` before working, if it is not in /workspace yet. "
    )


def _with_bot(bot: SlackBot | None) -> Callable[[SessionRecord], None]:
    """Record which bot owns a thread (empty for the deployment's single bot)."""

    def claim(record: SessionRecord) -> None:
        known = record.metadata if isinstance(record.metadata, dict) else {}
        record.metadata = {**known, "slack_bot_id": bot.id if bot is not None else ""}

    return claim


def _in_thread(thread_ts: str) -> Callable[[SessionRecord], None]:
    def move(record: SessionRecord) -> None:
        known = record.metadata if isinstance(record.metadata, dict) else {}
        record.metadata = {**known, "slack_thread_ts": thread_ts}

    return move


def _with_route(route: str) -> Callable[[SessionRecord], None]:
    """Remember the route chosen for a thread, so its follow-ups keep it (sticky routing)."""

    def remember(record: SessionRecord) -> None:
        known = record.metadata if isinstance(record.metadata, dict) else {}
        record.metadata = {**known, ROUTE_KEY: route}

    return remember
