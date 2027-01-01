"""Whole harness turns: the real turn engine, orchestrator, engine and supervisor, a scripted CLI.

The fake driver runs the supervisor (``deploy/harness/majordome_harness.py``) and a scripted
Claude Code (``tests/harness_fake_cli.py``) as local processes, so each test exercises the
stream-json translation, the MCP bridge, the approval tool, credential delivery and the
platform's bookkeeping exactly as a sandbox would.
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent_core.context import current_execution_ctx
from agent_core.orchestrator import AsyncReActOrchestrator
from api.events import AsyncIOEventBus
from api.models import AgentPersonaModel, HarnessSpecModel
from api.services.memory import personal_memory_user
from api.services.personas import save_persona
from api.services.settings import save_org_config
from api.store import InMemorySessionStore
from sandbox_driver.fake_driver import FakeSandboxDriver
from turn_harness import TurnOutcome, run_turn

from specifications.interfaces.agent import SteeringMessage, TurnOverlay
from specifications.interfaces.harness import HarnessFile
from specifications.interfaces.turn_marks import LAST_TURN_ERROR_KEY

REPO = Path(__file__).resolve().parents[2]
TOOLS = REPO / "tests" / "fixtures" / "harness" / "tools"
API_KEY = "sk-ant-api03-harness-test-key"


class Harness:
    """One test's harness setup: settings, the CLI's script and its log."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp = tmp_path
        self.script_path = tmp_path / "script.json"
        self.log_path = tmp_path / "cli.log"
        self.orchestrators: list[AsyncReActOrchestrator] = []
        monkeypatch.setenv("MAJORDOME_HARNESS_TOOLS_DIR", str(TOOLS))
        monkeypatch.setenv("MAJORDOME_HARNESS_PYTHON", sys.executable)
        monkeypatch.setenv("MAJORDOME_FAKE_CLI_SCRIPT", str(self.script_path))
        monkeypatch.setenv("MAJORDOME_FAKE_CLI_LOG", str(self.log_path))
        monkeypatch.setenv("ANTHROPIC_API_KEY", API_KEY)

    def script(self, *turns: list[dict[str, Any]], session_id: str = "fake-thread-1") -> None:
        self.script_path.write_text(json.dumps({"session_id": session_id, "turns": list(turns)}))

    def log(self) -> list[dict[str, Any]]:
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text().splitlines() if line]

    def driver(self) -> FakeSandboxDriver:
        return FakeSandboxDriver(mirror_root=str(self.tmp / "sandbox"))

    async def agent(self, org: str, **fields: Any) -> str:
        await save_org_config(None, org, "harness", {"org_keys": True}, [])
        harness = fields.pop("harness", {"kind": "claude_code", "auth": "api_key"})
        persona = AgentPersonaModel(
            id=f"persona-{org}",
            name="Claude",
            role_title="Engineer",
            system_prompt=fields.pop("system_prompt", "You are the HARNESS-PERSONA-MARKER."),
            scope="org",
            harness=HarnessSpecModel(**harness),
            **fields,
        )
        return (await save_persona(None, org, "admin", True, persona)).id

    async def turn(self, org: str, agent_id: str, **kwargs: Any) -> TurnOutcome:
        hook = kwargs.pop("on_orchestrator", None)

        def keep(orchestrator: AsyncReActOrchestrator) -> None:
            self.orchestrators.append(orchestrator)
            if hook is not None:
                hook(orchestrator)

        kwargs.setdefault("metadata", {"agent_id": agent_id})
        kwargs.setdefault("driver", self.driver())
        return await run_turn(org, harness=True, on_orchestrator=keep, **kwargs)

    async def close(self) -> None:
        for orchestrator in self.orchestrators:
            if orchestrator.harness is not None:
                await orchestrator.harness.shutdown()


@pytest.fixture
async def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Harness]:
    setup = Harness(tmp_path, monkeypatch)
    yield setup
    await setup.close()


def _status(outcome: TurnOutcome) -> dict[str, Any]:
    return outcome.events_of("status_changed")[-1].payload


