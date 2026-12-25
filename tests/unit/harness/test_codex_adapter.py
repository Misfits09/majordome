"""Codex app-server JSON-RPC, as OpenAI documents it (fields read tolerantly)."""

from __future__ import annotations

import json
import tomllib

import pytest
from agent_core.harness.codex import CodexAdapter
from harness_sink import RecordingSink, launch

from specifications.interfaces.harness import HarnessCredential


def _sent(sink: RecordingSink) -> list[dict[str, object]]:
    return [json.loads(line) for line in sink.sent]


async def _ready(sink: RecordingSink, **fields: object) -> CodexAdapter:
    adapter = CodexAdapter(launch(kind="codex", model="gpt-5.5-codex", **fields), sink)
    await adapter.begin()
    await adapter.on_line(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}))
    return adapter


async def test_the_api_key_goes_over_stdin_after_the_handshake() -> None:
    sink = RecordingSink()
    credential = HarnessCredential(kind="api_key", provider="openai", secret="sk-openai-x")
    await _ready(sink, credential=credential)

    methods = [m.get("method") for m in _sent(sink)]
    assert methods == ["initialize", "initialized", "account/login/start"]
    assert _sent(sink)[2]["params"] == {"type": "apiKey", "apiKey": "sk-openai-x"}


async def test_a_turn_starts_once_the_thread_exists_and_streams_its_items() -> None:
    sink = RecordingSink()
    adapter = await _ready(sink)
    await adapter.start_turn("Fix the bug")
    assert "turn/start" not in [m.get("method") for m in _sent(sink)]
    await adapter.on_line(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "result": {"thread": {"id": "th-1", "model": "gpt-5.5-codex"}},
            }
        )
    )
    turn = _sent(sink)[-1]
    assert turn["method"] == "turn/start" and turn["params"]["threadId"] == "th-1"
    assert sink.threads == ["th-1"] and sink.models == ["gpt-5.5-codex"]

    await adapter.on_line(
        json.dumps(
            {
                "method": "item/started",
                "params": {
                    "item": {"id": "i1", "type": "commandExecution", "command": ["pytest", "-q"]}
                },
            }
        )
    )
    await adapter.on_line(
        json.dumps(
            {
                "method": "item/completed",
                "params": {
                    "item": {
                        "id": "i1",
                        "type": "commandExecution",
                        "aggregatedOutput": "1 passed",
                        "exitCode": 0,
                    }
                },
            }
        )
    )
    await adapter.on_line(
        json.dumps({"method": "item/agentMessage/delta", "params": {"delta": "Fixed."}})
    )
    await adapter.on_line(
        json.dumps(
            {
                "method": "thread/tokenUsage/updated",
                "params": {
                    "tokenUsage": {
                        "last": {"inputTokens": 100, "cachedInputTokens": 60, "outputTokens": 5},
                        "modelContextWindow": 400000,
                    }
                },
            }
        )
    )
    end = await adapter.on_line(
        json.dumps(
            {"method": "turn/completed", "params": {"turn": {"id": "tu1", "status": "completed"}}}
        )
    )

    assert sink.of("tool_call")[0]["name"] == "bash_exec"
    assert sink.of("tool_completed")[0]["result"] == "1 passed"
    assert sink.usages[0].cache_read_tokens == 60 and sink.usages[0].input_tokens == 40
    assert end is not None and end.answer == "Fixed."


async def test_approval_requests_are_judged_by_the_platform() -> None:
    sink = RecordingSink(refuse={"bash_exec": "Blocked: plan mode"})
    adapter = await _ready(sink)

    await adapter.on_line(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 77,
                "method": "item/commandExecution/requestApproval",
                "params": {"command": "rm -rf x"},
            }
        )
    )

    assert sink.gated[0].name == "bash_exec" and sink.gated[0].arguments["command"] == "rm -rf x"
    assert _sent(sink)[-1] == {"jsonrpc": "2.0", "id": 77, "result": {"decision": "decline"}}


async def test_a_lost_thread_starts_a_new_one_and_failures_carry_their_kind() -> None:
    sink = RecordingSink()
    adapter = await _ready(sink, thread_id="gone")
    resume = _sent(sink)[-1]
    assert resume["method"] == "thread/resume"

    await adapter.on_line(
        json.dumps({"jsonrpc": "2.0", "id": resume["id"], "error": {"message": "no such thread"}})
    )
    assert _sent(sink)[-1]["method"] == "thread/start"

    end = await adapter.on_line(
        json.dumps(
            {
                "method": "turn/completed",
                "params": {
                    "turn": {"status": "failed", "error": {"message": "usageLimitExceeded"}}
                },
            }
        )
    )
    assert end is not None and end.error_kind == "harness_limit"


def test_the_config_keeps_credentials_out_of_files_and_commands() -> None:
    adapter = CodexAdapter(launch(kind="codex", model="gpt-5.5-codex"), RecordingSink())
    config = adapter.config_files(["/x/majordome-harness", "mcp", "--socket", "/tmp/s"])[0].content

    assert 'cli_auth_credentials_store = "ephemeral"' in config
    assert "ignore_default_excludes = false" in config
    assert "[mcp_servers.majordome]" in config
    assert adapter.secret_fd_env() is None


@pytest.mark.parametrize("denied", [(), ("WebSearch",)])
def test_codex_does_not_search_the_web_for_an_agent_that_may_not(denied: tuple[str, ...]) -> None:
    fields = {"kind": "codex", "model": "gpt-5.5-codex", "disallowed_cli_tools": denied}
    adapter = CodexAdapter(launch(**fields), RecordingSink())

    config = tomllib.loads(adapter.config_files(["/x/majordome-harness", "mcp"])[0].content)

    assert (config.get("web_search") == "disabled") == bool(denied)
