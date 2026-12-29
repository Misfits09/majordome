"""The platform's side of a harness turn: launch helpers, the bridge, the supervisor, models."""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest
from agent_core.context import ExecutionContext, current_execution_ctx
from agent_core.harness.bridge import McpBridge
from agent_core.harness.cli_tools import PlatformCall
from api.services.harness.admission import is_private
from api.services.harness.catalogue import resolve_models
from api.services.harness.launch import disallowed_cli_tools, seed_transcript, thread_of
from api.services.harness.preamble import HARNESS_PREAMBLE

from specifications.interfaces.harness import (
    HARNESS_EXCLUDED_TOOLS,
    HARNESS_PLATFORM_TOOLS,
    MAX_SEED_TRANSCRIPT_CHARS,
    HarnessSpec,
    HarnessUnavailableError,
    harness_spec_problem,
)
from specifications.interfaces.llm import ChatMessage, ToolDefinition
from specifications.interfaces.session import SessionRecord, SessionSource

REPO = Path(__file__).resolve().parents[3]
SUPERVISOR = REPO / "packages" / "harness-runner" / "src" / "majordome_runner" / "supervisor.py"


def test_the_preamble_matches_its_reviewed_snapshot() -> None:
    snapshot = (REPO / "tests" / "golden" / "harness_preamble.txt").read_text()
    assert HARNESS_PREAMBLE + "\n" == snapshot, "Update tests/golden/harness_preamble.txt in review"


def test_the_seed_is_bounded_newest_first_and_skips_what_the_thread_saw() -> None:
    history = [
        ChatMessage(role="user", content="old question"),
        ChatMessage(role="assistant", content="old answer"),
        ChatMessage(role="user", content="native question"),
        ChatMessage(role="assistant", content="x" * (MAX_SEED_TRANSCRIPT_CHARS * 2)),
        ChatMessage(role="user", content="the current prompt"),
    ]
    seeded = seed_transcript(history, 2, "the current prompt")
    assert "old question" not in seeded and "the current prompt" not in seeded
    assert len(seeded) <= MAX_SEED_TRANSCRIPT_CHARS
    assert seeded.startswith("Assistant: …")  # one huge message keeps its end
    assert seed_transcript(history[:1], 0, "old question") == ""
    # A turn the platform started: the history ends with an answer, not with its prompt.
    assert seed_transcript(history[:2], 0, "CI failed").endswith("Assistant: old answer")


def test_threads_are_kept_per_harness_and_host() -> None:
    metadata = {"harness_threads": {"claude_code:sandbox": {"id": "t1", "seen": 4}}}
    assert thread_of(metadata, HarnessSpec(kind="claude_code")) == ("t1", 4)
    assert thread_of(metadata, HarnessSpec(kind="claude_code", host="runner")) == (None, 0)


def test_the_agents_tool_list_turns_off_the_clis_counterparts() -> None:
    assert disallowed_cli_tools(None, frozenset()) == ()
    blocked = disallowed_cli_tools(["file_read", "git_push"], frozenset())
    assert {"Bash", "Write", "Edit", "WebFetch", "Task"} <= set(blocked)
    assert "Bash" in disallowed_cli_tools(["*"], frozenset({"bash_exec"}))


def test_models_resolve_to_pinned_ids_under_the_organizations_lists() -> None:
    resolved = resolve_models("claude_code", "sonnet", forbidden_models=["anthropic/claude-opus*"])
    assert resolved.model == "claude-sonnet-5-5"
    assert "claude-opus-5-5" not in resolved.allowed and resolved.small == "claude-haiku-5-5"
    with pytest.raises(HarnessUnavailableError) as refused:
        resolve_models("claude_code", "opus", allowed_models=["anthropic/claude-sonnet*"])
    assert refused.value.error_kind == "model_not_allowed"


def test_a_codex_subscription_may_not_run_in_a_hosted_sandbox() -> None:
    problem = harness_spec_problem({"kind": "codex", "auth": "subscription", "host": "sandbox"})
    assert problem is not None and "runner" in problem
    assert harness_spec_problem({"kind": "codex", "auth": "subscription", "host": "runner"}) is None


