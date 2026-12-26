"""Unit tests for the plan -> execute -> verify gate (Item E1)."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any

from agent_core.checklist import merge_verified_answers, verification_gate_notice
from agent_core.tools.registry import ToolRegistry
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.llm import ChatMessage
from specifications.interfaces.sandbox import ExecResult
from tests.turn_harness import run_turn


def test_verification_gate_triggers_when_files_edited_without_verification() -> None:
    # Scenario: Agent wrote a file, updated checklist marking a task completed, but didn't verify.
    conversation = [
        ChatMessage(role="user", content="Fix the auth vulnerability"),
        ChatMessage(
            role="assistant",
            content="",
            tool_calls=[
                {
                    "id": "c1",
                    "type": "function",
                    "function": {
                        "name": "file_write",
                        "arguments": '{"path": "src/auth.py", "content": "fixed"}',
                    },
                }
            ],
        ),
        ChatMessage(role="tool", content="ok", tool_call_id="c1"),
        ChatMessage(
            role="assistant",
            content="",
            tool_calls=[
                {
                    "id": "c2",
                    "type": "function",
                    "function": {
                        "name": "update_task_checklist",
                        "arguments": '{"tasks": [{"id": "t1", "title": "Patch auth", "status": "completed"}]}',
                    },
                }
            ],
        ),
        ChatMessage(role="tool", content="updated", tool_call_id="c2"),
        ChatMessage(role="assistant", content="All done!"),
    ]

    notice = verification_gate_notice(conversation)
    assert notice is not None
    assert notice.startswith("Verification gate: you changed files in this turn")


def test_verification_gate_passes_when_verification_tool_ran_after_edit() -> None:
    # Scenario: Agent wrote a file, ran tests, and updated checklist.
    conversation = [
        ChatMessage(role="user", content="Fix the auth vulnerability"),
        ChatMessage(
            role="assistant",
            content="",
            tool_calls=[
                {
                    "id": "c1",
                    "type": "function",
                    "function": {
                        "name": "file_write",
                        "arguments": '{"path": "src/auth.py", "content": "fixed"}',
                    },
                }
            ],
        ),
        ChatMessage(role="tool", content="ok", tool_call_id="c1"),
        ChatMessage(
            role="assistant",
            content="",
            tool_calls=[
                {
                    "id": "c2",
                    "type": "function",
                    "function": {
                        "name": "run_tests",
                        "arguments": '{"command": "pytest"}',
                    },
                }
            ],
        ),
        ChatMessage(role="tool", content="1 passed", tool_call_id="c2"),
        ChatMessage(
            role="assistant",
            content="",
            tool_calls=[
                {
                    "id": "c3",
                    "type": "function",
                    "function": {
                        "name": "update_task_checklist",
                        "arguments": '{"tasks": [{"id": "t1", "title": "Patch auth", "status": "completed"}]}',
                    },
                }
            ],
        ),
        ChatMessage(role="tool", content="updated", tool_call_id="c3"),
        ChatMessage(role="assistant", content="All verified and done!"),
    ]

    notice = verification_gate_notice(conversation)
    assert notice is None


def test_verification_gate_does_not_trigger_for_read_only_turns() -> None:
    # Scenario: Turn only ran grep_search and read_file.
    conversation = [
        ChatMessage(role="user", content="Where is login defined?"),
        ChatMessage(
            role="assistant",
            content="",
            tool_calls=[
                {
                    "id": "c1",
                    "type": "function",
                    "function": {
                        "name": "grep_search",
                        "arguments": '{"query": "def login"}',
                    },
                }
            ],
        ),
        ChatMessage(role="tool", content="src/login.py:10", tool_call_id="c1"),
        ChatMessage(role="assistant", content="It is defined at src/login.py:10."),
    ]

    notice = verification_gate_notice(conversation)
    assert notice is None


def _call(call_id: str, name: str, arguments: str) -> ChatMessage:
    return ChatMessage(
        role="assistant",
        content="",
        tool_calls=[
            {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}
        ],
    )


_DONE = '{"tasks": [{"id": "t1", "title": "Fix CI", "status": "completed"}]}'


def test_an_edit_from_an_earlier_turn_does_not_reopen_a_turn_that_only_read_ci() -> None:
    # session_116c1b0bb3: woken by a CI update after the edits; it answered and was sent back
    # to rebuild the project for 23 steps.
    conversation = [
        ChatMessage(role="user", content="Fix the CI errors"),
        _call("c1", "file_edit", '{"path": "ticket/go.mod"}'),
        ChatMessage(role="tool", content="ok", tool_call_id="c1"),
        _call("c2", "update_task_checklist", _DONE),
        ChatMessage(role="tool", content="updated", tool_call_id="c2"),
        ChatMessage(role="assistant", content="Pushed; waiting for CI."),
        ChatMessage(role="user", content="[Automatic turn] All 6 CI checks passed."),
        _call("c3", "github_pull_request", '{"action": "view"}'),
        ChatMessage(role="tool", content="#3816 open", tool_call_id="c3"),
        ChatMessage(role="assistant", content="CI is green. Summary: ..."),
    ]
    assert verification_gate_notice(conversation) is None


def test_a_test_command_run_in_the_shell_counts_as_verification() -> None:
    conversation = [
        ChatMessage(role="user", content="Fix it"),
        _call("c1", "file_edit", '{"path": "a.go"}'),
        ChatMessage(role="tool", content="ok", tool_call_id="c1"),
        _call("c2", "bash_exec", '{"command": "go test ./...", "cwd": "/workspace/svc"}'),
        ChatMessage(role="tool", content="ok", tool_call_id="c2"),
        _call("c3", "update_task_checklist", _DONE),
        ChatMessage(role="tool", content="updated", tool_call_id="c3"),
        ChatMessage(role="assistant", content="Done."),
    ]
    assert verification_gate_notice(conversation) is None


def test_the_reminder_lets_the_agent_finish_when_it_cannot_verify() -> None:
    conversation = [
        ChatMessage(role="user", content="Fix it"),
        _call("c1", "file_edit", '{"path": "a.go"}'),
        ChatMessage(role="tool", content="ok", tool_call_id="c1"),
        _call("c2", "bash_exec", '{"command": "git push", "cwd": "/workspace/svc"}'),
        ChatMessage(role="tool", content="ok", tool_call_id="c2"),
        _call("c3", "update_task_checklist", _DONE),
        ChatMessage(role="tool", content="updated", tool_call_id="c3"),
        ChatMessage(role="assistant", content="Done."),
    ]
    notice = verification_gate_notice(conversation)
    assert notice is not None and "Do not install toolchains" in notice


def test_published_work_and_a_checks_read_count_as_verification() -> None:
    # slack_2ff369f1_…: edits, git_push, git_open_pr, github_pull_request(actions=["checks"]),
    # "Done", then sent back to install Go and buf to check the change locally.
    for name, arguments in (
        ("git_push", '{"path": "/workspace/proto"}'),
        ("git_open_pr", '{"path": "/workspace/proto", "target_branch": "beta"}'),
        ("github_pull_request", '{"actions": ["checks"], "number": 3820}'),
    ):
        conversation = [
            ChatMessage(role="user", content="Implement it and open a PR"),
            _call("c1", "file_edit", '{"path": "pb/cross-models.proto"}'),
            ChatMessage(role="tool", content="ok", tool_call_id="c1"),
            _call("c2", name, arguments),
            ChatMessage(role="tool", content="ok", tool_call_id="c2"),
            _call("c3", "update_task_checklist", _DONE),
            ChatMessage(role="tool", content="updated", tool_call_id="c3"),
            ChatMessage(role="assistant", content="Done — 2 PRs opened."),
        ]
        assert verification_gate_notice(conversation) is None, name


def test_merge_verified_answers() -> None:
    draft = "I modified auth.py to fix the race condition."
    verif = "Ran pytest: 5 passed."
    merged = merge_verified_answers(draft, verif)
    assert "I modified auth.py" in merged
    assert "**Verification:**" in merged
    assert "Ran pytest: 5 passed." in merged

    full = f"{draft}\nMore info."
    assert merge_verified_answers(draft, full) == full
    assert merge_verified_answers(draft, "") == draft
    assert merge_verified_answers("", verif) == verif


def test_an_answer_written_again_after_the_check_replaces_the_draft() -> None:
    draft = "I stopped partway. The protocol is done; the services are blocked. " * 12
    restated = "I've stopped before finishing: protocol committed, services blocked. " * 10
    assert merge_verified_answers(draft, restated) == restated.strip()
    short = "gofmt is clean on the three files."
    assert merge_verified_answers(draft, short).endswith(f"**Verification:**\n{short}")


async def test_the_stored_answer_is_the_one_the_turn_declares_across_a_verification_step() -> None:
    draft = "I fixed the race in auth.py by taking the lock before reading the token."
    confirmation = "Tests pass."
    outcome = await run_turn(
        "verified_answer",
        steps=[
            ("call", "file_write", {"path": "auth.py", "content": "fixed = True\n"}),
            (
                "call",
                "update_task_checklist",
                {"tasks": [{"id": "1", "title": "Fix the race", "status": "completed"}]},
            ),
            ("say", draft),
            ("call", "bash_exec", {"command": "pytest"}),
            ("say", confirmation),
        ],
    )

    answer = outcome.session.conversation_history[-1]
    assert answer.role == "assistant"
    # The draft written before the verification step and what followed it, as the turn said.
    assert answer.content == merge_verified_answers(draft, confirmation)


async def test_a_turn_without_a_verification_step_stores_what_it_streamed() -> None:
    outcome = await run_turn("plain_answer", steps=[("say", "Nothing to change.")])

    assert outcome.session.conversation_history[-1].content == "Nothing to change."


_WRITE = ("call", "file_write", {"path": "auth.py", "content": "x = 1\n"})
_PYTEST = ("call", "bash_exec", {"command": "pytest -q"})


def _gate_requests(outcome: Any) -> list[str]:
    return [
        r.messages[-1].content
        for r in outcome.model.requests
        if "Verification gate" in (r.messages[-1].content or "")
    ]


class _Failing(FakeSandboxDriver):
    """A sandbox whose tests fail."""

    async def exec_command(self, session_id: str, command: str, *a: Any, **k: Any) -> Any:
        if command == "pytest -q":
            return ExecResult(exit_code=1, stdout="3 failed", stderr="", duration_ms=1)
        return await super().exec_command(session_id, command, *a, **k)


async def test_an_answer_after_failing_tests_is_sent_back() -> None:
    steps = [_WRITE, _PYTEST, ("say", "Done."), ("say", "The tests still fail.")]
    outcome = await run_turn("gate_failed", steps=steps, driver=_Failing())

    (notice,) = _gate_requests(outcome)
    assert "latest check failed" in notice


async def test_an_edit_after_the_tests_needs_them_again_without_any_checklist() -> None:
    steps = [_PYTEST, _WRITE, ("say", "Done."), ("say", "Not verified.")]
    outcome = await run_turn("gate_stale", steps=steps)

    assert "nothing has checked them" in _gate_requests(outcome)[0]


async def test_passing_tests_after_the_edit_end_the_turn() -> None:
    outcome = await run_turn("gate_passed", steps=[_WRITE, _PYTEST, ("say", "Done.")])

    assert not _gate_requests(outcome)


def test_what_does_not_check_an_edit() -> None:
    edit = [
        ChatMessage(role="user", content="Fix it"),
        _call("c1", "file_edit", '{"path": "a.py"}'),
        ChatMessage(role="tool", content="ok", tool_call_id="c1"),
    ]
    refused_push = [
        _call("c2", "git_push", "{}"),
        ChatMessage(role="tool", content="Error: could not publish", tool_call_id="c2"),
    ]
    steer = [ChatMessage(role="user", content="also b", name="user_steering")]
    shell_edit = [
        ChatMessage(role="user", content="Fix it"),
        _call("c3", "bash_exec", '{"command": "sed -i s/a/b/ a.py"}'),
        ChatMessage(role="tool", content="[workspace changes: 1 files]", tool_call_id="c3"),
    ]
    for conversation in (edit + refused_push, edit + steer, shell_edit):
        assert verification_gate_notice(conversation) is not None, conversation[-1]


async def test_the_answer_given_before_the_check_survives_a_model_that_goes_silent() -> None:
    steps = [_WRITE, ("say", "The lock was never released."), *[("empty", "stop")] * 3]
    outcome = await run_turn("gate_then_silent", steps=steps)

    answer = outcome.session.conversation_history[-1].content
    assert answer.startswith("The lock was never released.")
    assert "I stopped here" in answer and "has no answer" not in answer


class _Repository(FakeSandboxDriver):
    """Runs commands in a real repository on this machine."""

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path

    async def exec_command(
        self, session_id: str, command: str, *a: Any, workdir: str = "", **k: Any
    ) -> Any:
        done = await asyncio.to_thread(
            subprocess.run,
            ["sh", "-c", command],
            cwd=workdir if workdir.startswith(str(self.path)) else self.path,
            capture_output=True,
            text=True,
            check=False,
        )
        return ExecResult(
            exit_code=done.returncode, stdout=done.stdout, stderr=done.stderr, duration_ms=1
        )


async def test_committing_checked_files_is_not_a_change_but_reverting_one_is(
    tmp_path: Path,
) -> None:
    driver = _Repository(tmp_path)
    await driver.exec_command(
        "s",
        "git init -q . && git config user.email a@b.invalid && git config user.name a "
        "&& echo 1 > a.py && echo 1 > b.py && git add . && git commit -qm one "
        "&& echo 2 > a.py && echo 2 > b.py && echo 2 > 'new file.py' && rm b.py",
    )
    registry = ToolRegistry(driver=driver, session_id="s")

    committed = await registry.call_tool(
        "bash_exec", {"command": "git add -A && git commit -qm two"}
    )
    await driver.exec_command("s", "echo 3 > a.py")
    reverted = await registry.call_tool("bash_exec", {"command": "git checkout -q -- a.py"})

    assert "[workspace changes:" not in committed
    assert "[workspace changes: 1 files]" in reverted
