"""The harness adapters against the pinned Claude Code and Codex, with a local stub model.

Whole turns: the real turn engine, orchestrator, harness engine, supervisor and CLI; only the
model provider is a stand-in (``harness_stub_model.py``), so no login or provider key is used.
It needs the tools image's binaries in ``MAJORDOME_HARNESS_CLI_DIR`` (default
``/opt/majordome-harness/bin``) and a throwaway machine or container: the CLIs run real commands
in ``/workspace``. CI runs it when an adapter or the tools image changes, and sets
``MAJORDOME_HARNESS_CLI_REQUIRED`` so that a missing CLI fails there instead of skipping.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from agent_core.harness import engine as engine_module
from agent_core.harness.claude import ClaudeCodeAdapter
from agent_core.harness.cli_tools import CLAUDE_UNAVAILABLE_TOOLS, claude_gate
from agent_core.harness.codex import CodexAdapter
from agent_core.orchestrator import AsyncReActOrchestrator
from api.models import AgentPersonaModel, HarnessSpecModel
from api.services.personas import save_persona
from api.services.settings import save_org_config
from api.services.transcript import InMemoryTranscriptStore
from api.store import InMemorySessionStore
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.agent import SteeringMessage, TurnOverlay
from specifications.interfaces.llm import AttachmentRef
from specifications.interfaces.sandbox import ExecResult
from tests.turn_harness import TurnOutcome, run_turn

REPO = Path(__file__).resolve().parents[2]
CLI_DIR = Path(os.environ.get("MAJORDOME_HARNESS_CLI_DIR", "/opt/majordome-harness/bin"))
STUB = Path(__file__).with_name("harness_stub_model.py")
WORKSPACE = Path("/workspace")
KEY = "sk-invented-contract-key"
# Claude Code tools the platform judges as commands on purpose: they change something.
GATED_AS_COMMANDS = frozenset({"EnterWorktree", "ExitWorktree"})


def _pins() -> dict[str, str]:
    dockerfile = (REPO / "deploy/docker/Dockerfile.harness-tools").read_text()
    return {
        cli: re.search(rf"^ARG {name}=(\S+)", dockerfile, re.MULTILINE).group(1)  # type: ignore[union-attr]
        for cli, name in (("claude", "CLAUDE_CODE_VERSION"), ("codex", "CODEX_VERSION"))
    }


def _unavailable() -> str:
    for cli, version in _pins().items():
        binary = CLI_DIR / cli
        if not binary.exists():
            return (
                f"the pinned {cli} {version} is not in {CLI_DIR} (set "
                "MAJORDOME_HARNESS_CLI_DIR; see deploy/docker/Dockerfile.harness-tools)"
            )
        found = subprocess.run(
            [str(binary), "--version"], capture_output=True, text=True, timeout=60, check=False
        ).stdout
        if version not in found:
            return f"{binary} is {found.strip()!r}, not the pinned {version}"
    if not os.access(WORKSPACE if WORKSPACE.is_dir() else "/", os.W_OK):
        return "the CLIs work in /workspace: run these in a throwaway container"
    return ""


UNAVAILABLE = _unavailable()
if UNAVAILABLE and os.environ.get("MAJORDOME_HARNESS_CLI_REQUIRED"):
    raise RuntimeError(UNAVAILABLE)
pytestmark = pytest.mark.skipif(bool(UNAVAILABLE), reason=UNAVAILABLE or "available")


def _free_port() -> int:
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        return int(server.getsockname()[1])


class Cli:
    """One session against a real CLI: the stub model, the engine and the platform's stores."""

    def __init__(self, tmp: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
        self.kind, self.org = kind, f"contract_{kind}_{tmp.name}"[:60]
        self.script_path, self.log_path = tmp / "script.json", tmp / "model.log"
        self.store, self.transcripts = InMemorySessionStore(), InMemoryTranscriptStore()
        self.box = FakeSandboxDriver(mirror_root="/")
        self.engine: Any = None
        self.agent = ""
        tools = tmp / "tools" / "bin"
        tools.mkdir(parents=True)
        for cli in ("claude", "codex"):
            (tools / cli).symlink_to(CLI_DIR / cli)
        supervisor = tools / "majordome-harness"
        supervisor.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" '
            f'"{REPO}/packages/harness-runner/src/majordome_runner/supervisor.py" "$@"\n'
        )
        supervisor.chmod(0o755)
        home = tmp / "home"
        home.mkdir()
        shutil.rmtree(WORKSPACE / ".majordome", ignore_errors=True)
        WORKSPACE.mkdir(exist_ok=True)
        for made in ("deployed", "late", "made", "planned"):
            (WORKSPACE / made).unlink(missing_ok=True)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("MAJORDOME_HARNESS_TOOLS_DIR", str(tools.parent))
        monkeypatch.setenv("MAJORDOME_HARNESS_PYTHON", sys.executable)
        monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
        monkeypatch.setenv("OPENAI_API_KEY", KEY)
        self.script([])
        port = _free_port()
        self.stub = subprocess.Popen(
            [
                sys.executable,
                str(STUB),
                f"--port={port}",
                f"--script={self.script_path}",
                f"--log={self.log_path}",
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        assert self.stub.stdout is not None and self.stub.stdout.readline().strip() == "ready"
        self._point_the_clis_at(f"http://127.0.0.1:{port}", monkeypatch)
        self.sent: list[str] = []

    def _point_the_clis_at(self, url: str, monkeypatch: pytest.MonkeyPatch) -> None:
        claude_env, codex_config = ClaudeCodeAdapter.env, CodexAdapter.config_files

        def env(adapter: ClaudeCodeAdapter) -> dict[str, str]:
            return {
                **claude_env(adapter),
                "ANTHROPIC_BASE_URL": url,
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            }

        def config(adapter: CodexAdapter, mcp_command: list[str]) -> list[Any]:
            first, *others = codex_config(adapter, mcp_command)
            text = first.content.replace('model_provider = "openai"', 'model_provider = "stub"')
            text += (
                f'\n[model_providers.stub]\nname = "stub"\nbase_url = "{url}/v1"\n'
                'wire_api = "responses"\nrequires_openai_auth = true\n'
                "supports_websockets = false\n"
            )
            return [type(first)(first.path, text), *others]

        monkeypatch.setattr(ClaudeCodeAdapter, "env", env)
        monkeypatch.setattr(CodexAdapter, "config_files", config)

    def script(self, steps: list[dict[str, Any]]) -> None:
        """The model's next replies, one per call, from the first."""
        self.script_path.write_text(json.dumps(steps))

    def requests(self) -> list[dict[str, Any]]:
        """What the CLI asked its model, haiku's chores left out."""
        if not self.log_path.exists():
            return []
        entries = [json.loads(line) for line in self.log_path.read_text().splitlines() if line]
        return [
            e["body"]
            for e in entries
            if e["path"].endswith(("/messages", "/responses"))
            and "haiku" not in str(e["body"].get("model"))
        ]

    def next_reply_is_the_first(self, steps: list[dict[str, Any]]) -> None:
        """The stub counts calls for its whole life: pad the script past those made."""
        made = len(self.requests())
        self.script([{"text": "past"}] * made + steps)

    async def setup(self, effort: str | None = None, **fields: Any) -> None:
        await save_org_config(None, self.org, "harness", {"org_keys": True}, [])
        persona = AgentPersonaModel(
            id=f"persona-{self.org}",
            name="Cli",
            role_title="Engineer",
            system_prompt="You are a test agent.",
            scope="org",
            harness=HarnessSpecModel(kind=self.kind, auth="api_key", reasoning_effort=effort),  # type: ignore[arg-type]
            **fields,
        )
        self.agent = (await save_persona(None, self.org, "admin", True, persona)).id

    async def turn(self, **kwargs: Any) -> TurnOutcome:
        then: Callable[[AsyncReActOrchestrator], None] | None = kwargs.pop("then", None)

        def keep(orchestrator: AsyncReActOrchestrator) -> None:
            mine = orchestrator.harness
            assert mine is not None
            if self.engine is None:
                self.engine = mine
            else:
                self.engine.registry, self.engine.run_tool = mine.registry, mine.run_tool
                orchestrator.harness = self.engine
            if then is not None:
                then(orchestrator)

        kwargs.setdefault("metadata", {"agent_id": self.agent})
        return await asyncio.wait_for(
            run_turn(
                self.org,
                harness=True,
                driver=self.box,
                store=self.store,
                transcript_store=self.transcripts,
                on_orchestrator=keep,
                **kwargs,
            ),
            90,
        )

    async def restart(self) -> None:
        """Close the warm CLI: the next turn starts a new one, which resumes the thread."""
        if self.engine is not None:
            await self.engine.shutdown()

    async def close(self) -> None:
        await self.restart()
        self.stub.kill()
        self.stub.wait(timeout=10)


@pytest.fixture
async def claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Cli]:
    cli = Cli(tmp_path, monkeypatch, "claude_code")
    yield cli
    await cli.close()


@pytest.fixture
async def codex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Cli]:
    cli = Cli(tmp_path, monkeypatch, "codex")
    sent = cli.sent
    send = engine_module._Run.send

    async def record(run: Any, line: str) -> None:
        sent.append(line)
        await send(run, line)

    monkeypatch.setattr(engine_module._Run, "send", record)
    yield cli
    await cli.close()