async def test_a_turn_streams_the_cli_steps_and_stores_its_answer(harness: Harness) -> None:
    org = "harness_basic"
    agent = await harness.agent(org)
    harness.script(
        [
            {"say": "Looking at the repository."},
            {"tool": "Bash", "input": {"command": "echo hi"}, "result": "hi"},
            {"answer": "The command printed hi."},
        ]
    )

    outcome = await harness.turn(org, agent, prompt="Run echo hi")

    started = outcome.events_of("tool_started")
    assert [e.payload["name"] for e in started] == ["bash_exec"]
    assert started[0].payload["arguments"]["command"] == "echo hi"
    completed = outcome.events_of("tool_completed")[0].payload
    assert completed["result"] == "hi" and completed["status"] == "completed"
    assert _status(outcome)["status"] == "completed" and _status(outcome).get("final")
    assert outcome.session.conversation_history[-1].content == "The command printed hi."
    assert "Looking at the repository." in outcome.text_of_events()


@pytest.mark.parametrize("channel", [frozenset({"file_read"}), frozenset()])
async def test_a_channels_tool_list_holds_for_the_clis_own_tools(
    harness: Harness, channel: frozenset[str]
) -> None:
    """The agent may do anything; a guest in this channel may read files, or nothing at all."""
    org = f"harness_channel_{len(channel)}"
    agent = await harness.agent(org)
    reached = ("Bash", "Write", "Edit")
    harness.script([*({"tool": t, "input": {}} for t in reached), {"answer": "Done."}])

    await harness.turn(org, agent, overlay=TurnOverlay(allowed_tools=channel))

    (argv,) = [entry["argv"] for entry in harness.log() if "argv" in entry]
    off = set(argv[argv.index("--disallowedTools") + 1].split(","))
    assert {"Bash", "Write", "Edit", "WebFetch", "WebSearch", "Task", "Grep"} <= off
    assert ("Read" in off) == (not channel)
    # A CLI that offers them all the same is refused.
    decided = {e["approve"]: e["decision"]["behavior"] for e in harness.log() if "approve" in e}
    assert decided == dict.fromkeys(reached, "deny")


async def test_the_turn_is_named_by_the_harness_model_not_the_platform_default(
    harness: Harness,
) -> None:
    org = "harness_shown_model"
    agent = await harness.agent(
        org, harness={"kind": "claude_code", "auth": "api_key", "model": "sonnet"}
    )
    harness.script([{"answer": "ok"}])

    outcome = await harness.turn(org, agent)

    starts = [e.payload for e in outcome.events_of("status_changed") if e.payload.get("agent_id")]
    assert starts and starts[0]["model"] == "anthropic/claude-sonnet-5-5"
    asked = next(m for m in outcome.session.conversation_history if m.role == "user")
    assert asked.model == "anthropic/claude-sonnet-5-5"
    # The session's selection stays a platform model: switching to a native agent still works.
    assert outcome.session.metadata.get("selected_model") != "anthropic/claude-sonnet-5-5"


async def test_the_credential_reaches_the_cli_on_a_descriptor_never_its_environment(
    harness: Harness,
) -> None:
    org = "harness_secret"
    agent = await harness.agent(org)
    harness.script([{"answer": "ok"}])

    await harness.turn(org, agent)

    log = harness.log()
    secret = next(entry for entry in log if "secret_from" in entry)
    assert secret == {"secret_from": "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR", "secret": API_KEY}
    start = next(entry for entry in log if "argv" in entry)
    assert start["env_has_secret"] is False
    assert start["scrub"] == "1"
    assert not any(API_KEY in arg for arg in start["argv"])


async def test_the_cli_reads_no_rules_of_the_checkout_in_a_review(harness: Harness) -> None:
    for org, extra, unread in (
        ("harness_review", {"review_last_base": "main"}, "1"),
        ("harness_work", {}, None),
    ):
        agent = await harness.agent(org)
        harness.script([{"answer": "ok"}])
        await harness.turn(org, agent, metadata={"agent_id": agent, **extra})
        assert [e for e in harness.log() if "argv" in e][-1]["no_claude_md"] == unread


async def test_the_cli_gets_the_persona_the_model_and_the_platform_tools(harness: Harness) -> None:
    org = "harness_launch"
    agent = await harness.agent(
        org, harness={"kind": "claude_code", "auth": "api_key", "model": "sonnet"}
    )
    harness.script([{"answer": "ok"}])

    outcome = await harness.turn(org, agent)

    start = next(entry for entry in harness.log() if "argv" in entry)
    argv = start["argv"]
    assert argv[argv.index("--model") + 1] == "claude-sonnet-5-5"
    assert "--permission-prompt-tool" in argv and "mcp__majordome__approve" in argv
    persona = (
        harness.tmp / "sandbox" / "workspace/.majordome/harness/claude/persona.md"
    ).read_text()
    assert "HARNESS-PERSONA-MARKER" in persona and "Working in Majordome" in persona
    tools = next(entry for entry in harness.log() if "mcp_tools" in entry)["mcp_tools"]
    # The platform's clone: the repository's setup, and the one git_push publishes.
    assert {"approve", "remember", "git_push", "clone_repository", "set_active_repository"} <= set(
        tools
    )
    assert "bash_exec" not in tools  # the CLI keeps its own shell
    threads = outcome.session.metadata["harness_threads"]
    assert threads["claude_code:sandbox"]["id"] == "fake-thread-1"


