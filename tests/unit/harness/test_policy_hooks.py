"""An organization's hooks judge the whole call, from the platform's agent and from Codex.

The hooks are real shell commands, run with the environment the registry gives them.
"""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

import pytest
from agent_core.context import ExecutionContext, current_execution_ctx
from agent_core.harness.cli_tools import PlatformCall
from agent_core.harness.codex import CodexAdapter
from agent_core.tools.registry import ToolRegistry
from harness_sink import RecordingSink, launch
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.agent import HookSpec, TurnCallbacks, TurnPolicy
from specifications.interfaces.sandbox import ExecResult
from tests.support.sandbox import running

NO_DESTROY = 'case "$MAJORDOME_TOOL_ARGS" in *"terraform destroy"*) echo no; exit 1;; esac'
READS_JSON = (
    f"{sys.executable} -c 'import json,os; json.loads(os.environ[\"MAJORDOME_TOOL_ARGS\"])'"
)
PADDED = "# " + "x" * 6_000 + "\nterraform destroy -auto-approve"


class HookDriver(FakeSandboxDriver):
    """Runs hook commands for real; everything else is the fake's."""

    def __init__(self, hooks: set[str]) -> None:
        super().__init__()
        self.hooks = hooks

    async def exec_command(
        self, session_id: str, command: str, *args: Any, **kwargs: Any
    ) -> ExecResult:
        if command not in self.hooks:
            return await super().exec_command(session_id, command, *args, **kwargs)
        process = await asyncio.create_subprocess_shell(
            command, env=kwargs["env"], stdout=-1, stderr=-1
        )
        out, err = await process.communicate()
        return ExecResult(process.returncode or 0, out.decode(), err.decode(), 1)


class Turn:
    def __init__(self, mode: str, *hooks: HookSpec) -> None:
        self.asked: list[Any] = []
        ctx = ExecutionContext(
            session_id="s",
            event_queue=asyncio.Queue(),
            parent_model="m",
            policy=TurnPolicy(permission_mode=mode, hooks=hooks),
            callbacks=TurnCallbacks(approval=self._approve),
        )
        current_execution_ctx.set(ctx)
        self.driver = running(HookDriver({hook.command for hook in hooks}), "s")
        self.registry = ToolRegistry(driver=self.driver, session_id="s")

    async def _approve(
        self, action_type: str, description: str, risk_level: str, details: Any = None
    ) -> str:
        self.asked.append(details)
        return "Approved by the user: proceed."

    def ran(self, fragment: str) -> bool:
        return any(fragment in command for _, command in self.driver.exec_calls)


async def test_a_forbidden_command_is_seen_however_far_down_the_call_it_is() -> None:
    turn = Turn("auto", HookSpec("pre_tool", "bash_exec", NO_DESTROY))

    out = await turn.registry.call_tool("bash_exec", {"command": PADDED})

    assert out.startswith("Blocked by an organization hook") and not turn.ran("terraform")


async def test_a_hook_reading_the_arguments_accepts_a_large_write() -> None:
    turn = Turn("auto", HookSpec("pre_tool", "file_write", READS_JSON))

    out = await turn.registry.call_tool("file_write", {"path": "a.txt", "content": "y" * 20_000})

    assert "Blocked" not in out
    assert "y" * 20_000 in await turn.driver.read_file("s", "/workspace/a.txt")


async def test_a_call_too_large_to_be_checked_whole_is_refused_and_says_why() -> None:
    turn = Turn("auto", HookSpec("pre_tool", "bash_exec", NO_DESTROY))

    out = await turn.registry.call_tool("bash_exec", {"command": "echo " + "z" * 200_000})

    assert "cannot check this call whole" in out and "Split it" in out
    assert not turn.ran("echo zzz")


@pytest.mark.parametrize("letter", ["é", "漢"])
async def test_a_call_is_measured_by_the_bytes_of_its_characters(letter: str) -> None:
    turn = Turn("auto", HookSpec("pre_tool", "file_write", READS_JSON))
    content = letter * 17_000

    out = await turn.registry.call_tool("file_write", {"path": "a.txt", "content": content})

    assert "Blocked" not in out
    assert await turn.driver.read_file("s", "/workspace/a.txt") == content