async def _asked(cli: Cli) -> None:
    """Until the CLI has asked its model, so its command is about to run."""
    for _ in range(600):
        if cli.requests():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the CLI never asked its model")


def _status(outcome: TurnOutcome) -> dict[str, Any]:
    return outcome.events_of("status_changed")[-1].payload


def _answer(outcome: TurnOutcome) -> str:
    assert _status(outcome)["status"] == "completed", [e.payload for e in outcome.events][-4:]
    return str(outcome.session.conversation_history[-1].content)


def _steer(
    cli: Cli, text: str, tasks: list[asyncio.Task[None]], *, during: int = 1
) -> Callable[..., None]:
    """Send ``text`` while the model gives its answer number ``during`` of the turn."""

    async def later(orchestrator: AsyncReActOrchestrator) -> None:
        sid = f"session_{cli.org}"
        made = len(cli.requests())
        for _ in range(600):
            if len(cli.requests()) >= made + during and orchestrator.steer(
                sid, SteeringMessage(content=text, message_id="steered-1")
            ):
                return
            await asyncio.sleep(0.05)

    return lambda orchestrator: tasks.append(asyncio.create_task(later(orchestrator)))


def _received(outcome: TurnOutcome) -> list[str]:
    return [str(e.payload.get("message_id")) for e in outcome.events_of("user_message")]