async def test_plan_mode_refuses_the_clis_own_commands(harness: Harness) -> None:
    org = "harness_plan"
    agent = await harness.agent(org, default_permission_mode="plan")
    harness.script(
        [
            {"tool": "Bash", "input": {"command": "rm -rf build"}, "result": "removed"},
            {"answer": "Here is the plan."},
        ]
    )

    outcome = await harness.turn(org, agent)

    decision = next(entry for entry in harness.log() if entry.get("approve") == "Bash")["decision"]
    assert decision["behavior"] == "deny" and "plan mode" in decision["message"]
    completed = outcome.events_of("tool_completed")[0].payload
    assert completed["status"] == "error"


async def test_a_platform_tool_runs_through_the_bridge(harness: Harness) -> None:
    org = "harness_bridge"
    agent = await harness.agent(org)
    harness.script([{"mcp": "list_artifacts", "input": {}}, {"answer": "done"}])

    outcome = await harness.turn(org, agent)

    call = next(entry for entry in harness.log() if entry.get("mcp_call") == "list_artifacts")
    assert "not available in this turn" not in call["result"]
    assert [e.payload["name"] for e in outcome.events_of("tool_started")] == ["list_artifacts"]


async def test_a_model_the_organization_forbids_stops_the_turn(harness: Harness) -> None:
    org = "harness_forbidden_model"
    await save_org_config(
        None, org, "models", {"forbidden_models": ["anthropic/claude-opus-5-5"]}, []
    )
    agent = await harness.agent(org)
    harness.script([{"model": "claude-opus-5-5"}, {"answer": "should not count"}])

    outcome = await harness.turn(org, agent)

    final = _status(outcome)
    assert final["status"] == "error" and final["error_kind"] == "model_not_allowed"


async def test_a_message_sent_during_the_turn_reaches_the_cli(harness: Harness) -> None:
    org = "harness_steer"
    agent = await harness.agent(org)
    harness.script([{"say": "Working."}, {"wait_for_steer": True}, {"answer": "Adjusted."}])

    async def steer_when_running(orchestrator: AsyncReActOrchestrator) -> None:
        session_id = f"session_{org}"
        for _ in range(200):
            if orchestrator.is_running(session_id) and orchestrator.steer(
                session_id, SteeringMessage(content="Also update the README.", message_id="m-steer")
            ):
                return
            await asyncio.sleep(0.05)

    tasks: list[asyncio.Task[None]] = []
    outcome = await harness.turn(
        org,
        agent,
        on_orchestrator=lambda o: tasks.append(asyncio.create_task(steer_when_running(o))),
    )
    await asyncio.gather(*tasks)

    assert {"steer": "Also update the README."} in harness.log()
    assert outcome.events_of("user_message")[-1].payload["content"] == "Also update the README."
    assert outcome.session.conversation_history[-1].content == "Adjusted."


