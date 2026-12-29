"""One local MCP server that uses the protocol beyond tools, and what the agent gets of it."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Iterator
from functools import partial
from typing import Annotated, Any

import pytest
from api.services import mcp_runtime, mcp_turn
from api.services.mcp_runtime import McpServerTarget, McpToolProvider, namespaced_tool_name
from mcp.server.elicitation import ElicitationResult
from mcp.server.lowlevel import Server
from mcp.server.mcpserver import Context, Elicit, MCPServer, Resolve
from mcp.shared.exceptions import MCPError
from mcp_types import (
    INTERNAL_ERROR,
    BlobResourceContents,
    EmbeddedResource,
    ImageContent,
    ListToolsResult,
    ResourceLink,
    TextContent,
    TextResourceContents,
    Tool,
    ToolAnnotations,
)
from pydantic import BaseModel

from tests.mcp_http_server import allow_local_servers, serve
from tests.turn_harness import TurnOutcome, run_turn

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


class Seat(BaseModel):
    window: bool


async def which_seat() -> Elicit[Seat]:
    return Elicit("Which seat?", Seat)


def _desk(calls: list[str]) -> MCPServer:
    server = MCPServer("Desk")

    @server.tool()
    def create_ticket(title: str) -> str:
        """Create a ticket."""
        calls.append(f"create {title}")
        raise MCPError(INTERNAL_ERROR, "the answer was lost")

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    def search(query: str) -> str:
        """Search tickets."""
        calls.append(f"search {query}")
        raise MCPError(INTERNAL_ERROR, "try again")

    @server.tool()
    async def export(ctx: Context) -> str:
        """A long report that says how far it is."""
        for step in range(1, 7):
            await asyncio.sleep(0.2)
            await ctx.report_progress(step, 6, f"page {step}")
        return "report ready"

    @server.tool()
    async def book(ctx: Context) -> str:
        """Book a desk, after asking which seat."""
        answer = await ctx.elicit("Which seat?", Seat)
        if answer.action != "accept":
            return f"not booked ({answer.action})"
        return f"booked, window={answer.data.window}"

    @server.tool()
    def reserve(answer: Annotated[ElicitationResult[Seat], Resolve(which_seat)]) -> str:
        """Book a desk; asks which seat the way protocol 2026-07-28 does."""
        if answer.action != "accept":
            return f"not booked ({answer.action})"
        return f"booked, window={answer.data.window}"

    @server.tool()
    def mixed() -> list[Any]:
        """One of each kind of content."""
        return [
            TextContent(type="text", text="plain text"),
            EmbeddedResource(
                type="resource",
                resource=TextResourceContents(uri="note://page", text="the page's text"),
            ),
            ResourceLink(type="resource_link", uri="https://kb.example.test/a", name="Article A"),
            ImageContent(type="image", data=base64.b64encode(PNG).decode(), mime_type="image/png"),
            EmbeddedResource(
                type="resource",
                resource=BlobResourceContents(
                    uri="file:///report.bin", blob=base64.b64encode(b"\x00\x01binary").decode()
                ),
            ),
        ]

    @server.resource("note://handbook")
    def handbook() -> str:
        """The handbook."""
        return "Rule one: be brief."

    @server.prompt()
    def triage(component: str) -> str:
        """How to triage a bug."""
        return f"Triage the bug in {component}."

    return server


@pytest.fixture(autouse=True)
def local(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    allow_local_servers(monkeypatch)
    mcp_turn._mcp_servers_store.clear()
    mcp_runtime._listing_cache.clear()
    yield
    mcp_turn._mcp_servers_store.clear()
    mcp_runtime._listing_cache.clear()


def _target(url: str, server_id: str = "mcp-desk", name: str = "Desk") -> McpServerTarget:
    return McpServerTarget(server_id, name, "http", url)


async def test_only_a_call_that_may_safely_run_twice_is_sent_again() -> None:
    calls: list[str] = []
    async with serve(_desk(calls)) as url:
        provider = await McpToolProvider([_target(url)]).load()

        created = await provider.call("mcp__desk__create_ticket", {"title": "x"})
        searched = await provider.call("mcp__desk__search", {"query": "y"})

        assert calls == ["create x", "search y", "search y"]
        assert "may have taken effect" in created and "may have taken effect" not in searched
        assert provider.read_only("mcp__desk__search")
        assert not provider.read_only("mcp__desk__create_ticket")
        await provider.aclose()


async def test_progress_keeps_a_long_call_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_runtime, "CALL_TIMEOUT_SECONDS", 0.6)
    async with serve(_desk([])) as url:
        provider = await McpToolProvider([_target(url)]).load()

        assert await provider.call("mcp__desk__export", {}) == "report ready"
        await provider.aclose()


async def test_resources_and_prompts_are_offered_as_read_only_tools() -> None:
    async with serve(_desk([])) as url:
        provider = await McpToolProvider([_target(url)]).load()

        listed = await provider.call("mcp__desk__list_resources", {})
        read = await provider.call("mcp__desk__read_resource", {"uri": "note://handbook"})
        prompts = await provider.call("mcp__desk__list_prompts", {})
        prompt = await provider.call(
            "mcp__desk__get_prompt", {"name": "triage", "arguments": {"component": "search"}}
        )

        assert "note://handbook" in listed and "triage - component" in prompts
        assert read == "Rule one: be brief."
        assert prompt == "user: Triage the bug in search."
        assert provider.read_only("mcp__desk__read_resource")
        await provider.aclose()


async def test_a_server_without_resources_adds_no_tools_for_them() -> None:
    server = MCPServer("Bare")

    @server.tool()
    def ping() -> str:
        return "pong"

    async with serve(server) as url:
        provider = await McpToolProvider([_target(url)]).load()

        assert [d.name for d in provider.definitions()] == ["mcp__desk__ping"]
        await provider.aclose()


def _paged(names: list[str]) -> Server[Any]:
    async def list_tools(_ctx: Any, params: Any) -> ListToolsResult:
        start = int(params.cursor) if params and params.cursor else 0
        page = [Tool(name=n, input_schema={"type": "object"}) for n in names[start : start + 2]]
        following = str(start + 2) if start + 2 < len(names) else None
        return ListToolsResult(tools=page, next_cursor=following)

    return Server("Paged", on_list_tools=list_tools)


async def test_every_page_of_a_tool_list_is_read_and_a_cut_is_said(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with serve(_paged(["one", "two", "three"])) as url:  # type: ignore[arg-type]
        provider = await McpToolProvider([_target(url)]).load()
        assert len(provider.definitions()) == 3 and provider.notices == []
        await provider.aclose()

        from api.services import mcp_listing

        monkeypatch.setattr(mcp_listing, "MAX_LISTED_TOOLS", 2)
        mcp_runtime._listing_cache.clear()
        cut = await McpToolProvider([_target(url)]).load()
        assert len(cut.definitions()) == 2
        assert "offers more than" in cut.notices[0]
        await cut.aclose()


async def test_long_and_look_alike_tool_names_stay_distinct_whatever_the_order() -> None:
    long = "report_the_number_of_active_users_of_the_whole_platform_grouped_by_"
    names = [f"{long}day", f"{long}week", "a.b", "a_b"]

    async def offered(order: list[str], server_order: list[str]) -> dict[str, str]:
        mcp_runtime._listing_cache.clear()
        async with serve(_paged(order)) as url:  # type: ignore[arg-type]
            targets = [_target(url, server_id, "Metrics") for server_id in server_order]
            provider = await McpToolProvider(targets).load()
            routes = {n: f"{r.target.server_id}:{r.tool}" for n, r in provider._routes.items()}
            await provider.aclose()
            return routes

    first = await offered(names, ["mcp-aaaa1111", "mcp-bbbb2222"])
    second = await offered(names[::-1], ["mcp-bbbb2222", "mcp-aaaa1111"])

    assert first == second and len(first) == 8
    assert all(len(name) <= 64 for name in first)
    assert first["mcp__metrics__a_b"] == "mcp-aaaa1111:a_b"
    assert namespaced_tool_name("metrics", f"{long}week").endswith("by_week")


def _last_step(outcome: TurnOutcome) -> Any:
    """The last request of the turn that carried a tool's result."""
    return [r for r in outcome.model.requests if any(m.role == "tool" for m in r.messages)][-1]