async def _hooks(cli: Cli) -> None:
    await save_org_config(None, cli.org, "access", {"use_bypass_mode": ["member", "owner"]}, [])
    hooks = {"pre_tool": [{"match": "bash_exec", "command": "policy-check.sh"}]}
    await save_org_config(None, cli.org, "governance", {"hooks": hooks}, [])
    cli.box.script_command("policy-check.sh", ExecResult(1, "not on production", "", 1))


# -- Claude Code ------------------------------------------------------------------------


def _offered(request: dict[str, Any]) -> set[str]:
    """Every tool of the CLI's own the model is offered: loaded, or named as loadable."""
    names = {tool["name"] for tool in request["tools"]}
    for text in re.findall(
        r"deferred tools are now available[^\n]*?:\\n(.*?)\\n\\n", json.dumps(request)
    ):
        names.update(text.split("\\n"))
    return {name for name in names if not name.startswith("mcp__")}


async def test_claude_code_runs_a_platform_tool_and_every_tool_it_offers_is_known(
    claude: Cli,
) -> None:
    await claude.setup()
    tasks = {"tasks": [{"id": "1", "title": "Check", "status": "completed"}]}
    claude.script(
        [
            {"tool": "mcp__majordome__update_task_checklist", "input": tasks},
            {"text": "Checked."},
        ]
    )

    outcome = await claude.turn(prompt="Check it")

    assert _answer(outcome) == "Checked."
    assert outcome.session.checklist[0]["title"] == "Check"
    offered = _offered(claude.requests()[0])
    assert {"Bash", "Edit", "Read", "Write", "WebFetch"} <= offered
    assert not offered & set(CLAUDE_UNAVAILABLE_TOOLS)
    unclassified = set()
    for name in offered:
        call = claude_gate(name, {})
        if call is not None and call.name.startswith("cli:") and name not in GATED_AS_COMMANDS:
            unclassified.add(name)
    assert not unclassified, f"classify these in harness/cli_tools.py: {sorted(unclassified)}"


