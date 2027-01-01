"""Claude Code's stream-json, as observed on 2.1.333 (``tests/fixtures/harness/claude``)."""

from __future__ import annotations

import json
from pathlib import Path

from agent_core.harness.claude import ClaudeCodeAdapter, checklist_of, quota_of, result_text
from harness_sink import RecordingSink, launch

from specifications.interfaces.harness import HarnessCredential

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "harness" / "claude"


async def _replay(name: str) -> tuple[RecordingSink, list[object]]:
    sink = RecordingSink()
    adapter = ClaudeCodeAdapter(launch(), sink)
    ends = []
    for line in (FIXTURES / name).read_text().splitlines():
        if (end := await adapter.on_line(line)) is not None:
            ends.append(end)
    return sink, ends


async def test_a_plain_answer_names_the_thread_model_usage_quota_and_answer() -> None:
    sink, ends = await _replay("pong.jsonl")

    assert sink.threads == ["03b555ef-15a6-480f-88da-7e1d3358b446"]
    assert set(sink.models) == {"claude-haiku-5-5"}
    usage = sink.usages[0]
    assert (usage.input_tokens, usage.cache_read_tokens, usage.cache_creation_tokens) == (
        2,
        12441,
        7863,
    )
    assert usage.prompt_tokens == 2 + 12441 + 7863
    windows = sink.quotas[0]["windows"]
    assert windows["five_hour"]["utilization"] == 31.0 and windows["seven_day"]["resets_at"]
    assert ends[-1].answer.strip().lower().startswith("pong") and ends[-1].error is None


async def test_tool_calls_become_platform_steps_with_results() -> None:
    sink, ends = await _replay("tools_mcp_approval.jsonl")

    started = [p["name"] for p in sink.of("tool_call")]
    assert started[:3] == ["Skill", "file_write", "bash_exec"]
    assert "remember" in started
    completed = {p["name"]: p for p in sink.of("tool_completed")}
    assert completed["bash_exec"]["status"] in ("completed", "error")
    refused = [p for p in sink.of("tool_completed") if p["status"] == "error"]
    assert refused and "Majordome gate" in refused[0]["result"]
    assert sink.changed and sink.changed[0].endswith("notes.txt")
    assert ends[-1].error is None


async def test_usage_is_counted_once_per_message_even_across_content_blocks() -> None:
    sink = RecordingSink()
    adapter = ClaudeCodeAdapter(launch(), sink)
    usage = {"input_tokens": 1, "output_tokens": 2}
    for block in (
        {"type": "text", "text": "a"},
        {"type": "tool_use", "id": "t1", "name": "Read", "input": {}},
    ):
        await adapter.on_line(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "id": "m1",
                        "model": "claude-sonnet-5-5",
                        "content": [block],
                        "usage": usage,
                    },
                }
            )
        )

    assert len(sink.usages) == 1


async def test_partial_text_is_streamed_once_not_again_with_the_message() -> None:
    sink = RecordingSink()
    adapter = ClaudeCodeAdapter(launch(), sink)
    await adapter.on_line(
        json.dumps(
            {"type": "stream_event", "event": {"type": "message_start", "message": {"id": "m1"}}}
        )
    )
    await adapter.on_line(
        json.dumps(
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": "Hel"},
                },
            }
        )
    )
    await adapter.on_line(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "id": "m1",
                    "model": "claude-sonnet-5-5",
                    "content": [{"type": "text", "text": "Hello"}],
                },
            }
        )
    )

    assert [p["delta"] for p in sink.of("thought")] == ["Hel"]


async def test_a_subagents_steps_nest_under_its_task_and_never_join_the_answer() -> None:
    sink = RecordingSink()
    adapter = ClaudeCodeAdapter(launch(), sink)
    await adapter.on_line(
        json.dumps(
            {
                "type": "stream_event",
                "parent_tool_use_id": "task1",
                "event": {
                    "type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": "child"},
                },
            }
        )
    )
    await adapter.on_line(
        json.dumps(
            {
                "type": "assistant",
                "parent_tool_use_id": "task1",
                "message": {
                    "id": "m2",
                    "model": "claude-sonnet-5-5",
                    "content": [
                        {"type": "tool_use", "id": "c1", "name": "Grep", "input": {"pattern": "x"}}
                    ],
                },
            }
        )
    )

    assert sink.of("thought") == []
    child = sink.of("subagent_tool_call")[0]
    assert child["subagent_id"] == "task1" and child["name"] == "grep_search"


