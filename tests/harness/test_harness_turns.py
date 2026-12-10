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
from typing import Any

import pytest
from agent_core.orchestrator import AsyncReActOrchestrator
from api.models import AgentPersonaModel, HarnessSpecModel
from api.services.personas import save_persona
from api.services.settings import save_org_config
from sandbox_driver.fake_driver import FakeSandboxDriver
from turn_harness import TurnOutcome, run_turn

from specifications.interfaces.agent import SteeringMessage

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
        outcome.session.metadata["harness_threads"]["claude_code:runner"]["id"] == "fake-thread-1"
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
    from api.turns.failure import LAST_TURN_ERROR_KEY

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