async def test_claude_code_asks_before_a_command_in_bypass_mode_when_hooks_apply(
    claude: Cli,
) -> None:
    await claude.setup()
    await _hooks(claude)
    claude.script(
        [
            {"tool": "Bash", "input": {"command": "touch /workspace/deployed"}},
            {"text": "Refused."},
        ]
    )

    outcome = await claude.turn(metadata={"agent_id": claude.agent, "permission_mode": "bypass"})

    assert _answer(outcome) == "Refused."
    assert not (WORKSPACE / "deployed").exists()
    assert "not on production" in json.dumps(claude.requests()[-1]["messages"])


async def test_claude_code_takes_a_message_sent_during_the_turn(claude: Cli) -> None:
    await claude.setup()
    claude.script([{"text": "First.", "delay": 3}, {"text": "Noted."}])
    sending: list[asyncio.Task[None]] = []

    outcome = await claude.turn(then=_steer(claude, "also the README", sending))

    await asyncio.gather(*sending)
    assert _received(outcome).count("steered-1") == 1
    assert _answer(outcome).endswith("Noted.")
    assert "also the README" in json.dumps(claude.requests()[-1]["messages"])


async def test_claude_code_resumes_its_thread_and_starts_anew_when_it_is_gone(
    claude: Cli,
) -> None:
    await claude.setup()
    claude.script([{"text": "The port is 8000."}])
    await claude.turn(prompt="Which port?")
    await claude.restart()
    claude.next_reply_is_the_first([{"text": "Still 8000."}])

    resumed = await claude.turn(prompt="And now?")

    assert _answer(resumed) == "Still 8000."
    # The thread itself carries the first exchange: it is not told again.
    last = json.dumps(claude.requests()[-1]["messages"])
    assert "The port is 8000." in last and "<conversation" not in last
    (thread,) = resumed.session.metadata["harness_threads"].values()

    await claude.restart()
    shutil.rmtree(WORKSPACE / ".majordome" / "harness" / "claude" / "config" / "projects")
    claude.next_reply_is_the_first([{"text": "8000, again."}])
    anew = await claude.turn(prompt="Once more?")

    assert _answer(anew) == "8000, again."
    (fresh,) = anew.session.metadata["harness_threads"].values()
    assert fresh["id"] != thread["id"]
    assert "The port is 8000." in json.dumps(claude.requests()[-1]["messages"])


async def test_claude_code_stops_with_its_command_and_answers_the_next_question(
    claude: Cli,
) -> None:
    await claude.setup()
    claude.script(
        [{"tool": "Bash", "input": {"command": "sleep 6; touch /workspace/late"}}, {"text": "Old."}]
    )
    stopping: list[asyncio.Task[None]] = []

    def then(orchestrator: AsyncReActOrchestrator) -> None:
        async def stop() -> None:
            await _asked(claude)
            await asyncio.sleep(1.5)
            await orchestrator.cancel_turn(f"session_{claude.org}")

        stopping.append(asyncio.create_task(stop()))

    await claude.turn(then=then)
    await asyncio.sleep(6)
    assert not (WORKSPACE / "late").exists()
    claude.next_reply_is_the_first([{"text": "Fresh."}])

    assert _answer(await claude.turn(prompt="Again")) == "Fresh."


