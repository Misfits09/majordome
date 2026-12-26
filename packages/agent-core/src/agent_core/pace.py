"""Reminders about the pace of a turn: researching for too long, and reading one file at a time.

Also here, for the same reason (the engine says so when the conversation shows it): a turn that
keeps failing on its environment instead of its code, and one that works around the platform's
git credential.

An agent given a task it could start at once can spend most of its time reasoning and reading, one
call per step, before it changes anything: each step costs a model round trip with the whole
context, and long reasoning costs minutes. The prompt asks for fast decisions and for independent
calls in ONE step; models still drift, so the engine says so when the conversation shows it.

A third drift is reading the source of the libraries a task uses, file after file, to confirm what
their documentation already says.

Like the checklist reminder they are derived from the conversation (nothing is stored), fire on
every Nth step rather than on each, and are rendered at the end of a request only.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence

from agent_core.checklist import EDIT_TOOLS
from agent_core.context_policy import find_turn_user_index
from agent_core.outcomes import call_failed
from agent_core.tools.offload import OUTPUT_DIRECTORY
from agent_core.tools.shell_intent import ShellIntent, shell_intents
from specifications.interfaces.llm import ChatMessage

# Steps of a turn without a change before the agent is asked to decide, and again every so often.
RESEARCH_REMINDER_EVERY = 10
# Consecutive steps of a single read before the agent is asked to batch, and again every so often.
BATCH_REMINDER_EVERY = 4
READ_TOOLS = frozenset({"file_read", "grep_search", "glob_files", "list_dir", "code_search"})
# Matched without the /workspace prefix: commands often `cd /workspace` first.
TOOL_OUTPUT_DIR = OUTPUT_DIRECTORY.removeprefix("/workspace/")
_SCRIPT_WRITE = re.compile(r"\.write\(|\.write_text\(|open\([^)]*,\s*['\"][wa]")
# Where package managers keep the source of third-party dependencies.
DEPENDENCY_SOURCE_MARKERS = (
    "/pkg/mod/",
    "node_modules/",
    "site-packages/",
    ".cargo/registry/",
    ".m2/repository/",
    ".gradle/caches/",
)
# Calls into that source, over the turn, before the agent is asked to stop, and again every so often.
DEPENDENCY_REMINDER_EVERY = 3
# Environment failures among the last tool results before the agent is asked to hand back.
ENVIRONMENT_WINDOW = 30
ENVIRONMENT_REMINDER_EVERY = 6
_ENVIRONMENT_FAILURES = re.compile(
    r"unauthorized|forbidden|permission denied|authentication failed|expired|"
    r"could not resolve host|no such host|connection refused|connection timed out|"
    r"network is unreachable|tls handshake|terminal prompts disabled|could not read username",
    re.IGNORECASE,
)
# Arguments that rewrite or imitate the remote the platform's git gateway stands behind.
_CREDENTIAL_WORKAROUNDS = re.compile(
    r"insteadof|git_config_(?:key|value|count)|x-majordome-git|fake-origin|git-gateway",
    re.IGNORECASE,
)


def _calls(message: ChatMessage) -> list[str]:
    return [str((c.get("function") or {}).get("name") or "") for c in message.tool_calls or []]


def _shell_commands(message: ChatMessage) -> list[str]:
    commands: list[str] = []
    for call in message.tool_calls or []:
        function = call.get("function") or {}
        if function.get("name") != "bash_exec":
            continue
        try:
            arguments = json.loads(function.get("arguments") or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(arguments, dict) and isinstance(arguments.get("command"), str):
            commands.append(arguments["command"])
    return commands


def _changes_files(message: ChatMessage) -> bool:
    """Whether the step changed files: an edit tool, a commit, or a shell command that writes
    (a redirect, ``sed -i``, or a script that writes files, as bulk edits are done)."""
    if any(name in EDIT_TOOLS or name == "git_commit" for name in _calls(message)):
        return True
    return any(
        ShellIntent.EDIT in shell_intents(command) or _SCRIPT_WRITE.search(command)
        for command in _shell_commands(message)
    )


def _processes_tool_output(message: ChatMessage) -> bool:
    return any(TOOL_OUTPUT_DIR in command for command in _shell_commands(message))


def _is_elsewhere(step: list[str], message: ChatMessage) -> bool:
    """A step on an MCP server, or on what one returned: not research into the code."""
    return any(name.startswith("mcp__") for name in step) or _processes_tool_output(message)


def _dependency_reads(message: ChatMessage) -> int:
    """How many of the step's calls look into a dependency's source."""
    return sum(
        any(
            marker in str((call.get("function") or {}).get("arguments") or "")
            for marker in DEPENDENCY_SOURCE_MARKERS
        )
        for call in message.tool_calls or []
    )


def _dependency_notice(assistant_steps: Sequence[ChatMessage]) -> str | None:
    """A reminder when the latest step took the turn's reads of dependency source to a new multiple."""
    before = sum(_dependency_reads(m) for m in assistant_steps[:-1])
    total = before + _dependency_reads(assistant_steps[-1]) if assistant_steps else 0
    if total // DEPENDENCY_REMINDER_EVERY == before // DEPENDENCY_REMINDER_EVERY:
        return None
    if total >= 2 * DEPENDENCY_REMINDER_EVERY:
        return (
            f"You were told to stop reading third-party source and have done it {total} times. "
            "Do not read any more of it. Write the code as the library documents it and let the "
            "build show what differs; if the build cannot go on without it, say what is missing "
            "and ask."
        )
    return (
        f"You have looked into the source of third-party dependencies {total} times this turn. "
        "A library's documented behaviour does not need its source to confirm: write the code "
        "that uses it as documented, build it here in the sandbox, and let the compiler and a "
        "test show what differs. Read the source only for one specific behaviour a test just "
        "showed you does not match."
    )


