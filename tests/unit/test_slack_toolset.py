"""Slack toolset scoping and outbound DM policy.

Slack tools are a session-scoped *toolset*: they are invisible and uncallable unless the
turn enables the toolset, so they never leak into web sessions. Outbound tools are
policy-gated, and direct messages obey the org DM policy (none / paired / all).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent_core.context import ExecutionContext, current_execution_ctx
from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.tools.registry import ToolRegistry
from slack_assistant.assistant import SlackAssistant
from slack_assistant.config import SlackAssistantSettings
from slack_assistant.policy import SlackOrgPolicy

from specifications.interfaces.agent import SlackAccess, TurnPolicy
from specifications.interfaces.llm import (
    LLMGatewayProtocol,
    ModelRequest,
    StreamChunk,
    ToolDefinition,
)


class _CapturingGateway(LLMGatewayProtocol):
    """Records the tool names offered on each request, then answers immediately."""

    def __init__(self) -> None:
        self.tools_seen: list[list[str]] = []

    async def chat_stream(self, request: ModelRequest) -> AsyncIterator[StreamChunk]:
        self.tools_seen.append([tool.name for tool in (request.tools or [])])
        yield StreamChunk(text_delta="done")
        yield StreamChunk(is_finished=True, finish_reason="stop")

    async def check_budget(self, tenant_org_id: str, tenant_user_id: str) -> bool:
        return True

    async def record_usage(
        self,
        tenant_org_id: str,
        tenant_user_id: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
    ) -> None:
        return None


@pytest.mark.asyncio
async def test_wildcard_web_turn_never_receives_slack_tools() -> None:
    """A web turn (no enabled toolsets) must not get Slack tools even with a '*' agent.

    Toolset gating happens in the registry, *before* the persona whitelist is applied, so a
    wildcard allow-list cannot surface transport tools into a regular web session.
    """
    registry = ToolRegistry()

    async def _handler() -> str:
        return "ok"

    registry.register_dynamic_tool(
        ToolDefinition(name="slack_probe", description="", parameters_json_schema={}),
        _handler,
        toolset="slack",
    )
    gateway = _CapturingGateway()
    orchestrator = AsyncReActOrchestrator(gateway=gateway, registry=registry)

    async for _event in orchestrator.process_user_turn(
        "s_web",
        "hello",
        whitelisted_tools=["*"],
        enabled_toolsets=frozenset(),
        max_turns=1,
    ):
        pass

    assert gateway.tools_seen, "the model should have been called"
    for offered in gateway.tools_seen:
        assert "slack_probe" not in offered
    # Sanity: the wildcard still exposes ordinary tools.
    assert any("bash_exec" in offered for offered in gateway.tools_seen)


def _ctx(**overrides: Any) -> ExecutionContext:
    base: dict[str, Any] = {
        "session_id": "s1",
        "event_queue": asyncio.Queue(),
        "parent_model": "m",
    }
    base.update(overrides)
    return ExecutionContext(**base)


def test_toolset_tools_are_invisible_until_enabled() -> None:
    registry = ToolRegistry()

    async def _handler() -> str:
        return "ok"

    registry.register_dynamic_tool(
        ToolDefinition(name="slack_probe", description="", parameters_json_schema={}),
        _handler,
        toolset="slack",
    )

    def visible() -> set[str]:
        return {d.name for d in registry.get_tool_definitions()}

    assert "slack_probe" not in visible()

    token = current_execution_ctx.set(_ctx(enabled_toolsets=frozenset({"slack"})))
    try:
        assert "slack_probe" in visible()
    finally:
        current_execution_ctx.reset(token)


@pytest.mark.asyncio
async def test_toolset_call_is_blocked_without_the_toolset() -> None:
    registry = ToolRegistry()

    async def _handler() -> str:
        return "ok"

    registry.register_dynamic_tool(
        ToolDefinition(name="slack_probe", description="", parameters_json_schema={}),
        _handler,
        toolset="slack",
    )

    blocked = await registry.call_tool("slack_probe", {})
    assert blocked.startswith("Blocked:")

    token = current_execution_ctx.set(_ctx(enabled_toolsets=frozenset({"slack"})))
    try:
        assert await registry.call_tool("slack_probe", {}) == "ok"
    finally:
        current_execution_ctx.reset(token)


def _assistant(**settings: Any) -> SlackAssistant:
    return SlackAssistant(orchestrator=MagicMock(), settings=SlackAssistantSettings(**settings))


@pytest.mark.asyncio
async def test_dm_policy_none_blocks_direct_messages() -> None:
    assistant = _assistant(slack_dm_policy="none")
    result = await assistant._tool_send_dm("U123", "hello")
    assert "disabled" in result and "dm=NO" in result


@pytest.mark.asyncio
async def test_dm_policy_paired_only_blocks_unpaired_recipients() -> None:
    assistant = _assistant(slack_dm_policy="paired")
    assistant._slack_api_ready = True
    result = await assistant._tool_send_dm("U_UNPAIRED", "hello")
    assert "PAIRED ONLY" in result


@pytest.mark.asyncio
async def test_dm_policy_all_allows_reaching_the_client() -> None:
    assistant = _assistant(slack_dm_policy="all")
    # With no connected client the call proceeds past policy and fails at the transport,
    # proving the policy did not block it.
    result = await assistant._tool_send_dm("U_ANY", "hello")
    assert "not connected" in result


@pytest.mark.asyncio
async def test_outbound_channel_allowlist_blocks_unlisted_channels() -> None:
    assistant = _assistant(slack_outbound_channels="C_ALLOWED")
    blocked = await assistant._tool_send_message("C_OTHER", "hello")
    assert blocked.startswith("Blocked:")
    # The allowlisted channel passes policy and reaches the (absent) transport.
    allowed = await assistant._tool_send_message("C_ALLOWED", "hello")
    assert "not connected" in allowed


async def test_dm_policy_normalises_unknown_values_to_paired() -> None:
    assert await _assistant(slack_dm_policy="garbage")._dm_policy() == "paired"
    assert await _assistant(slack_dm_policy="ALL")._dm_policy() == "all"


def test_registry_catalog_includes_toolset_tools() -> None:
    registry = ToolRegistry()

    async def _handler() -> str:
        return "ok"

    registry.register_dynamic_tool(
        ToolDefinition(name="slack_probe", description="probe", parameters_json_schema={}),
        _handler,
        toolset="slack",
    )

    names = {entry.name for entry in registry.catalog()}
    assert "slack_probe" in names
    assert "bash_exec" in names  # built-in tools are listed too
    assert registry.toolset_of("slack_probe") == "slack"


def test_slack_settings_domain_exposes_the_outbound_policy() -> None:
    from config_engine.cascading import SYSTEM_DOMAIN_DEFAULTS

    slack = SYSTEM_DOMAIN_DEFAULTS["slack"]
    assert slack["dm_policy"] == "paired"
    assert slack["outbound_channels"] == []


@pytest.mark.asyncio
async def test_the_organizations_policy_overrides_the_env_default() -> None:
    assistant = _assistant(slack_dm_policy="all")
    token = current_execution_ctx.set(_ctx(session_id="s1"))
    try:
        _with_policy(assistant, dm_policy="none")
        assert await assistant._dm_policy() == "none"
        # No allowlist: default-deny, except the conversation the agent was invoked from.
        assert await assistant._outbound_channel_allowed("C1") is False
        assistant._session_meta["s1"] = ("C1", "1.1")
        assert await assistant._outbound_channel_allowed("C1") is True
        assert await assistant._outbound_channel_allowed("C9") is False

        _with_policy(assistant, dm_policy="all", outbound_channels=["C1"])
        assert await assistant._outbound_channel_allowed("C1") is True
        assert await assistant._outbound_channel_allowed("C2") is False
    finally:
        current_execution_ctx.reset(token)


def _with_policy(assistant: SlackAssistant, **settings: Any) -> None:
    policy = SlackOrgPolicy.from_settings(settings)
    assistant._resolve_slack_policy_fn = AsyncMock(return_value=policy)


def _invited_to(assistant: SlackAssistant, channels: dict[str, dict[str, Any]]) -> list[str]:
    """Slack answers conversations.info from ``channels``; returns the channels asked about."""
    asked: list[str] = []

    async def conversations_info(channel: str) -> dict[str, Any]:
        asked.append(channel)
        if channel not in channels:
            raise RuntimeError("channel_not_found")
        return {"ok": True, "channel": channels[channel]}

    client = MagicMock()
    client.conversations_info = conversations_info
    assistant.app = MagicMock(client=client)  # type: ignore[assignment]
    assistant._slack_api_ready = True
    return asked


@pytest.mark.asyncio
async def test_a_star_allows_every_channel_the_bot_was_invited_to_and_nothing_else() -> None:
    assistant = _assistant()
    asked = _invited_to(
        assistant,
        {
            "C_IN": {"id": "C_IN", "is_channel": True, "is_member": True},
            "G_PRIVATE": {"id": "G_PRIVATE", "is_group": True, "is_member": True},
            "C_OUT": {"id": "C_OUT", "is_channel": True, "is_member": False},
            "G_MPIM": {"id": "G_MPIM", "is_mpim": True, "is_member": True},
        },
    )
    token = current_execution_ctx.set(_ctx(session_id="s1"))
    try:
        _with_policy(assistant, dm_policy="none", outbound_channels=["*"])
        assert await assistant._outbound_channel_allowed("C_IN") is True
        assert await assistant._outbound_channel_allowed("G_PRIVATE") is True
        assert await assistant._outbound_channel_allowed("C_OUT") is False
        assert await assistant._outbound_channel_allowed("G_MPIM") is False, "a group DM"
        assert await assistant._outbound_channel_allowed("C_UNKNOWN") is False
        assert await assistant._outbound_channel_allowed("D_DIRECT") is False
        assert "D_DIRECT" not in asked, "a direct message is refused without asking Slack"
        # The conversation it was invoked from stays allowed, whatever Slack says.
        assistant._session_meta["s1"] = ("C_OUT", "1.1")
        assert await assistant._outbound_channel_allowed("C_OUT") is True
    finally:
        current_execution_ctx.reset(token)


@pytest.mark.asyncio
async def test_a_mission_reports_to_an_invited_channel_under_a_star() -> None:
    assistant = _assistant()
    _invited_to(assistant, {"C_IN": {"id": "C_IN", "is_channel": True, "is_member": True}})

    assert await assistant._mission_channel_allowed(frozenset({"*"}), "C_IN") is True
    assert await assistant._mission_channel_allowed(frozenset({"*"}), "C_OTHER") is False
    assert await assistant._mission_channel_allowed(frozenset({"C1"}), "C_IN") is False
    assert await assistant._mission_channel_allowed(frozenset(), "C_ANY") is True


PUBLIC = {"C_PUBLIC": {"id": "C_PUBLIC", "is_channel": True, "is_member": True}}
PRIVATE = {
    "G_PRIVATE": {"id": "G_PRIVATE", "is_group": True, "is_private": True, "is_member": True}
}
BOUND = {
    "G_BOUND": {"id": "G_BOUND", "is_group": True, "is_private": True, "is_member": True},
    "G_BOUND2": {"id": "G_BOUND2", "is_group": True, "is_private": True, "is_member": True},
    "C_REPORTS": {"id": "C_REPORTS", "is_channel": True, "is_member": True},
}
THREAD = {"G_THREAD": {"id": "G_THREAD", "is_group": True, "is_private": True, "is_member": True}}
SHARED = TurnPolicy(slack=SlackAccess(mode="shared"))
BOUND_PRIVATE = TurnPolicy(
    slack=SlackAccess(
        mode="shared", bound_channels=frozenset({"G_BOUND", "G_BOUND2", "C_REPORTS"}), confined=True
    )
)
ALICE = TurnPolicy(slack=SlackAccess(mode="member", member_id="alice"))


class _UserSlack:
    """The client a member's own token gets: records which token read what."""

    calls: ClassVar[list[tuple[str, str, dict[str, Any]]]] = []
    search: ClassVar[list[dict[str, Any]]] = []

    def __init__(self, token: str, timeout: int) -> None:
        self.token = token

    async def conversations_history(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append((self.token, "conversations.history", kwargs))
        return {"ok": True, "messages": [{"user": "U1", "text": "the private plan", "ts": "1.0"}]}

    async def users_conversations(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append((self.token, "users.conversations", kwargs))
        return {"ok": True, "channels": [{"id": "G_PRIVATE", "name": "alices-team"}]}

    async def search_messages(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append((self.token, "search.messages", kwargs))
        return {"ok": True, "messages": {"matches": self.search}}


def _connected(
    assistant: SlackAssistant, monkeypatch: pytest.MonkeyPatch, tokens: dict[str, str]
) -> None:
    """Members' connected tokens, as the API layer hands them out (read at each call)."""

    async def member_token(org_id: str, member_id: str) -> str | None:
        return tokens.get(member_id)

    assistant._member_token_fn = member_token
    _UserSlack.calls, _UserSlack.search = [], []
    monkeypatch.setattr("slack_assistant.access.AsyncWebClient", _UserSlack)


async def _as(policy: TurnPolicy, call: Any) -> Any:
    token = current_execution_ctx.set(_ctx(policy=policy, tenant_org_id="org_a"))
    try:
        return await call()
    finally:
        current_execution_ctx.reset(token)


@pytest.mark.asyncio
async def test_a_session_others_see_reads_public_channels_and_its_bound_one_only() -> None:
    assistant = _assistant()
    _invited_to(assistant, {**PUBLIC, **PRIVATE, **BOUND})

    assert await _as(SHARED, lambda: assistant._readable_channel("C_PUBLIC")) is True
    assert await _as(SHARED, lambda: assistant._readable_channel("G_PRIVATE")) is False
    assert await _as(SHARED, lambda: assistant._readable_channel("G_BOUND")) is False
    assert await _as(BOUND_PRIVATE, lambda: assistant._readable_channel("G_BOUND")) is True
    assert await _as(BOUND_PRIVATE, lambda: assistant._readable_channel("G_BOUND2")) is True
    refused = await _as(
        BOUND_PRIVATE, lambda: assistant._tool_read_channel_history(channel="G_PRIVATE")
    )
    assert refused.startswith("Blocked:") and "bound" in refused


@pytest.mark.asyncio
async def test_a_members_own_session_reads_with_their_token_until_they_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assistant = _assistant()
    asked = _invited_to(assistant, {**PUBLIC, **PRIVATE})
    tokens = {"alice": "xoxp-alice"}
    _connected(assistant, monkeypatch, tokens)

    read = await _as(ALICE, lambda: assistant._tool_read_channel_history(channel="G_PRIVATE"))

    assert "the private plan" in read
    assert [(t, m) for t, m, _ in _UserSlack.calls] == [("xoxp-alice", "conversations.history")]
    assert "G_PRIVATE" not in asked, "Slack decides with her token, not the bot's view"

    del tokens["alice"]  # disconnected: the next read falls back to what everyone may read
    refused = await _as(ALICE, lambda: assistant._tool_read_channel_history(channel="G_PRIVATE"))
    assert refused.startswith("Blocked:") and "Connect your Slack account" in refused
    assert len(_UserSlack.calls) == 1


@pytest.mark.asyncio
async def test_a_listing_shows_only_what_the_session_may_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assistant = _assistant()
    _invited_to(assistant, BOUND)
    _connected(assistant, monkeypatch, {"alice": "xoxp-alice"})
    bot_lists: list[dict[str, Any]] = []

    async def conversations_list(**kwargs: Any) -> dict[str, Any]:
        bot_lists.append(kwargs)
        return {"channels": [{"id": "C_PUBLIC", "name": "general"}]}

    assistant.app.client.conversations_list = conversations_list

    mine = await _as(ALICE, assistant._tool_list_conversations)
    assert "G_PRIVATE" in mine and "C_PUBLIC" not in mine, "her channels, read as her"
    shared = await _as(BOUND_PRIVATE, assistant._tool_list_conversations)
    assert "C_PUBLIC" in shared and "G_BOUND" in shared and "G_PRIVATE" not in shared
    assert bot_lists == [{"types": "public_channel", "exclude_archived": True, "limit": 50}]


@pytest.mark.asyncio
async def test_what_a_private_conversation_writes_stays_in_it() -> None:
    assistant = _assistant(slack_outbound_channels="*")
    _invited_to(assistant, {**PUBLIC, **BOUND, **THREAD})

    # A Slack thread in a private channel: its turn posts only there, and sends no DM.
    assistant._session_meta["s1"] = ("G_THREAD", "1.1")
    assert await _as(SHARED, lambda: assistant._outbound_channel_allowed("C_PUBLIC")) is False
    assert await _as(SHARED, lambda: assistant._outbound_channel_allowed("G_THREAD")) is True
    dm = await _as(SHARED, lambda: assistant._tool_send_dm("U2", "the private plan"))
    assert dm.startswith("Blocked:")

    # A mission reading two private channels and reporting in a third: its bound channels only.
    del assistant._session_meta["s1"]
    assert (
        await _as(BOUND_PRIVATE, lambda: assistant._outbound_channel_allowed("C_REPORTS")) is True
    )
    assert (
        await _as(BOUND_PRIVATE, lambda: assistant._outbound_channel_allowed("C_PUBLIC")) is False
    )
    assert await _as(BOUND_PRIVATE, lambda: assistant._outbound_channel_allowed("G_BOUND")) is True
    # Nothing private read: the allowlist alone decides.
    assert await _as(SHARED, lambda: assistant._outbound_channel_allowed("C_PUBLIC")) is True


@pytest.mark.asyncio
async def test_search_runs_as_the_member_only_and_stays_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assistant = _assistant(slack_read_tool_max_chars=2000)
    _invited_to(assistant, {})
    _connected(assistant, monkeypatch, {"alice": "xoxp-alice"})
    _UserSlack.search = [
        {
            "channel": {"id": "C1", "name": "general"},
            "ts": f"{i}.0",
            "user": "U1",
            "text": "x" * 50_000,
        }
        for i in range(40)
    ]

    found = await _as(ALICE, lambda: assistant._tool_search("plan"))
    assert len(found) <= 2100, "one huge message, or many, never exceed the read budget"
    assert "more results not shown" in found
    assert _UserSlack.calls[0][0] == "xoxp-alice"

    refused = await _as(SHARED, lambda: assistant._tool_search("plan"))
    assert refused.startswith("Blocked:")
    assert len(_UserSlack.calls) == 1, "a shared session never searches as anyone"


def test_the_read_toolset_offers_reads_and_never_the_outbound_tools() -> None:
    registry = ToolRegistry()
    _assistant_with(registry)

    def visible() -> set[str]:
        return {d.name for d in registry.get_tool_definitions()}

    token = current_execution_ctx.set(_ctx(enabled_toolsets=frozenset({"slack_read"})))
    try:
        reads = visible()
        assert {
            "slack_read_thread",
            "slack_read_channel_history",
            "slack_list_conversations",
            "slack_search",
        } <= reads
        assert not {"slack_send_message", "slack_send_dm", "slack_add_reaction"} & reads
    finally:
        current_execution_ctx.reset(token)


def _assistant_with(registry: ToolRegistry) -> SlackAssistant:
    return SlackAssistant(
        orchestrator=MagicMock(),
        settings=SlackAssistantSettings(),
        tool_registry=registry,
    )


# -- files ---------------------------------------------------------------------------------


class _Downloads:
    """Slack's file hosting: which token fetched which URL."""

    fetched: ClassVar[list[tuple[str, str]]] = []

    def __init__(self, token: str, timeout_seconds: float, max_bytes: int) -> None:
        self.token = token

    async def download(self, file: Any) -> bytes:
        self.fetched.append((self.token, file.url_private))
        return b"%PDF incident report"


def _file(shared_in: str) -> dict[str, Any]:
    key = "channels" if shared_in.startswith("C") else "groups"
    return {
        "id": "F1",
        "name": "report.pdf",
        "mimetype": "application/pdf",
        "size": 2048,
        "url_private": "https://files.slack.com/F1",
        key: [shared_in],
    }


def _files_ready(
    assistant: SlackAssistant, monkeypatch: pytest.MonkeyPatch, shared_in: str
) -> list[dict[str, Any]]:
    stored: list[dict[str, Any]] = []

    async def files_info(file: str) -> dict[str, Any]:
        return {"ok": True, "file": _file(shared_in)}

    async def ingest(**kwargs: Any) -> Any:
        stored.append(kwargs)
        return SimpleNamespace(
            mime=kwargs["mime"],
            size=len(kwargs["content"]),
            workspace_path="/workspace/.attachments/x/report.pdf",
        )

    assistant.app.client.files_info = files_info
    assistant.app.client.token = "xoxb-bot"
    assistant._ingest_attachment_fn = ingest
    _UserSlack.files_info = staticmethod(files_info)  # type: ignore[attr-defined]
    _Downloads.fetched = []
    monkeypatch.setattr("slack_assistant.files.SlackHttpFileDownloader", _Downloads)
    return stored


@pytest.mark.asyncio
async def test_a_file_is_read_only_where_the_session_may_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assistant = _assistant()
    _invited_to(assistant, {**PUBLIC, **PRIVATE, **BOUND})

    stored = _files_ready(assistant, monkeypatch, "G_PRIVATE")
    refused = await _as(SHARED, lambda: assistant._tool_read_file("F1"))
    assert refused.startswith("Blocked:") and stored == [] and _Downloads.fetched == []

    stored = _files_ready(assistant, monkeypatch, "G_BOUND")
    saved = await _as(BOUND_PRIVATE, lambda: assistant._tool_read_file("F1"))
    assert (
        saved
        == "Saved report.pdf (application/pdf, 20 bytes) to /workspace/.attachments/x/report.pdf."
    )
    assert _Downloads.fetched == [("xoxb-bot", "https://files.slack.com/F1")]
    assert stored[0]["content"] == b"%PDF incident report" and stored[0]["session_id"] == "s1"


@pytest.mark.asyncio
async def test_a_members_own_session_reads_files_with_their_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assistant = _assistant()
    _invited_to(assistant, {})
    _connected(assistant, monkeypatch, {"alice": "xoxp-alice"})
    _files_ready(assistant, monkeypatch, "G_ALICES")

    saved = await _as(ALICE, lambda: assistant._tool_read_file("F1"))

    assert saved.startswith("Saved report.pdf")
    assert _Downloads.fetched == [("xoxp-alice", "https://files.slack.com/F1")]


@pytest.mark.asyncio
async def test_files_posted_with_a_message_come_from_the_workspace_and_stay_confined() -> None:
    assistant = _assistant(slack_outbound_channels="*")
    _invited_to(assistant, {**PUBLIC, **BOUND})
    read: list[str] = []
    uploads: list[dict[str, Any]] = []

    async def read_bytes(session_id: str, path: str) -> bytes:
        read.append(path)
        return b"chart"

    async def files_upload_v2(**kwargs: Any) -> dict[str, Any]:
        uploads.append(kwargs)
        return {"ok": True}

    assistant._read_file_bytes_fn = read_bytes
    assistant.app.client.files_upload_v2 = files_upload_v2

    refused = await _as(
        BOUND_PRIVATE,
        lambda: assistant._tool_send_message("C_PUBLIC", "see", files=["/workspace/a.png"]),
    )
    assert refused.startswith("Blocked:") and read == [], "nothing leaves a confined run"

    posted = await _as(
        BOUND_PRIVATE,
        lambda: assistant._tool_send_message(
            "C_REPORTS", "Weekly chart", thread_ts="1.0", files=["/workspace/out/a.png"]
        ),
    )
    assert "1 file(s) posted" in posted
    assert uploads == [
        {
            "channel": "C_REPORTS",
            "thread_ts": "1.0",
            "initial_comment": "Weekly chart",
            "file_uploads": [{"file": b"chart", "filename": "a.png", "title": "a.png"}],
        }
    ]


@pytest.mark.asyncio
async def test_a_transcript_names_each_file_and_stays_bounded() -> None:
    from slack_assistant.thread_context import MAX_LISTED_FILES, message_text

    many = [
        {"id": f"F{i}", "name": f"shot{i}.png", "mimetype": "image/png", "size": 4096}
        for i in range(60)
    ]
    text = message_text({"text": "screenshots", "files": many})

    assert "[file F0: shot0.png, image/png, 4 KB]" in text
    assert text.count("[file ") == MAX_LISTED_FILES and "[and 50 more files]" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("dm_policy", ["paired", "all"])
async def test_a_thread_lists_no_private_conversation_but_its_own(dm_policy: str) -> None:
    """Everyone in a public thread reads the answer, and ``*`` is every channel the bot is in."""
    assistant = _assistant(slack_dm_policy=dm_policy)
    _invited_to(assistant, {**PUBLIC, **PRIVATE, **THREAD})
    assistant._resolve_slack_policy_fn = AsyncMock(
        return_value=SlackOrgPolicy(outbound_channels=frozenset({"*"}), dm_policy=dm_policy)
    )

    async def conversations_list(types: str, **_: Any) -> dict[str, Any]:
        every = {**PUBLIC, **PRIVATE, **THREAD}
        private = "private_channel" in types
        return {"channels": [c for c in every.values() if private or not c.get("is_private")]}

    assistant.app.client.conversations_list = conversations_list

    async def in_thread(channel: str, call: Any) -> Any:
        assistant._current_slack_context = AsyncMock(  # type: ignore[method-assign]
            return_value=(channel, "1.0")
        )
        return await _as(SHARED, call)

    public = await in_thread("C_PUBLIC", assistant._tool_list_conversations)
    assert "C_PUBLIC" in public and "G_" not in public
    assert not await in_thread("C_PUBLIC", lambda: assistant._readable_channel("G_PRIVATE"))

    private = await in_thread("G_THREAD", assistant._tool_list_conversations)
    assert "G_THREAD" in private and "G_PRIVATE" not in private