async def test_an_interrupted_turn_and_errors_are_told_apart() -> None:
    adapter = ClaudeCodeAdapter(launch(), RecordingSink())
    interrupted = await adapter.on_line(
        json.dumps(
            {
                "type": "result",
                "subtype": "error_during_execution",
                "terminal_reason": "aborted_streaming",
            }
        )
    )
    limited = await adapter.on_line(
        json.dumps(
            {
                "type": "result",
                "subtype": "error",
                "is_error": True,
                "api_error_status": 429,
                "result": "usage limit reached",
            }
        )
    )
    unknown = await adapter.on_line(
        json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "is_error": True,
                "result": "There's an issue with the selected model (x). It may not exist or you may not have access to it.",
            }
        )
    )

    assert interrupted is not None and interrupted.interrupted
    assert limited is not None and limited.error_kind == "harness_limit"
    assert unknown is not None and unknown.error_kind == "model_not_allowed"


def test_the_command_line_names_every_file_and_never_the_secret() -> None:
    credential = HarnessCredential(
        kind="subscription", provider="anthropic", secret="sk-ant-oat-secret"
    )
    adapter = ClaudeCodeAdapter(
        launch(
            credential=credential,
            thread_id="t-1",
            disallowed_cli_tools=("Bash",),
            max_budget_usd=2.5,
        ),
        RecordingSink(),
    )
    adapter.permission_mode = "plan"

    argv = adapter.argv(
        ["/opt/majordome-harness/bin/majordome-harness", "mcp", "--socket", "/tmp/s"]
    )

    assert argv[argv.index("--permission-mode") + 1] == "plan"
    assert argv[argv.index("--resume") + 1] == "t-1"
    disallowed = argv[argv.index("--disallowedTools") + 1].split(",")
    assert {"Bash", "ScheduleWakeup", "CronCreate", "Monitor", "AskUserQuestion"} <= set(disallowed)
    # The engine holds the turn's cap: the CLI's own counts every turn of a warm process.
    assert "--max-budget-usd" not in argv
    assert not any("secret" in part for part in argv)
    assert adapter.secret_fd_env() == "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"
    assert not any("secret" in value for value in adapter.env().values())


def test_settings_restrict_the_models_and_the_mcp_config_names_the_bridge() -> None:
    adapter = ClaudeCodeAdapter(launch(), RecordingSink())
    files = {
        f.path.rsplit("/", 1)[-1]: f.content
        for f in adapter.config_files(["/x/majordome-harness", "mcp", "--socket", "/tmp/s"])
    }

    assert json.loads(files["settings.json"])["availableModels"] == [
        "claude-sonnet-5-5",
        "claude-haiku-5-5",
    ]
    server = json.loads(files["mcp.json"])["mcpServers"]["majordome"]
    assert server == {
        "type": "stdio",
        "command": "/x/majordome-harness",
        "args": ["mcp", "--socket", "/tmp/s"],
    }
    assert files["persona.md"] == "PERSONA"
    assert adapter.place("skills/review/SKILL.md").endswith("/claude/plugin/skills/review/SKILL.md")


def test_helpers_read_results_todos_and_quota() -> None:
    assert result_text([{"type": "text", "text": "a"}, {"type": "image"}]) == "a\n[image]"
    assert checklist_of([{"content": "Write tests", "status": "in_progress"}]) == [
        {"id": "1", "title": "Write tests", "status": "in_progress"}
    ]
    quota = quota_of({"rateLimitType": "five_hour", "status": "rejected", "resetsAt": 10})
    assert quota["windows"] == {"five_hour": {"status": "rejected", "resets_at": 10}}


async def test_a_streamed_messages_usage_takes_its_final_output_tokens() -> None:
    sink = RecordingSink()
    adapter = ClaudeCodeAdapter(launch(), sink)
    start = {
        "id": "m1",
        "model": "claude-sonnet-5-5",
        "usage": {"input_tokens": 3, "cache_read_input_tokens": 100, "output_tokens": 1},
    }
    lines = [
        {"type": "stream_event", "event": {"type": "message_start", "message": start}},
        # Sent per block while the message is still being written: its output count is partial.
        {
            "type": "assistant",
            "message": {
                "id": "m1",
                "model": "claude-sonnet-5-5",
                "content": [{"type": "text", "text": "a"}],
                "usage": {"input_tokens": 3, "output_tokens": 5},
            },
        },
        {
            "type": "stream_event",
            "event": {"type": "message_delta", "usage": {"output_tokens": 292}},
        },
        {"type": "stream_event", "event": {"type": "message_stop"}},
        {
            "type": "assistant",
            "message": {
                "id": "m1",
                "model": "claude-sonnet-5-5",
                "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {}}],
                "usage": {"input_tokens": 3, "output_tokens": 5},
            },
        },
    ]
    for line in lines:
        await adapter.on_line(json.dumps(line))

    assert len(sink.usages) == 1
    usage = sink.usages[0]
    assert (usage.model, usage.input_tokens, usage.cache_read_tokens, usage.output_tokens) == (
        "claude-sonnet-5-5",
        3,
        100,
        292,
    )
