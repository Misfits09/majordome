"""Secrets stay out of what a turn publishes and stores, and out of what the model reads.

Whole turns (``tests/turn_harness.py``): a token the agent writes into a command, and the
secret variables of the session's sandbox type, whose names and values match no pattern.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent_core.orchestrator import AsyncReActOrchestrator
from api.events import AsyncIOEventBus
from api.services.compaction import InMemoryCompactionStore
from api.services.redaction import Redactor
from api.services.sandbox_catalogue import SandboxCatalogue
from api.services.settings import save_org_config
from api.services.subagent_transcripts import get_subagent_transcript_store
from api.services.transcript import InMemoryTranscriptStore
from api.services.turn_trace import TurnTraceAccumulator
from api.turns.context import TurnState
from api.turns.events import TurnEventHandlers
from config_engine.crypto import CredentialCipher
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.agent import AgentEvent
from specifications.interfaces.sandbox import ExecResult
from tests.turn_harness import SCRIPTED_SUMMARY, ScriptedModel, TurnOutcome, run_turn

TOKEN = "sk-or-v1-9f8e7d6c5b4a39281706f5e4d3c2b1a0"
# Names and values no pattern knows: only knowing the values removes them.
PASSWORD = "q7Lk2-warehouse-prod-93ab"
LICENCE = "blue heron over the marsh\nsecond line of the licence text"


class EnvDriver(FakeSandboxDriver):
    """Answers ``env`` and ``printenv`` from the environment the command really received."""

    async def exec_command(
        self, session_id: str, command: str, *args: Any, **kwargs: Any
    ) -> ExecResult:
        result = await super().exec_command(session_id, command, *args, **kwargs)
        env = self.merged_env(session_id, kwargs.get("env"))
        if command == "env":
            printed = "\n".join(f"{name}={value}" for name, value in env.items())
        elif command.startswith("printenv "):
            printed = env.get(command.split()[1], "")
        else:
            return result
        return ExecResult(exit_code=0, stdout=printed, stderr="", duration_ms=1)


@pytest.fixture
def traced(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []
    record = TurnTraceAccumulator.record_tool_call

    def keep(self: TurnTraceAccumulator, tool_call: Any) -> None:
        calls.append(dict(tool_call))
        record(self, tool_call)

    monkeypatch.setattr(TurnTraceAccumulator, "record_tool_call", keep)
    return calls


async def _stored(outcome: TurnOutcome, transcript: InMemoryTranscriptStore, org: str) -> str:
    """Everything the turn published and stored, as one text."""
    log = await transcript.load(f"session_{org}", org)
    return "\n".join(
        [
            outcome.text_of_events(),
            json.dumps([m.__dict__ for m in outcome.session.conversation_history], default=str),
            json.dumps([m.__dict__ for m in log], default=str),
        ]
    )


async def test_a_token_in_a_command_is_in_no_event_history_transcript_or_trace(
    traced: list[Any],
) -> None:
    transcript = InMemoryTranscriptStore()
    command = f"curl -H 'Authorization: Bearer {TOKEN}' https://api.example.com"

    outcome = await run_turn(
        "org_arg_secret",
        script=[("bash_exec", {"command": command})],
        transcript_store=transcript,
    )

    assert any(TOKEN in call for _, call in outcome.driver.exec_calls), "the command ran whole"
    assert TOKEN not in await _stored(outcome, transcript, "org_arg_secret")
    assert traced and TOKEN not in json.dumps(traced, default=str)
    completed = outcome.events_of("tool_completed")[0].payload["arguments"]
    assert completed["command"].startswith("curl -H") and "[REDACTED:" in completed["command"]


async def test_a_sandbox_types_secrets_never_reach_the_model_or_the_record(
    monkeypatch: pytest.MonkeyPatch, traced: list[Any]
) -> None:
    monkeypatch.setattr(SandboxCatalogue, "_MEMORY", {})
    org = "org_env_secret"
    cipher = CredentialCipher()
    entry = await SandboxCatalogue(None).create(
        org,
        name="Warehouse",
        image="majordome-sandbox:dev",
        env=[
            {"name": "WAREHOUSE_DB_PASSWORD", "value": PASSWORD, "secret": True},
            {"name": "LICENCE", "value": LICENCE, "secret": True},
            {"name": "WAREHOUSE_HOST", "value": "db.warehouse.internal", "secret": False},
        ],
    )
    assert cipher.decrypt(str(entry.env[0]["value"])) == PASSWORD
    transcript = InMemoryTranscriptStore()

    outcome = await run_turn(
        org,
        script=[
            ("bash_exec", {"command": "env"}),
            ("bash_exec", {"command": "printenv WAREHOUSE_DB_PASSWORD"}),
        ],
        metadata={"sandbox_id": entry.id},
        driver=EnvDriver(),
        transcript_store=transcript,
        final_text="Done.",
    )

    seen = json.dumps(
        [[m.__dict__ for m in r.messages] for r in outcome.model.requests], default=str
    )
    everywhere = seen + await _stored(outcome, transcript, org) + json.dumps(traced, default=str)
    assert PASSWORD not in everywhere
    assert "blue heron" not in everywhere and "second line of the licence" not in everywhere
    # What is not secret stays readable, and the model is told something was taken out.
    assert "db.warehouse.internal" in seen and "[REDACTED:secret_variable]" in seen


async def test_an_approval_request_shows_and_stores_no_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested: list[Any] = []
    record = TurnTraceAccumulator.record_approval_request

    def keep(self: TurnTraceAccumulator, payload: Any) -> None:
        requested.append(dict(payload))
        record(self, payload)

    monkeypatch.setattr(TurnTraceAccumulator, "record_approval_request", keep)
    command = f"curl -H 'Authorization: Bearer {TOKEN}' https://api.example.com"

    def refuse_at_once(orchestrator: AsyncReActOrchestrator) -> None:
        register = orchestrator.gates.register_approval

        def register_and_refuse(action_id: str, session_id: str, *args: Any) -> None:
            register(action_id, session_id, *args)
            orchestrator.gates.submit_human_approval(session_id, action_id, False)

        monkeypatch.setattr(orchestrator.gates, "register_approval", register_and_refuse)

    outcome = await run_turn(
        "org_ask_secret",
        script=[("bash_exec", {"command": command})],
        metadata={"permission_mode": "ask"},
        on_orchestrator=refuse_at_once,
    )

    [asked] = [e.payload for e in outcome.events_of("approval_required")]
    assert asked["policy_decision"] == "require_human"
    assert "[REDACTED:" in asked["command_or_path"]
    assert "[REDACTED:" in asked["arguments"]["command"]
    assert requested and TOKEN not in json.dumps(requested, default=str)
    assert TOKEN not in outcome.text_of_events()
    # A rule saved from the redacted command would never match the real one.
    assert asked["remember_options"] == ["session"]


async def test_what_the_model_writes_and_what_a_diff_shows_hold_no_secret(
    monkeypatch: pytest.MonkeyPatch, traced: list[Any]
) -> None:
    """Secrets quoted before a tool call, in reasoning, in the checklist, and on the context
    lines of a diff whose edit does not touch them."""
    monkeypatch.setattr(SandboxCatalogue, "_MEMORY", {})
    org = "org_prose_secret"
    entry = await SandboxCatalogue(None).create(
        org,
        name="Warehouse",
        image="majordome-sandbox:dev",
        env=[{"name": "WAREHOUSE_DB_PASSWORD", "value": PASSWORD, "secret": True}],
    )
    transcript = InMemoryTranscriptStore()
    config = f"host = 'db'\npassword = '{PASSWORD}'\nretries = 1\n"
    said = f"The password is {PASSWORD} and the token {TOKEN}."

    outcome = await run_turn(
        org,
        steps=[
            ("call", "file_write", {"path": "config.py", "content": config}),
            (
                "say_and_call",
                said,
                "file_edit",
                {"path": "config.py", "target_block": "retries = 1", "replacement_block": "r = 2"},
            ),
            (
                "think_and_call",
                said,
                "update_task_checklist",
                {"tasks": [{"id": "1", "title": said, "status": "pending"}]},
            ),
            ("say", said),
        ],
        metadata={"sandbox_id": entry.id},
        transcript_store=transcript,
    )

    diffs = [e.payload["diff_content"] for e in outcome.events_of("file_diff")]
    assert len(diffs) == 2 and "[REDACTED:secret_variable]" in diffs[1]
    everywhere = (
        await _stored(outcome, transcript, org)
        + json.dumps(traced, default=str)
        + json.dumps([outcome.session.checklist, outcome.session.metadata], default=str)
    )
    assert PASSWORD not in everywhere and TOKEN not in everywhere
    # The prose is still there around what was taken out.
    assert "The password is [REDACTED:secret_variable] and the token" in everywhere


async def test_the_models_own_code_is_stored_as_it_wrote_it() -> None:
    code = (
        "user.password = form.password\nif not password: raise ValueError\n"
        'TOKEN = "Bearer-Token-1"\n'
    )
    transcript = InMemoryTranscriptStore()

    await run_turn(
        "org_own_code",
        script=[("file_write", {"path": "login.py", "content": code})],
        transcript_store=transcript,
        final_text=code,
    )

    log = await transcript.load("session_org_own_code", "org_own_code")
    [call] = [c for m in log if m.tool_calls for c in m.tool_calls]
    assert json.loads(call["function"]["arguments"])["content"] == code
    said = [m.content for m in log if m.role == "assistant" and m.content]
    assert said and set(said) == {code}


async def _warehouse(org: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """A sandbox type of ``org`` holding ``PASSWORD`` in a secret variable."""
    monkeypatch.setattr(SandboxCatalogue, "_MEMORY", {})
    entry = await SandboxCatalogue(None).create(
        org,
        name="Warehouse",
        image="majordome-sandbox:dev",
        env=[{"name": "WAREHOUSE_DB_PASSWORD", "value": PASSWORD, "secret": True}],
    )
    return str(entry.id)


async def test_a_compaction_checkpoint_stores_no_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """A summary is written from the live history, secrets the model wrote included."""
    org = "org_compacted_secret"
    sandbox = await _warehouse(org, monkeypatch)
    await save_org_config(None, org, "models", {"context_windows": {"*": 8_000}}, [])
    compactions = InMemoryCompactionStore()
    model = ScriptedModel(
        steps=[("call", "bash_exec", {"command": f"echo step {n}"}) for n in range(60)],
        summary_text=f"{SCRIPTED_SUMMARY}\n- connected with {PASSWORD} and {TOKEN}",
    )

    await run_turn(
        org,
        model=model,
        metadata={"sandbox_id": sandbox},
        transcript_store=InMemoryTranscriptStore(),
        compaction_store=compactions,
    )

    checkpoints = await compactions.list_compactions(f"session_{org}", org)
    stored = json.dumps(
        [[c.summary, [m.__dict__ for m in c.compacted_messages]] for c in checkpoints],
        default=str,
    )
    assert "connected with [REDACTED:secret_variable]" in stored
    assert PASSWORD not in stored and TOKEN not in stored


async def test_a_subagents_stored_transcript_holds_no_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = "org_child_secret"
    sandbox = await _warehouse(org, monkeypatch)
    found = f"Found {PASSWORD} and {TOKEN}."

    outcome = await run_turn(
        org,
        steps=[
            ("call", "delegate_subagent", {"role": "researcher", "task": f"Try {TOKEN}"}),
            ("say", found),
        ],
        metadata={"sandbox_id": sandbox},
    )

    store = get_subagent_transcript_store(None)
    records = await store.list_transcripts(f"session_{org}", org)
    stored = json.dumps([asdict(r) for r in records], default=str)
    assert records and "[REDACTED:" in stored
    assert PASSWORD not in stored and TOKEN not in stored
    assert PASSWORD not in outcome.text_of_events() and TOKEN not in outcome.text_of_events()


async def test_a_background_childs_event_does_not_cut_a_secret_in_two() -> None:
    bus = AsyncIOEventBus()
    ctx = MagicMock(state=TurnState(), session_id="s_split", redactor=Redactor(values=[PASSWORD]))
    ctx.req.event_bus, ctx.audit = bus, AsyncMock()
    handlers = TurnEventHandlers(ctx)  # type: ignore[arg-type]

    async def say(delta: str) -> None:
        await handlers.handle(AgentEvent("thought", "s_split", {"delta": delta}))

    await say(f"It is {PASSWORD[:9]}")
    await handlers.handle(AgentEvent("model_usage", "s_split", {"role": "subagent"}))
    await handlers.handle(AgentEvent("subagent_progress", "s_split", {"subagent_id": "sa_1"}))
    await say(f"{PASSWORD[9:]} indeed.")
    await handlers.flush()

    events, _ = bus.replay_since("s_split", 0)
    streamed = "".join(e.payload["delta"] for e in events if "delta" in e.payload)
    assert streamed == "It is [REDACTED:secret_variable] indeed."


LOGIN = """def login(user: str, password: str) -> None:
    client_secret = settings.client_secret
    connect(
        password=password2,
        secret=secretV2,
    )
