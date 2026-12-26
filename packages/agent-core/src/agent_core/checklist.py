"""Keeping the agent's task checklist honest.

The checklist is the user's view of progress, and models often stop updating it or leave it
half done. The latest ``update_task_checklist`` call in the conversation is the source of truth
(the tool replaces the whole list), so the engine reads it from there and, before it accepts a
final answer, asks the model once to bring the list up to date.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from agent_core.outcomes import call_failed, exit_code, refused
from specifications.interfaces.llm import ChatMessage

TOOL_NAME = "update_task_checklist"
OPEN_STATUSES = frozenset({"pending", "in_progress"})
STALE_AFTER_STEPS = 20

_CHECKBOX_PATTERN = re.compile(r"^\s*-\s*\[([ xX~-])\]\s*(.+)$", re.MULTILINE)
_STATUS_SUFFIX_PATTERN = re.compile(r"\s*[\(\[](in[- ]progress|failed)[\)\]]", flags=re.IGNORECASE)


def tasks_to_plan_markdown(tasks: Sequence[Mapping[str, Any]]) -> str:
    """Format checklist tasks into standard markdown checkboxes for .majordome/PLAN.md."""
    lines = ["# Task Plan", ""]
    for task in tasks:
        title = task.get("title") or task.get("id") or "Untitled task"
        status = str(task.get("status", "pending")).lower()
        check = "x" if status == "completed" else " "
        status_suffix = ""
        if status == "in_progress":
            status_suffix = " (in progress)"
        elif status == "failed":
            status_suffix = " (failed)"
        lines.append(f"- [{check}] {title}{status_suffix}")
    return "\n".join(lines) + "\n"


def parse_plan_markdown(markdown_text: str) -> list[dict[str, Any]]:
    """Parse markdown checkbox items from .majordome/PLAN.md into checklist tasks."""
    tasks: list[dict[str, Any]] = []
    idx = 1
    for match in _CHECKBOX_PATTERN.finditer(markdown_text):
        mark = match.group(1).strip()
        raw_title = match.group(2).strip()

        status = "pending"
        if mark in ("x", "X"):
            status = "completed"
        elif (
            mark in ("~", "-") or "(failed)" in raw_title.lower() or "[failed]" in raw_title.lower()
        ):
            status = "failed"
        elif "(in progress)" in raw_title.lower() or "(in-progress)" in raw_title.lower():
            status = "in_progress"

        cleaned_title = _STATUS_SUFFIX_PATTERN.sub("", raw_title).strip()
        tasks.append(
            {
                "id": str(idx),
                "title": cleaned_title or raw_title,
                "status": status,
            }
        )
        idx += 1
    return tasks


def latest_tasks(conversation: Sequence[ChatMessage]) -> list[dict[str, Any]]:
    """The tasks of the most recent checklist update, or an empty list."""
    for message in reversed(conversation):
        for call in reversed(message.tool_calls or []):
            name = call.get("name")
            args = call.get("arguments")
            if not name and isinstance(call.get("function"), dict):
                name = call["function"].get("name")
                args = call["function"].get("arguments")
            if name != TOOL_NAME:
                continue
            if isinstance(args, str):
                try:
                    args = json.loads(args or "{}")
                except (ValueError, AttributeError):
                    return []
            if isinstance(args, dict):
                tasks = args.get("tasks", [])
                if isinstance(tasks, list):
                    return [task for task in tasks if isinstance(task, dict)]
    return []


def unfinished_notice(conversation: Sequence[ChatMessage]) -> str | None:
    """A reminder naming the open tasks, or ``None`` when there is nothing to reconcile."""
    open_tasks = [t for t in latest_tasks(conversation) if t.get("status") in OPEN_STATUSES]
    if not open_tasks:
        return None
    listed = "\n".join(
        f"- [{t.get('status')}] {t.get('title', t.get('id', '?'))}" for t in open_tasks
    )
    return (
        "Before you answer: your task checklist still has open tasks:\n"
        f"{listed}\n"
        "Call `update_task_checklist` now with the complete list: mark what you finished as "
        "completed, mark what you did not do or abandoned as failed (or drop it if it no "
        "longer applies), and leave nothing pending or in progress. Then give your final answer."
    )


def stale_notice(conversation: Sequence[ChatMessage]) -> str | None:
    """A reminder when work has gone on for a while without the checklist being touched.

    Fires on every ``STALE_AFTER_STEPS``-th assistant step after the last update, so a model that
    ignores it hears it again later, but never on each step.
    """
    if not any(t.get("status") in OPEN_STATUSES for t in latest_tasks(conversation)):
        return None
    since = 0
    for message in reversed(conversation):
        if any(c.get("function", {}).get("name") == TOOL_NAME for c in message.tool_calls or []):
            break
        if message.role == "assistant":
            since += 1
    if since == 0 or since % STALE_AFTER_STEPS:
        return None
    return (
        f"Reminder: you have worked {since} steps without updating your task checklist. If a "
        "task has finished or a new one started, call `update_task_checklist` with the complete "
        "list; otherwise carry on. Never re-send an unchanged list."
    )


EDIT_TOOLS = frozenset(
    {"file_write", "file_edit", "file_replace", "apply_patch", "apply_diff_file", "replace_symbol"}
)
VERIFY_TOOLS = frozenset({"run_tests", "lint", "typecheck", "build"})
PUBLISH_FOR_CI_TOOLS = frozenset({"git_push", "git_open_pr"})
# Shell commands that test, build or check a project: as good a verification as the tools.
_VERIFY_COMMAND = re.compile(
    r"\b(?:go\s+(?:test|build|vet)|golangci-lint|make|mage|pytest|tox|nox|ruff|mypy|tsc|"
    r"eslint|jest|vitest|playwright|cargo\s+(?:test|build|check|clippy)|gradle\w*|mvn\w*|"
    r"dotnet\s+(?:test|build)|(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:test|build|lint|"
    r"typecheck|type-check|check))\b"
)


def _call_name_and_arguments(call: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    raw_function = call.get("function")
    function: dict[str, Any] = raw_function if isinstance(raw_function, dict) else {}
    name = call.get("name") or function.get("name", "")
    raw = call.get("arguments", function.get("arguments"))
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "{}")
        except ValueError:
            raw = {}
    return str(name), raw if isinstance(raw, dict) else {}


def _verifies(name: str, arguments: dict[str, Any]) -> bool:
    if name in VERIFY_TOOLS:
        return True
    if name in ("bash_exec", "process_start"):
        return bool(_VERIFY_COMMAND.search(str(arguments.get("command", ""))))
    # Published work is checked by the project's own CI, which the session then follows; so is
    # waiting for CI or reading a pull request's checks.
    if name in PUBLISH_FOR_CI_TOOLS:
        return True
    if name == "wait_for":
        return arguments.get("target") == "ci_status"
    if name != "github_pull_request":
        return False
    actions = arguments.get("actions")
    requested = actions if isinstance(actions, list) else [arguments.get("action")]
    return "checks" in requested


# Prose has nothing to build or test, and the agent's own notes are not the project's.
_UNCHECKED_SUFFIXES = (".md", ".mdx", ".rst", ".txt")


def _changes(name: str, arguments: dict[str, Any], result: str) -> bool:
    if name in EDIT_TOOLS:
        path = str(arguments.get("path") or "")
        prose = path.endswith(_UNCHECKED_SUFFIXES) or ".majordome/" in path
        return not prose and not call_failed(name, result)
    if name == "merge_subagent_branch":
        return not call_failed(name, result)
    return name == "bash_exec" and "[workspace changes:" in result


def _turn_calls(
    conversation: Sequence[ChatMessage],
) -> Iterator[tuple[str, dict[str, Any], str]]:
    """This turn's calls with their results, in order. A message sent during the turn does not
    start another: what was changed before it still needs its check."""
    start = 0
    for index in range(len(conversation) - 1, -1, -1):
        message = conversation[index]
        if message.role == "user" and message.name != "user_steering":
            start = index
            break
    turn = conversation[start:]
    results = {m.tool_call_id: m.content or "" for m in turn if m.role == "tool"}
    for message in turn:
        for call in message.tool_calls or []:
            name, arguments = _call_name_and_arguments(call)
            yield name, arguments, results.get(str(call.get("id")), "")


def verification_gate_notice(conversation: Sequence[ChatMessage]) -> str | None:
    """A reminder when this turn changed code and its latest check is older than the change, or
    failed.

    Only the current turn counts: an edit an earlier turn already verified, or a turn woken only
    to read CI results, must not send the agent rebuilding a project it has finished with.
    """
    changed = unchecked = failed = False
    for name, arguments, result in _turn_calls(conversation):
        if _changes(name, arguments, result):
            changed = unchecked = True
        # A refused push or a tool that could not start checked nothing.
        if _verifies(name, arguments) and not refused(name, result):
            unchecked, failed = False, exit_code(name, result) != 0
    if not changed or not (unchecked or failed):
        return None
    if not unchecked:
        return (
            "Verification gate: your latest check failed. Fix the cause and run it again, or say "
            "plainly in your answer that it fails and why. Your answer above is kept: reply with "
            "only what changed."
        )
    return (
        "Verification gate: you changed files in this turn and nothing has checked "
        "them since (tests, a build, a linter or CI). Only if the project has a test "
        "or build command that already works in this sandbox, run it once. Do not "
        "install toolchains or set up a build to verify: if no such command works, "
        "say in one line what was not verified. Your answer above is kept: afterwards "
        "reply with only what the check showed, not the whole answer again."
    )


# A reply after the verification step at least this long relative to the draft replaces it.
RESTATED_ANSWER_RATIO = 0.5
# Below this a reply is a confirmation, whatever the draft's length.
RESTATED_ANSWER_MIN_CHARS = 300


def merge_verified_answers(draft_answer: str, verification_text: str) -> str:
    """Combine a substantive pre-verification draft answer with post-verification confirmation.

    Avoids losing the substantive explanation when a verification gate prompts the agent to run
    tests or linters before finishing the turn.
    """
    draft = draft_answer.strip()
    verif = verification_text.strip()
    if not draft:
        return verif
    if not verif:
        return draft
    if draft in verif:
        return verif
    if verif in draft:
        return draft
    # A long reply after the check is the whole answer written again (often reworded), not a
    # confirmation: appending it would show the person the same report twice.
    if len(verif) >= RESTATED_ANSWER_MIN_CHARS and len(verif) >= len(draft) * RESTATED_ANSWER_RATIO:
        return verif
    return f"{draft}\n\n**Verification:**\n{verif}"