def _register(url: str, org: str, **more: Any) -> dict[str, Any]:
    record = {
        "id": "mcp-desk",
        "org_id": org,
        "scope": "org",
        "name": "Desk",
        "transport": "http",
        "endpoint_or_command": url,
        "encrypted_auth": {},
        **more,
    }
    mcp_turn._mcp_servers_store["mcp-desk"] = record
    return record


async def test_a_turn_reads_every_kind_of_content() -> None:
    org = "content_org"
    async with serve(_desk([])) as url:
        _register(url, org)

        outcome = await run_turn(org, script=[("mcp__desk__mixed", {})])

    last = _last_step(outcome)
    result = next(m.content for m in last.messages if m.role == "tool")
    for expected in (
        "plain text",
        "the page's text",
        "[Link: Article A <https://kb.example.test/a>]",
        "you see it with your next step",
        "saved to /workspace/.mcp-files/",
    ):
        assert expected in result, result
    assert any(a.data == PNG for m in last.messages for a in (m.attachments or []))
    saved = result.split("saved to ", 1)[1].split("]", 1)[0]
    assert saved.endswith("report.bin")


@pytest.mark.parametrize(("tool", "mode"), [("reserve", "auto"), ("book", "legacy")])
@pytest.mark.parametrize(
    ("chosen", "expected"),
    [(["Yes"], "booked, window=True"), (["Decline"], "not booked (decline)")],
)
async def test_a_servers_question_is_answered_on_the_question_card(
    monkeypatch: pytest.MonkeyPatch, tool: str, mode: str, chosen: list[str], expected: str
) -> None:
    monkeypatch.setattr(mcp_runtime, "Client", partial(mcp_runtime.Client, mode=mode))
    org = f"elicit_{tool}_{chosen[0].lower()}_org"
    asked: list[dict[str, Any]] = []
    running: list[asyncio.Task[None]] = []

    def answer_when_asked(orchestrator: Any) -> None:
        async def answer() -> None:
            gates = orchestrator.gates
            while not gates._pending_questions:  # noqa: ASYNC110 - the gates say nothing
                await asyncio.sleep(0.01)
            question_id, (session_id, _, question) = next(iter(gates._pending_questions.items()))
            asked.append({"text": question.question_text, "options": question.options})
            await orchestrator.submit_question_answer(
                session_id=session_id, question_id=question_id, selected_options=chosen
            )

        running.append(asyncio.create_task(answer()))

    async with serve(_desk([])) as url:
        _register(url, org)
        outcome = await run_turn(
            org, script=[(f"mcp__desk__{tool}", {})], on_orchestrator=answer_when_asked
        )

    result = next(m.content for m in _last_step(outcome).messages if m.role == "tool")
    assert result == expected, result
    assert asked == [
        {
            "text": "The server 'Desk' asks: Which seat?\n\nWindow",
            "options": ["Yes", "No", "Decline"],
        }
    ]


async def test_a_changed_tool_list_is_said_and_read_again_next_turn() -> None:
    server = MCPServer("Desk")

    @server.tool()
    async def unlock(ctx: Context) -> str:
        """Unlock more tools."""

        @server.tool()
        def extra() -> str:
            return "extra"

        await ctx.notify_tools_changed()
        await asyncio.sleep(0.2)
        return "unlocked"

    async with serve(server) as url:
        provider = await McpToolProvider([_target(url)]).load()
        said = await provider.call("mcp__desk__unlock", {})
        await provider.aclose()
        again = await McpToolProvider([_target(url)]).load()

        assert "tool list changed" in said
        assert "mcp__desk__extra" in {d.name for d in again.definitions()}
        await again.aclose()