def _workaround_reads(message: ChatMessage) -> int:
    return sum(
        bool(
            _CREDENTIAL_WORKAROUNDS.search(str((call.get("function") or {}).get("arguments") or ""))
        )
        for call in message.tool_calls or []
    )


def _workaround_notice(assistant_steps: Sequence[ChatMessage]) -> str | None:
    """A reminder the first time the turn rewrites git remotes or imitates the gateway."""
    if not assistant_steps or not _workaround_reads(assistant_steps[-1]):
        return None
    if any(_workaround_reads(m) for m in assistant_steps[:-1]):
        return None
    return (
        "That command rewrites or imitates the git remote the platform provides. The sandbox's "
        "credential is the platform's to manage: do not work around a refused one. Say what "
        "failed and ask the person; `git_push` and `git_open_pr` are the way to publish."
    )


def _is_environment_failure(message: ChatMessage, names: dict[str, str]) -> bool:
    """A call that failed on the environment: what a file or a passing command says does not."""
    content = message.content or ""
    name = names.get(message.tool_call_id or "", "")
    return call_failed(name, content) and bool(_ENVIRONMENT_FAILURES.search(content))


def _environment_notice(conversation: Sequence[ChatMessage]) -> str | None:
    """A reminder when the recent results keep failing on the environment, not the code."""
    results = [m for m in conversation if m.role == "tool"][-ENVIRONMENT_WINDOW:]
    # The results of the step that just ran are the tool messages at the end.
    latest = 0
    for message in reversed(conversation):
        if message.role != "tool":
            break
        latest += 1
    names = {
        str(call.get("id")): str((call.get("function") or {}).get("name") or "")
        for message in conversation
        for call in message.tool_calls or []
    }
    failing = [_is_environment_failure(m, names) for m in results]
    after = sum(failing)
    before = sum(failing[: max(0, len(failing) - latest)])
    if after // ENVIRONMENT_REMINDER_EVERY == before // ENVIRONMENT_REMINDER_EVERY or not after:
        return None
    return (
        f"{after} of your last {len(results)} tool results failed on the environment (a refused "
        "credential, the network, a permission), not on your code. Stop working around it: use "
        "another tool or source that can answer the same question; if none can, state in two "
        "lines what is blocked and what you tried, then use `ask_question`, or finish the part "
        "that does not depend on it."
    )


def pace_notice(conversation: Sequence[ChatMessage], *, may_edit: bool = True) -> str | None:
    """A reminder when this turn has researched for long without changing anything, or has read
    files one per step for a while; ``None`` otherwise. ``may_edit`` is false in a read-only mode
    or before any repository is active: an investigation in logs and tools has nothing to change,
    and telling it to stop researching cut it short of its root cause."""
    start = find_turn_user_index(conversation)
    assistant_steps = [
        m for m in conversation[start + 1 :] if m.role == "assistant" and m.tool_calls
    ]
    steps = [_calls(m) for m in assistant_steps]
    notes: list[str] = []
    if dependency := _dependency_notice(assistant_steps):
        notes.append(dependency)
    if workaround := _workaround_notice(assistant_steps):
        notes.append(workaround)
    if environment := _environment_notice(conversation):
        notes.append(environment)

    # A step that queries an MCP server (metrics, logs, a ticket tracker) gathers the data the
    # task is about rather than researching how to code it: telling it to stop cut capacity
    # reports short of half their scope. Processing those results once saved to a file is the
    # same work.
    research = [
        step
        for step, message in zip(steps, assistant_steps, strict=True)
        if not _is_elsewhere(step, message)
    ]
    # Only when the latest step added to the count: resting on a multiple, it would repeat.
    counted = bool(research) and not _is_elsewhere(steps[-1], assistant_steps[-1])
    if may_edit and counted and len(research) % RESEARCH_REMINDER_EVERY == 0:
        if not any(_changes_files(m) for m in assistant_steps):
            notes.append(
                f"You have spent {len(research)} steps in this turn without changing anything. Stop "
                "researching: state your decision in one line, then act. Implement the simplest "
                "approach that meets the goal, then build and test it here in the sandbox and let "
                "the compiler and the tests show what is wrong. Do not read a library's source "
                "to confirm a behaviour it documents: assume the documented behaviour and check "
                "it with a test."
            )

    streak = 0
    for step in reversed(steps):
        if len(step) != 1 or step[0] not in READ_TOOLS:
            break
        streak += 1
    if streak and streak % BATCH_REMINDER_EVERY == 0:
        notes.append(
            f"Your last {streak} steps each read one thing. Read every file you will need, and "
            "run independent searches and commands, together in ONE step: they cost no extra "
            "round trip."
        )
    return "\n\n".join(notes) or None