def test_only_sessions_nobody_else_uses_are_private() -> None:
    def session(**fields: Any) -> SessionRecord:
        return SessionRecord(
            session_id="s", tenant_org_id="o", tenant_user_id="u", title="t", **fields
        )

    assert is_private(session())
    assert not is_private(session(collaborators=["v"]))
    assert not is_private(session(metadata={"shared_teams": ["t1"]}))
    assert not is_private(session(source=SessionSource.SLACK, metadata={"slack_channel_id": "C1"}))
    assert is_private(session(source=SessionSource.SLACK, metadata={"slack_is_dm": True}))


class _Registry:
    """The registry surface the bridge uses."""

    def __init__(self) -> None:
        self.guided: list[object] = []

    def get_tool_definitions(self) -> list[ToolDefinition]:
        schema = {"type": "object", "properties": {"text": {"type": "string"}}}
        return [
            ToolDefinition("remember", "Remember a fact.", schema),
            ToolDefinition("bash_exec", "Run a command.", schema),
            ToolDefinition("mcp__linear__create_issue", "Create an issue.", schema),
        ]

    def is_external(self, name: str) -> bool:
        return name.startswith("mcp__")

    def blocked_for_turn(self, name: str) -> bool:
        return False

    def toolset_of(self, name: str) -> str | None:
        return None

    async def put_guidance_in_effect(self, servers: object) -> list[object]:
        return []


async def test_the_bridge_offers_only_what_a_cli_lacks_and_answers_approvals() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def run_tool(session_id: str, name: str, arguments: dict[str, Any]) -> str:
        calls.append((name, arguments))
        return f"ran {name}"

    async def gate(call: PlatformCall) -> str | None:
        return "Blocked: plan mode" if call.name == "bash_exec" else None

    bridge = McpBridge(_Registry(), run_tool, gate)  # type: ignore[arg-type]

    async def ask(method: str, params: dict[str, Any]) -> dict[str, Any]:
        reply = await bridge.handle(
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        )
        assert reply is not None
        return dict(json.loads(reply)["result"])

    names = [tool["name"] for tool in (await ask("tools/list", {}))["tools"]]
    assert names == ["remember", "linear__create_issue", "approve"]
    result = await ask("tools/call", {"name": "linear__create_issue", "arguments": {"text": "x"}})
    assert (
        calls == [("mcp__linear__create_issue", {"text": "x"})]
        and "ran" in result["content"][0]["text"]
    )
    refused = await ask("tools/call", {"name": "bash_exec", "arguments": {}})
    assert refused["isError"] is True
    denied = json.loads(
        (
            await ask(
                "tools/call",
                {"name": "approve", "arguments": {"tool_name": "Bash", "input": {"command": "ls"}}},
            )
        )["content"][0]["text"]
    )
    assert denied == {"behavior": "deny", "message": "Blocked: plan mode"}
    allowed = json.loads(
        (
            await ask(
                "tools/call",
                {
                    "name": "approve",
                    "arguments": {"tool_name": "Read", "input": {"file_path": "a"}},
                },
            )
        )["content"][0]["text"]
    )
    assert allowed["behavior"] == "allow"


