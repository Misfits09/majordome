"""Codex app-server JSON-RPC: the adapter alone (the contract tests run the pinned CLI)."""

from __future__ import annotations

import json
import tomllib

import pytest
from agent_core.harness.codex import CodexAdapter
from harness_sink import RecordingSink, launch

from specifications.interfaces.harness import HarnessCredential, HarnessSpec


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

    lost = await adapter.on_line(
        json.dumps({"jsonrpc": "2.0", "id": resume["id"], "error": {"message": "no such thread"}})
    )
    # The engine starts a new thread with the whole conversation.
    assert lost is not None and lost.lost_thread and lost.error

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
    key = HarnessCredential(kind="api_key", provider="openai", secret="sk-invented-key")
    fields = {"kind": "codex", "model": "gpt-5.5-codex", "credential": key}
    adapter = CodexAdapter(launch(**fields), RecordingSink())
    files = adapter.config_files(["/x/majordome-harness", "mcp", "--socket", "/tmp/s"])
    config = files[0].content

    assert 'cli_auth_credentials_store = "ephemeral"' in config
    assert not any(key.secret in file.content for file in files)
    assert "ignore_default_excludes = false" in config
    assert "[mcp_servers.majordome]" in config
    assert adapter.secret_fd_env() is None


@pytest.mark.parametrize("denied", [(), ("WebSearch",)])
def test_codex_does_not_search_the_web_for_an_agent_that_may_not(denied: tuple[str, ...]) -> None:
    fields = {"kind": "codex", "model": "gpt-5.5-codex", "disallowed_cli_tools": denied}
    adapter = CodexAdapter(launch(**fields), RecordingSink())

    config = tomllib.loads(adapter.config_files(["/x/majordome-harness", "mcp"])[0].content)

    assert (config.get("web_search") == "disabled") == bool(denied)


@pytest.mark.parametrize("reviews", [False, True])
def test_codex_reads_no_rules_of_the_checkout_in_a_review(reviews: bool) -> None:
    fields = {"kind": "codex", "ignores_checkout_instructions": reviews}
    files = CodexAdapter(launch(**fields), RecordingSink()).config_files(["/x", "mcp"])
    config = tomllib.loads(files[0].content)
    assert config.get("project_doc_max_bytes") == (0 if reviews else None)
    assert files[1].content == "PERSONA"


async def test_the_agents_restrictions_and_effort_reach_codex() -> None:
    sink = RecordingSink()
    adapter = await _ready(
        sink,
        spec=HarnessSpec(kind="codex", reasoning_effort="high"),
        disallowed_cli_tools=("Bash", "Read", "WebSearch"),
    )

    config = adapter.config_files(["majordome-harness", "mcp"])[0].content
    for off in ('web_search = "disabled"', "shell_tool = false", "view_image = false"):
        assert off in config
    # A platform tool may wait a day for a person.
    assert "tool_timeout_sec = 86400" in config

    await adapter.start_turn("go")
    start = _sent(sink)[-1]
    assert start["method"] == "thread/start"
    await adapter.on_line(json.dumps({"id": start["id"], "result": {"thread": {"id": "th-1"}}}))
    turn = _sent(sink)[-1]
    assert turn["method"] == "turn/start" and turn["params"]["effort"] == "high"


async def test_a_turns_growing_diff_shows_each_file_once_until_it_changes() -> None:
    sink = RecordingSink()
    adapter = await _ready(sink)
    await adapter.start_turn("go")

    def update(*parts: str) -> str:
        return json.dumps({"method": "turn/diff/updated", "params": {"diff": "".join(parts)}})

    a = "diff --git a/a.py b/a.py\n+one\n"
    b = "diff --git a/b.py b/b.py\n+two\n"
    await adapter.on_line(update(a, b))
    await adapter.on_line(update(a, b + "+three\n"))

    assert sink.changed == ["a.py", "b.py", "b.py"]


async def test_a_message_codex_refuses_is_not_reported_as_taken() -> None:
    sink = RecordingSink()
    adapter = await _ready(sink)
    await adapter.start_turn("go")
    start = _sent(sink)[-1]
    await adapter.on_line(json.dumps({"id": start["id"], "result": {"thread": {"id": "th-1"}}}))
    turn = _sent(sink)[-1]
    await adapter.on_line(json.dumps({"id": turn["id"], "result": {"turn": {"id": "tu-1"}}}))

    assert await adapter.steer("k1", "stop, use the main branch")
    steer = _sent(sink)[-1]
    assert steer["method"] == "turn/steer" and steer["params"]["expectedTurnId"] == "tu-1"
    await adapter.on_line(json.dumps({"id": steer["id"], "error": {"message": "no active turn"}}))

    assert sink.turned_down == ["k1"] and sink.received == []


def test_a_runner_without_a_key_reads_the_members_codex_login() -> None:
    adapter = CodexAdapter(launch(kind="codex", model="gpt-5.5-codex"), RecordingSink())
    config = tomllib.loads(adapter.config_files(["/x/majordome-harness", "mcp"])[0].content)

    assert config["cli_auth_credentials_store"] == "file"
