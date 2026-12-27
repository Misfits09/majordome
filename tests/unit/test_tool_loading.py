"""Tools an agent loads when it needs them: the MCP tools it does not keep active.

Every request carries the platform's own tools and the MCP tools the agent keeps active. Any other
allowed tool is deferred: its definition is not sent, its name is listed in the cacheable prompt,
and ``load_tools`` (or calling it) loads it for the rest of the session.
"""

from __future__ import annotations

from typing import Any

import pytest
from agent_core.tool_loading import catalogue, deferred_names, resolve_tool_name
from api.services.mcp_turn import McpTurnTools
from api.services.settings import save_org_config
from api.services.tool_loading import LOADED_TOOLS_KEY, tool_loading_for
from api.turns import runner
from llm_gateway.tokens import request_tokens

from specifications.interfaces.agent import (
    ACTIVE_TOOLS_WARNING,
    CORE_TOOLS,
    ServerGuidance,
    ToolLoading,
)
from specifications.interfaces.llm import ToolDefinition
from tests.turn_harness import run_turn

SEARCH = "mcp__signoz__search_logs"
AGGREGATE = "mcp__signoz__aggregate_logs"
QUERY = "mcp__grafana__query_prometheus"
MCP = (SEARCH, AGGREGATE, QUERY)


def _definition(name: str) -> ToolDefinition:
    return ToolDefinition(
        name=name,
        description=f"{name} does its job.",
        parameters_json_schema={"type": "object", "properties": {"q": {"type": "string"}}},
    )