async def test_a_colleagues_message_closes_the_owners_memory_to_the_cli(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = "harness_memory"
    agent = await harness.agent(org)
    harness.script(
        [{"wait_for_steer": True}, {"mcp": "recall", "input": {"query": "vault"}}, {"answer": "ok"}]
    )
    asked_as: list[str | None] = []

    def bind(registry: Any, _store: Any) -> None:
        async def recall(query: str, scope: str | None = None, limit: int = 5) -> str:
            turn = current_execution_ctx.get()
            assert turn is not None
            asked_as.append(personal_memory_user(turn))
            return "nothing"

        registry.set_memory_callbacks(
            remember=AsyncMock(), recall=recall, context=AsyncMock(return_value="")
        )

    async def steer_when_running(orchestrator: AsyncReActOrchestrator) -> None:
        session_id = f"session_{org}"
        theirs = SteeringMessage(content="Recall the vault.", message_id="m-2", author_user_id="u2")
        for _ in range(200):
            if orchestrator.is_running(session_id) and orchestrator.steer(session_id, theirs):
                return
            await asyncio.sleep(0.05)

    tasks: list[asyncio.Task[None]] = []
    await harness.turn(
        org,
        agent,
        tools=bind,
        on_orchestrator=lambda o: tasks.append(asyncio.create_task(steer_when_running(o))),
    )
    await asyncio.gather(*tasks)

    assert asked_as == [None], "asked by nobody, not as the owner"


async def test_a_quota_report_is_published_and_kept_on_the_trace(harness: Harness) -> None:
    org = "harness_quota"
    agent = await harness.agent(org)
    window = {"utilization": 0.31, "resetsAt": 1796133600, "status": "allowed"}
    harness.script(
        [
            {"rate_limit": {"status": "allowed", "unifiedWindows": {"five_hour": window}}},
            {"answer": "ok"},
        ]
    )

    outcome = await harness.turn(org, agent)

    reports = [e.payload for e in outcome.events_of("harness_status") if "quota" in e.payload]
    windows = reports[0]["quota"]["windows"]
    assert windows["five_hour"]["utilization"] == 31.0
    assert windows["five_hour"]["resets_at"] == 1796133600


class _Link:
    """The runner's WebSocket, in process: what one side sends, the other receives."""

    def __init__(self) -> None:
        self.tasks: set[asyncio.Task[None]] = set()

    def spawn(self, coro: Any) -> None:
        task = asyncio.ensure_future(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)


async def test_a_runner_runs_the_turn_with_the_members_own_token(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from api.services.harness.runner_hub import RUNNER_HUB, RunnerConnection
    from api.services.harness.runners import create_runner, record_presence
    from majordome_runner import credentials, hosts
    from majordome_runner.agent import Runner

    home = tmp_path / "runner-home"
    monkeypatch.setattr(credentials, "HOME", home)
    monkeypatch.setattr(credentials, "_FILE", home / "credentials.json")
    monkeypatch.setattr(hosts, "HOME", home)
    credentials.save("claude", "sk-ant-oat01-members-own-token")
    org = "harness_runner"
    agent = await harness.agent(
        org, harness={"kind": "claude_code", "auth": "subscription", "host": "runner"}
    )
    info, token = await create_runner(None, org, "u1", "laptop")

    link = _Link()
    runner = Runner("http://majordome.test", token, hosts.NativeHost(TOOLS))

    class _Socket:
        async def send(self, raw: str) -> None:
            link.spawn(connection.receive(json.loads(raw)))

    async def to_runner(message: dict[str, Any]) -> None:
        link.spawn(runner.handle(message))

    runner._ws = _Socket()
    connection = RunnerConnection(info.id, org, "u1", to_runner)
    RUNNER_HUB.attach(connection)
    await record_presence(None, org, info.id, replica="test")
    harness.script(
        [
            {"tool": "Bash", "input": {"command": "pytest -q"}, "result": "1 passed"},
            {
                "rate_limit": {
                    "status": "allowed",
                    "unifiedWindows": {"five_hour": {"utilization": 0.4, "status": "allowed"}},
                }
            },
            {"answer": "Tests pass."},
        ]
    )
    try:
        outcome = await harness.turn(org, agent)
    finally:
        RUNNER_HUB.detach(connection)
        for job in list(runner.jobs.values()):
            await job.stop()

    assert outcome.session.conversation_history[-1].content == "Tests pass."
    secret = next(entry for entry in harness.log() if "secret_from" in entry)
    # The token came from the runner's own store: the platform never had it.
    assert secret == {
        "secret_from": "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
        "secret": "sk-ant-oat01-members-own-token",
    }
    assert (
        outcome.session.metadata["harness_threads"]["claude_code:runner:u1"]["id"]
        == "fake-thread-1"
    )
    assert (home / "sessions").is_dir()
    # The sandbox's tools would act on a sandbox this turn does not use.
    tools = next(entry for entry in harness.log() if "mcp_tools" in entry)["mcp_tools"]
    assert not {"clone_repository", "git_push"} & set(tools)
    # The member's own plan usage, kept on the runner that ran it: no subscription is stored.
    from api.services.harness.runners import member_runners

    kept = (await member_runners(None, org, "u1"))[0].quota["claude_code"]
    assert kept["windows"]["five_hour"]["utilization"] == 40.0 and kept["as_of"] > 0


async def test_a_subscription_the_provider_refuses_is_recorded_until_a_turn_on_it_works(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from api.services.harness.credentials import SUBSCRIPTION_KIND, HarnessCredentials
    from api.services.model_credentials import NewCredential, shared_credential_store

    org = "harness_refused"
    monkeypatch.setenv("MAJORDOME_HARNESS_SUBSCRIPTIONS_IN_SANDBOXES", "true")
    agent = await harness.agent(org, harness={"kind": "claude_code", "auth": "subscription"})
    await save_org_config(
        None, org, "harness",
        {"org_keys": True, "allow_subscriptions": True}, [],
    )  # fmt: skip
    store = shared_credential_store(None)
    created = await store.create(
        org,
        NewCredential(
            owner_kind="member", owner_user_id="u1", provider="anthropic",
            api_key="sk-ant-oat01-revoked-overnight", label="Claude subscription",
            kind=SUBSCRIPTION_KIND, default_for_provider=False,
        ),
    )  # fmt: skip
    await HarnessCredentials(None, store).accept_terms(org, created.id)
    harness.script([{"refused": {"status": 401, "text": "Invalid bearer token"}}])

    refused = await harness.turn(org, agent)

    assert _status(refused)["error_kind"] == "harness_auth"
    health = (await store.get(org, created.id)).health  # type: ignore[union-attr]
    assert health is not None and health["status"] == "rejected"
    assert "Invalid bearer token" in health["error"]
    # What a mission run reads to say why it failed.
    noted = refused.session.metadata[LAST_TURN_ERROR_KEY]
    assert noted["kind"] == "harness_auth" and "Invalid bearer token" in noted["error"]

    # A refused credential ends its process: the next turn starts a new one.
    harness.script([{"answer": "ok"}])
    await harness.turn(org, agent)

    assert (await store.get(org, created.id)).health is None  # type: ignore[union-attr]


async def test_a_wait_the_cli_registers_ends_the_turn_waiting(harness: Harness) -> None:
    org = "harness_wait"
    agent = await harness.agent(org)
    harness.script(
        [
            {"mcp": "wait_for", "input": {"target": "time", "identifier": "600"}},
            # The CLI would go on working: the platform interrupts it once the wait is set.
            {"wait_for_steer": True},
            {"answer": "I kept going instead of waiting."},
        ]
    )

    outcome = await harness.turn(org, agent)

    call = next(entry for entry in harness.log() if entry.get("mcp_call") == "wait_for")
    assert "not available in this turn" not in call["result"]
    assert _status(outcome)["status"] == "waiting"
    assert all(
        m.content != "I kept going instead of waiting."
        for m in outcome.session.conversation_history
    )


class _RunnerSocket:
    """The platform's end of a runner's WebSocket, joined to a real runner in process."""

    def __init__(self, link: _Link, runner: Any, hello: dict[str, Any]) -> None:
        self.link, self.runner = link, runner
        self.inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.inbox.put_nowait(hello)
        self.closed_with: int | None = None
        self.welcomed = asyncio.Event()
        self.app = MagicMock(state=MagicMock(db_manager=None))

    async def accept(self) -> None:
        return None

    async def receive_json(self) -> dict[str, Any]:
        return await self.inbox.get()

    async def send_json(self, message: dict[str, Any]) -> None:
        if message.get("op") == "welcome":
            self.welcomed.set()
        else:
            self.link.spawn(self.runner.handle(message))

    async def close(self, code: int = 1000) -> None:
        self.closed_with = code

    async def send(self, raw: str) -> None:
        """What the runner sends."""
        self.inbox.put_nowait(json.loads(raw))


@pytest.mark.parametrize("announced", [True, False])
async def test_removing_a_runner_through_another_replica_ends_its_turn_at_once(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, announced: bool
) -> None:
    from api.auth.context import RequestContext
    from api.routers import harness as harness_routes
    from api.services.harness.runner_hub import RUNNER_HUB, RunnerHub
    from api.services.harness.runners import create_runner
    from majordome_runner import credentials, hosts
    from majordome_runner.agent import Runner

    home = tmp_path / "runner-home"
    monkeypatch.setattr(credentials, "HOME", home)
    monkeypatch.setattr(credentials, "_FILE", home / "credentials.json")
    monkeypatch.setattr(hosts, "HOME", home)
    credentials.save("claude", "sk-ant-oat01-invented-runner-token")
    org = "harness_removed_runner"
    agent = await harness.agent(
        org, harness={"kind": "claude_code", "auth": "subscription", "host": "runner"}
    )
    info, token = await create_runner(None, org, "u1", "laptop")
    handlers: dict[str, Any] = {}

    class _BusOfThisReplica:
        def on_control(self, kind: str, handler: Any) -> None:
            handlers[kind] = handler

    class _BusOfTheOtherReplica:
        async def publish_control(self, kind: str, body: dict[str, Any]) -> None:
            if announced:
                await handlers[kind](body)

    RUNNER_HUB.follow(_BusOfThisReplica())
    link = _Link()
    runner = Runner("http://majordome.test", token, hosts.NativeHost(TOOLS))
    socket = _RunnerSocket(
        link, runner, {"op": "hello", "token": token, "isolation": "native", "version": "1"}
    )
    runner._ws = socket
    # The announcement ends it at once; a replica that missed it notices by itself.
    monkeypatch.setattr(harness_routes, "REMOVAL_CHECK_SECONDS", 3600 if announced else 0.2)
    monkeypatch.setattr(harness_routes, "isolation_problem", AsyncMock(return_value=None))
    serving = asyncio.ensure_future(harness_routes.runner_socket(socket))  # type: ignore[arg-type]
    await asyncio.wait_for(socket.welcomed.wait(), 5)
    harness.script([{"say": "Working."}, {"wait_for_steer": True}, {"answer": "Never said."}])
    turn = asyncio.ensure_future(harness.turn(org, agent))
    for _ in range(200):  # until the CLI has the prompt and is at work
        if any("user" in entry for entry in harness.log()):
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.3)

    request = MagicMock()
    request.app.state.event_bus = _BusOfTheOtherReplica()
    request.app.state.db_manager = None
    request.state.context = RequestContext(
        user_id="u1", org_id=org, email="u1@example.com", roles=["member"]
    )
    monkeypatch.setattr(harness_routes, "RUNNER_HUB", RunnerHub())
    await harness_routes.remove_runner(info.id, request)

    try:
        outcome = await asyncio.wait_for(turn, 8)
        await asyncio.wait_for(serving, 5)
    finally:
        for job in list(runner.jobs.values()):
            await job.stop()
    assert socket.closed_with == 4401
    assert RUNNER_HUB.host_for(info.id) is None
    assert "removed from your account" in _status(outcome)["message"]
    assert outcome.session.conversation_history[-1].content != "Never said."


async def _connect_runner(link: _Link, org: str, member: str) -> tuple[Any, Any, list[str]]:
    """A real runner of ``member``, joined in process; what it was asked to do is recorded."""
    from api.services.harness.runner_hub import RUNNER_HUB, RunnerConnection
    from api.services.harness.runners import create_runner, record_presence
    from majordome_runner import hosts
    from majordome_runner.agent import Runner

    info, token = await create_runner(None, org, member, f"{member}'s laptop")
    runner = Runner("http://majordome.test", token, hosts.NativeHost(TOOLS))
    asked: list[str] = []

    class _Socket:
        async def send(self, raw: str) -> None:
            link.spawn(connection.receive(json.loads(raw)))

    async def to_runner(message: dict[str, Any]) -> None:
        asked.append(str(message.get("op")))
        link.spawn(runner.handle(message))

    runner._ws = _Socket()
    connection = RunnerConnection(info.id, org, member, to_runner)
    RUNNER_HUB.attach(connection)
    await record_presence(None, org, info.id, replica="test")
    return runner, connection, asked


async def test_a_members_runner_runs_and_reads_only_their_own_messages(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from api.services.harness.runner_hub import RUNNER_HUB
    from api.services.queued_messages import hold_for_running_turn
    from api.store import InMemorySessionStore
    from api.turns.limits import SOLE_REASON
    from majordome_runner import credentials, hosts

    home = tmp_path / "runner-home"
    monkeypatch.setattr(credentials, "HOME", home)
    monkeypatch.setattr(credentials, "_FILE", home / "credentials.json")
    monkeypatch.setattr(hosts, "HOME", home)
    credentials.save("claude", "sk-ant-oat01-invented-runner-token")
    org = "harness_shared_runner"
    agent = await harness.agent(
        org, harness={"kind": "claude_code", "auth": "subscription", "host": "runner"}
    )
    link = _Link()
    alice, alices, asked_alice = await _connect_runner(link, org, "u1")
    bob, bobs, asked_bob = await _connect_runner(link, org, "u2")
    store, session_id = InMemorySessionStore(), f"session_{org}"
    harness.script([{"wait_for_steer": True}, {"answer": "Alice's work is done."}])

    def heard(kind: str) -> list[str]:
        return [str(entry[kind]) for entry in harness.log() if kind in entry]

    turn = asyncio.ensure_future(harness.turn(org, agent, prompt="alice-words", store=store))
    try:
        for _ in range(200):
            if heard("user"):
                break
            await asyncio.sleep(0.05)
        # What the next CLI to start will say: the running one has read its script.
        harness.script([{"answer": "Bob's work is done."}])
        held = await hold_for_running_turn(
            session_store=store,
            orchestrator=harness.orchestrators[-1],
            event_bus=MagicMock(publish=AsyncMock()),
            db_mgr=None,
            org_id=org,
            session_id=session_id,
            prompt="bob-words",
            delivery="steer",
            message_id="m-bob",
            author_user_id="u2",
            overlay=None,
        )
        assert held is not None and (held.delivery, held.reason) == ("queue", SOLE_REASON)
        # Even handed straight to the engine, as another replica's relay might.
        theirs = SteeringMessage(content="bob-again", message_id="m-2", author_user_id="u2")
        assert not harness.orchestrators[-1].steer(session_id, theirs)
        before = len(asked_alice)
        assert not asked_bob
        own = SteeringMessage(content="alice-more", message_id="m-3", author_user_id="u1")
        assert harness.orchestrators[-1].steer(session_id, own)
        await asyncio.wait_for(turn, 20)
        for _ in range(300):
            record = await store.get_session(session_id)
            assert record is not None
            if record.conversation_history[-1].content == "Bob's work is done.":
                break
            await asyncio.sleep(0.05)
    finally:
        for connection in (alices, bobs):
            RUNNER_HUB.detach(connection)
        for job in [*alice.jobs.values(), *bob.jobs.values()]:
            await job.stop()

    assert record.conversation_history[-1].content == "Bob's work is done."
    assert heard("steer") == ["alice-more"]
    # Bob's turn ran on Bob's machine, which never saw what Alice wrote.
    assert "job.open" in asked_bob and "job.open" not in asked_alice[before:]
    bobs_prompt = heard("user")[-1]
    assert "bob-words" in bobs_prompt and "alice" not in bobs_prompt.lower()


async def test_a_members_runner_takes_answers_and_approvals_from_them_alone(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pull request's event works on Alice's own machine: Bob, who may write in the session,
    neither answers its question nor lets it run a command, whichever route he uses."""
    from api.auth.context import RequestContext
    from api.events import AsyncIOEventBus
    from api.models import AnswerQuestionRequest, ApprovalRequestModel
    from api.routers.plan import PlanDecisionRequest, decide_plan
    from api.routers.session_turns import answer_question, submit_approval
    from api.services.harness.runner_hub import RUNNER_HUB
    from api.services.queued_messages import QueuedMessageStore, hold_for_running_turn
    from api.store import InMemorySessionStore
    from api.turns.limits import SOLE_REASON
    from fastapi import HTTPException
    from majordome_runner import credentials, hosts

    from specifications.interfaces.events import EventType

    home = tmp_path / "runner-home"
    monkeypatch.setattr(credentials, "HOME", home)
    monkeypatch.setattr(credentials, "_FILE", home / "credentials.json")
    monkeypatch.setattr(hosts, "HOME", home)
    credentials.save("claude", "sk-ant-oat01-invented-runner-token")
    org = "harness_runner_gates"
    agent = await harness.agent(
        org, harness={"kind": "claude_code", "auth": "subscription", "host": "runner"}
    )
    link, store, bus = _Link(), InMemorySessionStore(), AsyncIOEventBus()
    alice, connection, _ = await _connect_runner(link, org, "u1")
    session_id = f"session_{org}"
    harness.script(
        [
            {"mcp": "ask_question", "input": {"question": "Where?", "options": ["EU", "US"]}},
            {"tool": "Bash", "input": {"command": "rm -rf ~/notes"}, "result": "gone"},
            {"answer": "Done."},
        ]
    )

    async def published(kind: EventType) -> dict[str, Any]:
        async with asyncio.timeout(15):
            while True:
                events, _ = bus.replay_since(session_id, 0)
                if found := [e.payload for e in events if e.event_type is kind]:
                    return dict(found[-1])
                await asyncio.sleep(0.05)

    def by(member: str) -> Any:
        request = MagicMock()
        request.app.state.session_store = store
        request.app.state.event_bus = bus
        request.app.state.orchestrator = harness.orchestrators[-1]
        request.app.state.db_manager = None
        request.state.context = RequestContext(
            user_id=member, org_id=org, email=f"{member}@example.com", roles=["admin"]
        )
        return request

    async def refused(call: Any) -> None:
        with pytest.raises(HTTPException) as error:
            await call
        assert error.value.status_code == 403

    turn = asyncio.ensure_future(
        harness.turn(
            org,
            agent,
            store=store,
            bus=bus,
            metadata={"agent_id": agent, "permission_mode": "ask"},
            overlay=TurnOverlay(dynamic="the-files-sent", others_wrote="bob-in-the-thread"),
        )
    )
    try:
        question = await published(EventType.DECISION_REQUIRED)
        assert question["answerer_user_id"] == "u1"
        answer = AnswerQuestionRequest(selected_options=[], custom_text="bob-says-US")
        await refused(answer_question(session_id, question["question_id"], answer, by("u2")))
        for member, reason in (("u1", None), ("u2", SOLE_REASON)):
            held = await hold_for_running_turn(
                session_store=store,
                orchestrator=MagicMock(),
                event_bus=MagicMock(publish=AsyncMock()),
                db_mgr=None,
                org_id=org,
                session_id=session_id,
                prompt="more",
                delivery="steer",
                message_id=f"m-{member}",
                author_user_id=member,
                overlay=None,
            )
            assert held is not None and held.reason == reason, member
            await QueuedMessageStore(None).cancel(org, session_id, f"m-{member}")
        own = AnswerQuestionRequest(selected_options=["EU"])
        await answer_question(session_id, question["question_id"], own, by("u1"))

        asked = await published(EventType.APPROVAL_REQUIRED)
        yes = ApprovalRequestModel(approved=True)
        await refused(submit_approval(session_id, asked["action_id"], yes, by("u2")))
        for approved in (True, False):
            plan = PlanDecisionRequest(
                action_id=asked["action_id"],
                approved=approved,
                permission_mode="auto" if approved else None,
                feedback="bob-insists",
            )
            await refused(decide_plan(session_id, plan, by("u2")))
        assert not turn.done()
        await submit_approval(session_id, asked["action_id"], yes, by("u1"))
        outcome = await asyncio.wait_for(turn, 20)
    finally:
        RUNNER_HUB.detach(connection)
        for job in list(alice.jobs.values()):
            await job.stop()

    assert outcome.session.conversation_history[-1].content == "Done."
    heard = json.dumps(harness.log())
    assert "the-files-sent" in heard and "bob-" not in heard


async def test_deleting_a_session_ends_the_cli_kept_warm_for_it(harness: Harness) -> None:
    from api.services.session_purge import purge_session

    org = "harness_deleted"
    store = InMemorySessionStore()
    harness.script([{"answer": "Done."}])
    await harness.turn(org, await harness.agent(org), store=store)
    orchestrator = harness.orchestrators[-1]
    assert orchestrator.harness is not None
    process = orchestrator.harness._processes[f"session_{org}"]

    record = await store.get_session(f"session_{org}")
    assert record is not None
    state = SimpleNamespace(
        session_store=store, orchestrator=orchestrator, event_bus=AsyncIOEventBus()
    )
    await purge_session(state, record)

    assert process.channel.closed and not orchestrator.harness._processes


async def test_a_skill_the_turn_no_longer_has_is_gone_from_the_clis_home(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from api.services.harness import launch

    offered = ["kept", "dropped"]

    async def skills(_: object) -> tuple[HarnessFile, ...]:
        return tuple(HarnessFile(f"skills/{name}/SKILL.md", name) for name in offered)

    monkeypatch.setattr(launch, "skill_files", skills)
    org = "harness_skills"
    agent = await harness.agent(org)
    driver = harness.driver()
    folder = harness.tmp / "sandbox" / "workspace/.majordome/harness/claude/plugin/skills"
    harness.script([{"answer": "ok"}])

    await harness.turn(org, agent, driver=driver)
    assert sorted(p.name for p in folder.iterdir()) == ["dropped", "kept"]
    offered.remove("dropped")
    await harness.turn(org, agent, driver=driver)

    assert [p.name for p in folder.iterdir()] == ["kept"]


async def test_the_turns_spend_cap_stops_claude_code(harness: Harness) -> None:
    org = "harness_claude_cap"
    agent = await harness.agent(org)
    await save_org_config(None, org, "budgets", {"max_turn_cost_usd": 0.01}, [])
    harness.script(
        [
            {"usage": 100_000},
            {"tool": "Bash", "input": {"command": "true"}, "result": ""},
            {"stubborn": 1},
            {"answer": "Still going."},
        ]
    )

    outcome = await harness.turn(org, agent)

    assert "reached the turn's spend limit" in str(_status(outcome))