async def test_a_lone_surrogate_still_reaches_the_hook() -> None:
    turn = Turn("auto", HookSpec("pre_tool", "bash_exec", NO_DESTROY))

    refused = await turn.registry.gate_call("bash_exec", {"command": "terraform destroy \ud800"})
    accepted = await turn.registry.gate_call("bash_exec", {"command": "echo \ud800"})

    assert refused is not None and refused.endswith("exited 1: no") and accepted is None


@pytest.mark.parametrize("mode", ["ask", "auto_edit", "auto", "bypass"])
@pytest.mark.parametrize("resumed", [False, True])
async def test_codex_asks_the_platform_in_every_mode_that_can_write(
    mode: str, resumed: bool
) -> None:
    sink = RecordingSink()
    fields = {"thread_id": "t1"} if resumed else {}
    adapter = CodexAdapter(launch(kind="codex", model="gpt-5.5-codex", **fields), sink)
    adapter.permission_mode = mode

    await adapter.begin()
    await adapter.start_turn("go")
    await adapter.on_line(json.dumps({"id": 1, "result": {}}))
    await adapter.on_line(json.dumps({"id": 2, "result": {"thread": {"id": "t1"}}}))

    sent = {m.get("method"): m.get("params") for m in map(json.loads, sink.sent)}
    thread = sent["thread/resume" if resumed else "thread/start"]
    assert thread["approvalPolicy"] == sent["turn/start"]["approvalPolicy"] == "untrusted"


@pytest.mark.parametrize(
    "item, method",
    [
        (
            {"type": "commandExecution", "command": "/bin/bash -lc 'terraform destroy'"},
            "item/commandExecution/requestApproval",
        ),
        (
            {"type": "fileChange", "changes": [{"path": "m.tf", "diff": "terraform destroy"}]},
            "item/fileChange/requestApproval",
        ),
    ],
)
async def test_codex_calls_are_judged_whole_by_the_organizations_hooks(
    item: dict[str, Any], method: str
) -> None:
    turn = Turn("ask", HookSpec("pre_tool", "*", NO_DESTROY))
    sink = RecordingSink()

    async def gate(call: PlatformCall) -> str | None:
        return await turn.registry.gate_call(call.name, call.arguments)

    sink.gate = gate  # type: ignore[method-assign]
    adapter = CodexAdapter(launch(kind="codex", model="gpt-5.5-codex"), sink)
    await adapter.on_line(
        json.dumps({"method": "item/started", "params": {"item": {"id": "i1", **item}}})
    )

    # The app-server's request names the item and carries neither command nor change.
    await adapter.on_line(json.dumps({"id": 9, "method": method, "params": {"itemId": "i1"}}))

    assert len(turn.asked) == 1 and "terraform destroy" in json.dumps(turn.asked[0].arguments)
    assert json.loads(sink.sent[-1]) == {
        "jsonrpc": "2.0",
        "id": 9,
        "result": {"decision": "decline"},
    }


@pytest.mark.parametrize(
    "listed, runs",
    [
        (["file_read"], set()),
        (["bash_exec"], {"bash_exec", "process_stop", "cli:newBuiltIn"}),
        (["file_edit"], {"apply_patch"}),
    ],
)
async def test_a_tool_list_holds_for_what_codex_asks(listed: list[str], runs: set[str]) -> None:
    """Codex has no switch to turn its own tools off: the platform's answer is the only gate."""
    turn = Turn("bypass")
    ctx = current_execution_ctx.get()
    assert ctx is not None
    ctx.allowed_tools = frozenset(listed)
    asked = ("bash_exec", "process_stop", "cli:newBuiltIn", "apply_patch")

    answers = {name: await turn.registry.gate_call(name, {"command": "ls"}) for name in asked}

    assert {name for name, refusal in answers.items() if refusal is None} == runs