class _McpServers:
    """The turn's MCP tools, the way the runner provides them."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def definitions(self) -> list[ToolDefinition]:
        return [_definition(name) for name in MCP]

    def granted(self, name: str) -> bool:
        return False

    def read_only(self, name: str) -> bool:
        return False

    def owns(self, name: str) -> bool:
        return name in MCP

    def guidance(self) -> list[ServerGuidance]:
        return []

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        self.calls.append(name)
        return f"{name} answered"

    async def aclose(self) -> None:
        return None


def _rules(active: tuple[str, ...] = (), send_all: bool = False) -> frozenset[str]:
    names = ("file_read", "bash_exec", "git_status", "process_start", "load_tools", "search_tools")
    definitions = [_definition(n) for n in (*names, *MCP)]
    return deferred_names(definitions, ToolLoading(active=active, send_all=send_all))


def test_only_mcp_tools_the_agent_does_not_keep_active_wait() -> None:
    assert _rules() == set(MCP), "the platform's own tools are always sent"
    assert _rules(active=("mcp__signoz*__*search*",)) == {AGGREGATE, QUERY}
    assert _rules(send_all=True) == frozenset(), "a turn with no agent sends everything"


def test_the_catalogue_lists_names_by_server() -> None:
    listed = catalogue(MCP)

    assert "[Tools to load before use]" in listed and "load_tools" in listed
    assert f"grafana (1): {QUERY}" in listed
    assert f"signoz (2): {AGGREGATE}, {SEARCH}" in listed
    assert catalogue([]) == ""


@pytest.fixture
def mcp(monkeypatch: pytest.MonkeyPatch) -> _McpServers:
    servers = _McpServers()

    async def for_turn(*_: Any) -> McpTurnTools:
        return McpTurnTools(servers)  # type: ignore[arg-type]

    monkeypatch.setattr(runner, "_mcp_tools_for_turn", for_turn)
    return servers


def _names(request: Any) -> set[str]:
    return {t.name for t in request.tools or []}


async def test_deferred_tools_are_listed_then_loaded_for_the_rest_of_the_session(
    mcp: _McpServers,
) -> None:
    org = "org_tools_on_demand"

    outcome = await run_turn(
        org,
        script=[
            ("load_tools", {"names": [SEARCH]}),
            (SEARCH, {"q": "start_apply"}),
            (QUERY, {"q": "up"}),
        ],
    )

    first, after_load, calling, after_call = (r for r in outcome.model.requests if r.tools)
    assert not _names(first) & set(MCP), "deferred definitions are not sent"
    assert "load_tools" in _names(first)
    system = first.messages[0].content
    assert "[Tools to load before use]" in system and SEARCH in system and QUERY in system
    assert SEARCH in _names(after_load) and QUERY not in _names(after_load)
    assert QUERY not in _names(calling), "called by name from the list, before any load"
    assert QUERY in _names(after_call), "calling a listed tool loads it too"
    assert mcp.calls == [SEARCH, QUERY]
    assert outcome.session.metadata[LOADED_TOOLS_KEY] == [SEARCH, QUERY]
    assert after_call.messages[0].content == system, "the cached prefix does not change"


async def test_using_platform_tools_never_changes_the_tools_of_a_turn(mcp: _McpServers) -> None:
    """The tools come first in a request: one more in the middle of a turn, and everything after
    it is read again at full price."""
    outcome = await run_turn(
        "org_tools_platform",
        script=[
            ("git_status", {}),
            ("process_list", {}),
            ("env_set", {"name": "GOPRIVATE", "value": "example.test"}),
        ],
    )

    first, *later = [r for r in outcome.model.requests if r.tools]
    assert {"bash_exec", "git_status", "process_list", "env_set"} <= _names(first)
    assert not _names(first) & set(MCP)
    assert len(later) >= 3 and all(request.tools == first.tools for request in later)


async def test_on_a_small_window_the_tools_leave_room_for_what_the_person_wrote(
    mcp: _McpServers,
) -> None:
    """The platform's tools alone would take most of it: those few tasks use wait to be loaded."""
    org = "org_tools_small_window"
    await save_org_config(None, org, "models", {"context_windows": {"*": 16_000}}, [])
    asked = "Rename the table. " + "Mind the views that read it. " * 180 + "End of the request."

    outcome = await run_turn(
        org,
        prompt=asked,
        script=[
            ("bash_exec", {"command": "ls"}),
            ("load_tools", {"names": ["process_list"]}),
            ("process_list", {}),
        ],
    )

    steps = [r for r in outcome.model.requests if r.tools]
    assert all(any(m.content == asked for m in r.messages) for r in steps), "whole at every step"
    assert not outcome.events_of("context_compacted")
    assert "bash_exec" in _names(steps[0]) and "process_list" not in _names(steps[0])
    assert "process_list" in (steps[0].messages[0].content or ""), "listed, to be loaded"
    assert "process_list" in _names(steps[2])
    assert request_tokens("m", steps[0].messages, steps[0].tools) < 16_000 * 0.7


def test_an_agent_keeps_its_own_tools_active() -> None:
    class Agent:
        active_tools = ("mcp__signoz*",)

    assert tool_loading_for(None).active == ()
    assert tool_loading_for(Agent()).active == ("mcp__signoz*",)


async def test_a_session_keeps_what_it_loaded_for_its_next_turns(mcp: _McpServers) -> None:
    org = "org_tools_resume"

    outcome = await run_turn(org, metadata={LOADED_TOOLS_KEY: [QUERY]})

    first = next(r for r in outcome.model.requests if r.tools)
    assert QUERY in _names(first) and SEARCH not in _names(first)


# -- the preview the agent settings page shows ------------------------------------------------


@pytest.fixture
def preview_client() -> Any:
    from api.main import app
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        app.state.db_manager = None
        yield client


_MEMBER = {"X-Tenant-Org-Id": "org_preview", "X-Tenant-User-Id": "u1", "X-User-Role": "developer"}
_TOOLS = ["file_read", "bash_exec", SEARCH, AGGREGATE, QUERY]


async def test_the_preview_counts_what_is_sent_and_lists_what_waits(preview_client: Any) -> None:
    reply = preview_client.post(
        "/v1/tools/loading-preview",
        json={"active_tools": [SEARCH, "mcp__grafana*"], "tool_names": [*_TOOLS, "git_status"]},
        headers=_MEMBER,
    ).json()

    assert reply["deferred"] == [AGGREGATE]
    assert reply["sent"] == 7, "three platform tools, two kept active, two loading tools"
    assert reply["kept_active"] == 2
    assert reply["total"] == len(_TOOLS) + 3 and reply["warning_at"] == ACTIVE_TOOLS_WARNING
    assert "bash_exec" in reply["core"] and reply["core"] == list(CORE_TOOLS)
    assert "7 tools are sent with every step" in reply["reason"]


