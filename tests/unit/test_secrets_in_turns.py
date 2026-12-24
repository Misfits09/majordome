"""Secrets stay out of what a turn publishes and stores, and out of what the model reads.

Whole turns (``tests/turn_harness.py``): a token the agent writes into a command, and the
secret variables of the session's sandbox type, whose names and values match no pattern.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from api.services.sandbox_catalogue import SandboxCatalogue
from api.services.transcript import InMemoryTranscriptStore
from api.services.turn_trace import TurnTraceAccumulator
from config_engine.crypto import CredentialCipher
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.sandbox import ExecResult
from tests.turn_harness import TurnOutcome, run_turn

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