async def test_the_supervisor_hands_the_secret_on_a_pipe_and_relays_mcp(tmp_path: Path) -> None:
    cli = "import os,sys;fd=int(os.environ['TOKEN_FD']);print(os.read(fd,99).decode(),flush=True);print(str('s3cret' in str(os.environ)),flush=True)"
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(SUPERVISOR), "serve", stdin=-1, stdout=-1, cwd=tmp_path
    )
    assert process.stdin is not None and process.stdout is not None

    async def send(frame: dict[str, Any]) -> None:
        assert process.stdin is not None
        process.stdin.write((json.dumps(frame) + "\n").encode())
        await process.stdin.drain()

    await send({"t": "secret", "value": "s3cret"})
    await send(
        {
            "t": "start",
            "argv": [sys.executable, "-c", cli],
            "env": {},
            "secret_fd_env": "TOKEN_FD",
            "mcp_socket": "m.sock",
        }
    )
    seen: list[dict[str, Any]] = []
    while not any(f.get("t") == "exit" for f in seen):
        seen.append(json.loads(await asyncio.wait_for(process.stdout.readline(), 10)))
    await send({"t": "close"})
    await asyncio.wait_for(process.wait(), 10)

    printed = [f["data"] for f in seen if f["t"] == "cli"]
    assert seen[0] == {"t": "ready", "version": "1"}
    assert printed == ["s3cret", "False"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("platform", "bwrap_works", "expected"),
    [("linux", False, "0"), ("linux", True, "1"), ("darwin", False, "1")],
)
async def test_claude_codes_scrub_is_turned_off_only_where_bubblewrap_cannot_run(
    monkeypatch: pytest.MonkeyPatch, platform: str, bwrap_works: bool, expected: str
) -> None:
    from majordome_runner import supervisor

    async def probe() -> bool:
        return bwrap_works

    monkeypatch.setattr(supervisor.sys, "platform", platform)
    monkeypatch.setattr(supervisor, "bwrap_usable", probe)
    env = await supervisor.with_usable_scrub({supervisor.SCRUB_ENV: "1", "KEEP": "x"})
    assert env == {supervisor.SCRUB_ENV: expected, "KEEP": "x"}
    assert await supervisor.with_usable_scrub({"KEEP": "x"}) == {"KEEP": "x"}


@pytest.mark.asyncio
async def test_bubblewrap_that_is_missing_or_denied_is_not_usable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from majordome_runner import supervisor

    monkeypatch.setenv("PATH", str(tmp_path))
    assert await supervisor._probe_bwrap() is False
    denied = tmp_path / "bwrap"
    denied.write_text(
        "#!/bin/sh\necho 'bwrap: No permissions to create new namespace' >&2\nexit 1\n"
    )
    denied.chmod(0o755)
    assert await supervisor._probe_bwrap() is False
    denied.write_text("#!/bin/sh\nexit 0\n")
    assert await supervisor._probe_bwrap() is True


_CONNECT = """
import socket, sys
s = socket.socket(socket.AF_UNIX); s.connect(sys.argv[1]); s.settimeout(3)
try:
    s.sendall(b'{"by": "%s"}\\n' % sys.argv[2].encode())
    s.recv(1)
except OSError:
    pass
"""
# A CLI that starts its MCP client, has one of its commands try too, then connects again itself.
_CLI = """
import subprocess, sys, time
connect, path = sys.argv[1], sys.argv[2]
client = subprocess.Popen([sys.executable, '-c', connect, path, 'client'])
time.sleep(1)
subprocess.run(['/bin/sh', '-c', '"$0" -c "$1" "$2" command; true', sys.executable, connect, path])
again = subprocess.Popen([sys.executable, '-c', connect, path, 'again'])
again.wait(); client.wait()
"""


# npm's ``codex``: a Node script that runs the real program as its child.
_LAUNCHER = """#!/usr/bin/env node
const { spawn } = require("node:child_process");
const [program, ...args] = process.argv.slice(2);
spawn(program, args, { stdio: "inherit" }).on("exit", (code) => process.exit(code ?? 1));
"""