@pytest.mark.parametrize("kept", [ACTIVE_TOOLS_WARNING, ACTIVE_TOOLS_WARNING + 1])
async def test_the_preview_warns_about_mcp_tools_kept_active(
    preview_client: Any, kept: int
) -> None:
    """The platform's own tools do not count: the agent cannot choose to send fewer of them."""
    mcp_tools = [f"mcp__big__tool_{n}" for n in range(kept)]
    platform = [f"platform_tool_{n}" for n in range(ACTIVE_TOOLS_WARNING)]
    reply = preview_client.post(
        "/v1/tools/loading-preview",
        json={"active_tools": ["mcp__big__*"], "tool_names": [*mcp_tools, *platform]},
        headers=_MEMBER,
    ).json()

    warned = f"More than {ACTIVE_TOOLS_WARNING} MCP tools" in reply["reason"]
    assert warned == (kept > ACTIVE_TOOLS_WARNING)


def test_a_large_server_is_listed_under_its_prefix_and_loaded_by_its_short_names() -> None:
    names = [f"mcp__atlassian__tool{i}" for i in range(12)] + [SEARCH]

    listed = catalogue(names)

    assert "atlassian (12, names are `mcp__atlassian__<name>`): tool0, tool1" in listed
    assert "mcp__atlassian__tool0" not in listed, "the prefix is said once, not twelve times"
    assert f"signoz (1): {SEARCH}" in listed, "a small server keeps its full names"


def test_a_short_name_resolves_only_when_it_is_unambiguous() -> None:
    known = ["mcp__atlassian__getJiraIssue", "mcp__other__getJiraIssue", "mcp__atlassian__search"]

    assert resolve_tool_name("search", known) == "mcp__atlassian__search"
    assert resolve_tool_name("getJiraIssue", known) == "getJiraIssue", "two servers: ask for more"
    assert resolve_tool_name("mcp__other__getJiraIssue", known) == "mcp__other__getJiraIssue"
    assert resolve_tool_name("nothing", known) == "nothing"


# -- the catalogue the agent settings page groups -------------------------------------------


def test_the_catalogue_groups_tools_by_the_domain_that_declares_them(preview_client: Any) -> None:
    reply = preview_client.get("/v1/tools", headers=_MEMBER).json()
    by_name = {tool["name"]: tool for tool in reply["tools"]}

    assert by_name["git_commit"]["category"] == "Git"
    assert by_name["file_read"]["category"] == "Files"
    assert by_name["github_pull_request"]["category"] == "GitHub"
    assert by_name["delegate_subagent"]["category"] == "Subagents", "the module, not its caller"
    assert by_name["web_search"]["category"] == "Web"
    assert "Other" not in reply["categories"], "every built-in tool has a domain"
    assert reply["categories"] == sorted({tool["category"] for tool in reply["tools"]})


def test_the_catalogue_marks_exactly_the_core_tools(preview_client: Any) -> None:
    tools = preview_client.get("/v1/tools", headers=_MEMBER).json()["tools"]

    assert {tool["name"] for tool in tools if tool["core"]} == set(CORE_TOOLS)
    assert next(tool for tool in tools if tool["name"] == "git_status")["core"] is False


def test_a_toolset_tool_is_grouped_by_its_toolset() -> None:
    from agent_core.tools.registry import ToolRegistry
    from api.routers.tools import _category

    registry = ToolRegistry()

    assert registry.domain_of("bash_exec") == "Commands"
    assert registry.domain_of("slack_post") is None
    assert _category("slack_post", None, "slack") == "Slack"
    assert _category("mcp__grafana__query", None, None) == "Connectors"
    assert _category("unknown", None, None) == "Other"