"""


async def test_the_agent_reads_ordinary_code_as_it_is_and_never_writes_a_redaction_mark() -> None:
    stored = "q7Lk2-Warehouse-93ab"
    driver = FakeSandboxDriver(seed_files={"auth.py": LOGIN, ".env": f"DB_PASSWORD={stored}\n"})

    outcome = await run_turn(
        "org_login_code",
        driver=driver,
        script=[
            ("file_read", {"path": "auth.py", "line_numbers": False}),
            (
                "file_edit",
                {
                    "path": "auth.py",
                    "target_block": "def login(user: str, password: str) -> None:",
                    "replacement_block": "def login(user: str, password: str) -> bool:",
                },
            ),
            ("file_read", {"path": ".env"}),
            (
                "file_write",
                {"path": ".env", "content": "DB_PASSWORD=[REDACTED:assignment]\nDEBUG=1\n"},
            ),
            (
                "file_edit",
                {
                    "path": ".env",
                    "target_block": "DB_PASSWORD=[REDACTED:assignment]",
                    "replacement_block": "DB_PASSWORD=[REDACTED:assignment]\nDEBUG=1",
                },
            ),
        ],
    )

    last = [r for r in outcome.model.requests if r.tools][-1]
    results = [m.content or "" for m in last.messages if m.role == "tool"]
    assert results[0] == LOGIN
    assert "Successfully edited" in results[1]
    assert stored not in results[2] and "[REDACTED:assignment]" in results[2]
    assert "nothing was written" in results[3] and "mark that hides a secret" in results[4]
    session = "session_org_login_code"
    assert await driver.read_file(session, "auth.py") == LOGIN.replace("-> None", "-> bool")
    assert await driver.read_file(session, ".env") == f"DB_PASSWORD={stored}\n"