@pytest.mark.parametrize("cli", ["any_peer", "itself", "launched", "wrapped"])
async def test_only_the_clis_own_client_reaches_the_platform_tools(
    tmp_path: Path, cli: str
) -> None:
    """``launched``: an npm-installed Codex on an older Node. ``wrapped``: any other script that
    runs a program is not the CLI's launcher, and what it runs gets no tool."""
    argv = [sys.executable, "-c", _CLI, _CONNECT, "p.sock"]
    if cli in ("launched", "wrapped"):
        if shutil.which("node") is None:
            pytest.skip("needs Node")
        launcher = tmp_path / ("codex" if cli == "launched" else "claude")
        launcher.write_text(_LAUNCHER)
        launcher.chmod(0o755)
        argv = [str(launcher), *argv]
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(SUPERVISOR), "serve", stdin=-1, stdout=-1, cwd=tmp_path
    )
    assert process.stdin is not None and process.stdout is not None
    await_line = process.stdout.readline

    async def send(frame: dict[str, Any]) -> None:
        assert process.stdin is not None
        process.stdin.write((json.dumps(frame) + "\n").encode())
        await process.stdin.drain()

    seen: list[dict[str, Any]] = []
    start = {"t": "start", "argv": argv, "env": {}, "mcp_socket": "p.sock"}
    await send({**start, **({"mcp_any_peer": True} if cli == "any_peer" else {})})
    while not any(frame["t"] == "exit" for frame in seen):
        seen.append(json.loads(await asyncio.wait_for(await_line(), 20)))
    await send({"t": "close"})
    await asyncio.wait_for(process.wait(), 20)

    heard = [json.loads(frame["data"])["by"] for frame in seen if frame["t"] == "mcp"]
    if cli == "any_peer":
        assert sorted(heard) == ["again", "client", "command"]
        return
    reasons = [frame["reason"] for frame in seen if frame["t"] == "mcp_refused"]
    if cli == "wrapped":
        assert not heard and len(reasons) == 3
        return
    assert heard == ["client"]
    assert "not started by the CLI" in reasons[0] and "second connection" in reasons[1]


def test_every_platform_tool_is_offered_to_a_harness_or_excluded_with_a_reason() -> None:
    """A new tool is decided for harness agents too, never left out in silence."""
    catalogue = json.loads(
        (Path(__file__).parents[2] / "golden" / "tool_catalogue.json").read_text()
    )
    names = {tool["name"] for tool in catalogue}

    assert names - set(HARNESS_PLATFORM_TOOLS) - set(HARNESS_EXCLUDED_TOOLS) == set()
    assert set(HARNESS_PLATFORM_TOOLS) & set(HARNESS_EXCLUDED_TOOLS) == set()
    assert set(HARNESS_EXCLUDED_TOOLS) <= names


async def test_leaving_claudes_plan_mode_asks_the_person_and_toolsets_are_offered() -> None:
    """Claude Code's plan approval is the platform's; a turn's toolset (Slack's) reaches it."""
    asked: list[tuple[str, dict[str, Any]]] = []
    context = ExecutionContext(session_id="s", event_queue=asyncio.Queue(), parent_model="m")
    context.plan_mode = True

    async def run_tool(session_id: str, name: str, arguments: dict[str, Any]) -> str:
        asked.append((name, arguments))
        if "reject" in arguments["summary"]:
            return "The person did not approve the plan."
        context.plan_mode = False  # as exit_plan_mode does once approved
        return "Approved."

    class WithSlack(_Registry):
        def get_tool_definitions(self) -> list[ToolDefinition]:
            return [ToolDefinition("slack_post", "Post.", {"type": "object"})]

        def toolset_of(self, name: str) -> str | None:
            return "slack" if name == "slack_post" else None

    async def gate(call: PlatformCall) -> str | None:
        raise AssertionError("plan approval is not a gated call")

    bridge = McpBridge(WithSlack(), run_tool, gate)  # type: ignore[arg-type]

    async def rpc(method: str, params: dict[str, Any]) -> dict[str, Any]:
        reply = await bridge.handle(
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        )
        assert reply is not None
        return dict(json.loads(reply)["result"])

    async def leave(plan: str) -> str:
        arguments = {"tool_name": "ExitPlanMode", "input": {"plan": plan}}
        reply = await rpc("tools/call", {"name": "approve", "arguments": arguments})
        return str(json.loads(reply["content"][0]["text"])["behavior"])

    token = current_execution_ctx.set(context)
    try:
        offered = [tool["name"] for tool in (await rpc("tools/list", {}))["tools"]]
        assert "slack_post" in offered
        assert await leave("reject this") == "deny" and context.plan_mode
        assert await leave("x" * 100_000) == "allow"
    finally:
        current_execution_ctx.reset(token)
    assert [name for name, _ in asked] == ["exit_plan_mode", "exit_plan_mode"]
    assert len(asked[1][1]["summary"]) == 20_000