async def test_claude_code_receives_an_attached_image(claude: Cli) -> None:
    await claude.setup()
    claude.script([{"text": "A pixel."}])
    png = bytes.fromhex(
        "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
        "1f15c4890000000d49444154789c63f8cfc0f01f0005000201fe0200"
        "0000000049454e44ae426082"
    )
    image = AttachmentRef(
        name="a.png",
        mime="image/png",
        sha256="0" * 64,
        size=len(png),
        workspace_path="/workspace/a.png",
        is_image=True,
        data=png,
    )

    outcome = await claude.turn(overlay=TurnOverlay(attachments=(image,)))

    assert _answer(outcome) == "A pixel."
    assert '"type": "image"' in json.dumps(claude.requests()[0]["messages"])


@pytest.mark.parametrize("kind", ["claude_code", "codex"])
async def test_a_follow_up_is_answered_by_the_same_warm_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Nothing the CLI writes after a turn passes for work of its own."""
    cli = Cli(tmp_path, monkeypatch, kind)
    try:
        await cli.setup()
        cli.script([{"text": "One."}, {"text": "Two."}])
        await cli.turn(prompt="First")
        warm = cli.engine._processes[f"session_{cli.org}"]
        await asyncio.sleep(2)

        assert _answer(await cli.turn(prompt="Second")) == "Two."
        assert cli.engine._processes[f"session_{cli.org}"] is warm
    finally:
        await cli.close()


# -- Codex ------------------------------------------------------------------------------


def _valid_requests(lines: list[str], tmp: Path) -> None:
    """Every request and notification sent is one the pinned Codex declares."""
    import jsonschema

    subprocess.run(
        [str(CLI_DIR / "codex"), "app-server", "generate-json-schema", "--out", str(tmp)],
        check=True,
        capture_output=True,
        timeout=60,
    )
    schemas = {
        kind: json.loads((tmp / f"Client{kind}.json").read_text())
        for kind in ("Request", "Notification")
    }
    for line in lines:
        message = json.loads(line)
        if "method" not in message:
            continue  # an answer to Codex's own request
        kind = "Request" if "id" in message else "Notification"
        jsonschema.validate(message, schemas[kind])
        # The schema allows any extra key; a misspelt one must not pass.
        _known_keys(message, schemas[kind])


def _known_keys(message: dict[str, Any], schema: dict[str, Any]) -> None:
    definitions = schema.get("definitions", {})
    for variant in schema.get("oneOf", []):
        if message["method"] not in variant["properties"]["method"].get("enum", []):
            continue
        params = variant["properties"].get("params", {})
        if ref := params.get("$ref"):
            found = definitions[ref.rsplit("/", 1)[-1]]
            # A tagged union (the login's kinds) declares its keys on each variant.
            declared = {
                key
                for variant in (found, *found.get("oneOf", []), *found.get("anyOf", []))
                for key in variant.get("properties", {})
            }
            unknown = set(message.get("params") or {}) - declared
            assert not unknown, f"{message['method']} has no {sorted(unknown)}"


def _command(command: str) -> dict[str, Any]:
    return {"tool": "exec_command", "input": {"cmd": command}}


async def test_codex_runs_commands_and_platform_tools_and_takes_a_late_message(
    codex: Cli, tmp_path: Path
) -> None:
    await codex.setup()
    tasks = {"tasks": [{"id": "1", "title": "Check", "status": "completed"}]}
    codex.script(
        [
            _command("echo from-codex > /workspace/made"),
            {"tool": "update_task_checklist", "namespace": "mcp__majordome", "input": tasks},
            {"text": "First.", "delay": 3},
            {"text": "Noted."},
        ]
    )
    sending: list[asyncio.Task[None]] = []

    # Codex drops the answer it is receiving when a message comes in, and asks its model again: sent
    # during an earlier one, the message would use up the scripted tool call.
    outcome = await codex.turn(then=_steer(codex, "also the README", sending, during=3))

    await asyncio.gather(*sending)
    assert (WORKSPACE / "made").read_text().strip() == "from-codex"
    assert outcome.session.checklist[0]["title"] == "Check"
    assert _received(outcome).count("steered-1") == 1
    assert "also the README" in json.dumps(codex.requests()[-1]["input"])
    _valid_requests(codex.sent, tmp_path / "schema")


async def test_codex_hooks_apply_to_its_commands_in_bypass_mode(codex: Cli) -> None:
    await codex.setup()
    await _hooks(codex)
    codex.script([_command("touch /workspace/deployed"), {"text": "Refused."}])

    outcome = await codex.turn(metadata={"agent_id": codex.agent, "permission_mode": "bypass"})

    assert _answer(outcome) == "Refused."
    assert not (WORKSPACE / "deployed").exists()


async def test_codex_resumes_with_the_sessions_permissions_and_starts_anew_when_gone(
    codex: Cli, tmp_path: Path
) -> None:
    await codex.setup()
    await save_org_config(None, codex.org, "access", {"use_bypass_mode": ["member", "owner"]}, [])
    codex.script([{"text": "The port is 8000."}])
    await codex.turn(
        prompt="Which port?", metadata={"agent_id": codex.agent, "permission_mode": "bypass"}
    )
    await codex.restart()
    record = await codex.store.get_session(f"session_{codex.org}")
    assert record is not None

    def plan(stored: Any) -> None:
        stored.metadata["permission_mode"] = "plan"

    await codex.store.mutate_session(record.session_id, codex.org, plan)
    codex.next_reply_is_the_first([_command("touch /workspace/planned"), {"text": "Read only."}])

    resumed = await codex.turn(prompt="Change it")

    assert _answer(resumed) == "Read only."
    assert not (WORKSPACE / "planned").exists()
    assert "The port is 8000." in json.dumps(codex.requests()[-1]["input"])
    assert any('"thread/resume"' in line for line in codex.sent)
    (thread,) = resumed.session.metadata["harness_threads"].values()

    await codex.restart()
    shutil.rmtree(WORKSPACE / ".majordome")
    codex.next_reply_is_the_first([{"text": "8000, again."}])
    anew = await codex.turn(prompt="Once more?")

    assert _answer(anew) == "8000, again."
    (fresh,) = anew.session.metadata["harness_threads"].values()
    assert fresh["id"] != thread["id"]
    assert "The port is 8000." in json.dumps(codex.requests()[-1]["input"])
    _valid_requests(codex.sent, tmp_path / "schema")


async def test_codex_stop_kills_its_command(codex: Cli) -> None:
    await codex.setup()
    codex.script([_command("sleep 6; touch /workspace/late"), {"text": "Old."}])
    stopping: list[asyncio.Task[None]] = []

    def then(orchestrator: AsyncReActOrchestrator) -> None:
        async def stop() -> None:
            await _asked(codex)
            await asyncio.sleep(1.5)
            await orchestrator.cancel_turn(f"session_{codex.org}")

        stopping.append(asyncio.create_task(stop()))

    await codex.turn(then=then)
    await asyncio.sleep(6)

    assert not (WORKSPACE / "late").exists()


async def test_codex_holds_the_agents_tool_list_and_effort(codex: Cli) -> None:
    await codex.setup(effort="low", whitelisted_tools=["file_read"])
    codex.script([_command("touch /workspace/made"), {"text": "I cannot."}])

    outcome = await codex.turn()

    assert _answer(outcome) == "I cannot."
    assert not (WORKSPACE / "made").exists()
    assert codex.requests()[0]["reasoning"]["effort"] == "low"


async def test_codex_stops_at_the_turns_spend_limit(codex: Cli) -> None:
    await codex.setup()
    await save_org_config(None, codex.org, "budgets", {"max_turn_cost_usd": 0.0001}, [])
    codex.script(
        [
            _command("true"),
            {"text": "Still going.", "delay": 5},
            {"text": "And going."},
        ]
    )

    outcome = await codex.turn()

    final = _status(outcome)
    assert final["status"] == "error" and "spend limit" in str(final["message"]), final
    assert len(codex.requests()) <= 2
    # A stopped Codex turn may leave a command running: its process is not kept.
    assert f"session_{codex.org}" not in codex.engine._processes
