"""Permission modes: how much of a turn's work waits for a human.

The model can always ask for approval itself (``request_approval``), but supervision that
depends on the model remembering to ask is not supervision. A mode makes the platform ask:
every tool call is classified and, depending on the session's mode, a human gate is raised
*before* the tool runs. The decision then flows through the same approval events and the
organization's approval policy as a model-initiated request.
"""

from __future__ import annotations

import json
import posixpath
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from agent_core.destructive import WORKSPACE, wipes_workspace
from agent_core.edit_preview import CUT_NOTICE, clamp_text, edit_preview
from agent_core.tools.forge import CHANGE_READ_ACTIONS, CI_READ_ACTIONS, ISSUE_READ_ACTIONS
from agent_core.tools.github_ci import ACTIONS_READ, RELEASES_READ
from agent_core.tools.github_generic import call_is_critical, call_is_read, call_summary
from agent_core.tools.github_prs import PR_READ_ACTIONS
from specifications.interfaces.agent import (
    APPROVAL_RULE_SCOPES,
    MAX_APPROVAL_ARGUMENT_CHARS,
    MAX_APPROVAL_ARGUMENTS_CHARS,
    MAX_APPROVAL_DIFF_CHARS,
    ApprovalDetails,
    ApprovalRule,
    RememberedApprovals,
)

# The Slack toolset's reads: conversations, people, user groups, links and files.
SLACK_READ_TOOLS: frozenset[str] = frozenset(
    {
        "slack_read_thread",
        "slack_read_channel_history",
        "slack_search",
        "slack_list_conversations",
        "slack_resolve_user",
        "slack_get_user",
        "slack_list_user_groups",
        "slack_get_user_group_members",
        "slack_list_channel_members",
        "slack_get_permalink",
        "slack_read_file",
    }
)
# The toolset those tools carry. A mission bound to a channel enables it alone, so its runs read
# and cannot post through the tools; every other Slack tool carries the ``slack`` toolset.
SLACK_READ_TOOLSET = "slack_read"

# Calls that cannot change the workspace, the repository or the outside world.
READ_TOOLS: frozenset[str] = frozenset(
    {
        "file_read",
        "list_dir",
        "grep_search",
        "glob_files",
        "code_search",
        "git_status",
        "git_diff",
        "git_log",
        "kb_search",
        "agent_sessions_list",
        "agent_session_read",
        "list_my_proposals",
        "search_tools",
        "load_tools",
        "load_guidance",
        # Fetching code to read it: it adds files to the sandbox but changes no repository.
        "clone_repository",
        "set_active_repository",
        # Looking at or waiting for a process the session itself started.
        "process_list",
        "process_output",
        "process_wait",
        # Read-only GitHub lookups: nothing in the sandbox, repository or account changes.
        "github_find_repositories",
        "github_read_file",
        "github_search",
        "forge_read_file",
        # Recording that the session follows a pull request; nothing on GitHub changes.
        "github_watch",
        "github_unwatch",
        # Handing a mission's result to the platform, which publishes it under the mission's
        # own deliveries once the run ends: nothing changes during the turn.
        "deliver",
        *SLACK_READ_TOOLS,
        "recall",
        "web_fetch",
        "web_search",
        "browser_inspect",
        "view_image",
        "think",
        "update_task_checklist",
        "ask_question",
        "session_rename",
        "enter_plan_mode",
        "exit_plan_mode",
        "request_approval",
        "forget",
        "remember",
        # Stages a proposal only: a person approves it before anything changes.
        "propose_change",
        "git_checkpoint",
        "delegate_subagent",
        "delegate_subagents_parallel",
        "subagent_status",
        "subagent_cancel",
        "workspace_status",
        "git_status_all",
        "env_list",
        "wait_for",
        "create_artifact",
        "update_artifact",
        "read_artifact",
        "list_artifacts",
    }
)
EDIT_TOOLS: frozenset[str] = frozenset({"file_write", "file_edit", "apply_patch"})
# Edits that raise their own gate, with what the person must see (a merged branch's whole
# diff): plan mode refuses them like any edit, but no mode gates them a second time.
SELF_GATED_EDIT_TOOLS: frozenset[str] = frozenset({"merge_subagent_branch"})
# Publishing changes leaves the sandbox: commits, branches, pull requests.
# Messages and reactions in Slack reach other people: they are publications too.
PUBLISH_TOOLS: frozenset[str] = frozenset(
    {
        "git_commit", "git_branch", "git_push", "git_open_pr", "git_revert",
        "slack_send_message", "slack_send_dm", "slack_add_reaction",
    }
)  # fmt: skip

# Forge tools whose calls are reads or changes depending on their action (or method).
_FORGE_READ_ACTIONS: dict[str, frozenset[str]] = {
    "github_pull_request": PR_READ_ACTIONS,
    "github_actions": ACTIONS_READ,
    "github_releases": RELEASES_READ,
    "forge_change_request": CHANGE_READ_ACTIONS,
    "forge_ci": CI_READ_ACTIONS,
    "forge_issues": ISSUE_READ_ACTIONS,
}
# Changes a person must approve in every mode but bypass: they cannot be taken back.
_CRITICAL_FORGE_ACTIONS = frozenset(
    {("github_pull_request", "merge"), ("forge_change_request", "merge")}
)
ACTION_CLASSIFIED_TOOLS = frozenset({*_FORGE_READ_ACTIONS, "github_issues", "github_api"})
# Shell tools: their ``command`` is what a remembered approval matches.
_SHELL_TOOLS = frozenset({"bash_exec", "process_start", "repo_foreach"})
# Every tool that runs a command the model wrote, where a destructive one is critical.
_COMMAND_TOOLS = _SHELL_TOOLS | {"run_tests", "build", "lint", "typecheck"}


def _runs_in(name: str, arguments: Mapping[str, Any], active_repository: str) -> str:
    """The folder a command tool's command starts in: relative paths are the workspace's."""
    if name == "repo_foreach":
        return WORKSPACE  # every repository in turn: wiping "here" wipes them all
    named = str(arguments.get("cwd") or arguments.get("path") or "").strip()
    return posixpath.join(WORKSPACE, named or active_repository.strip())


MODES_GATING_EDITS: frozenset[str] = frozenset({"ask"})
MODES_GATING_COMMANDS: frozenset[str] = frozenset({"ask", "auto_edit"})
# Critical calls (irreversible: merges, deletions on GitHub, hard reverts, wiping the
# workspace) wait for a person in every mode but bypass.
MODES_SKIPPING_CRITICAL: frozenset[str] = frozenset({"bypass"})

MAX_DESCRIPTION_CHARS = 500


@dataclass(frozen=True)
class ApprovalNeed:
    action_type: str
    description: str
    risk_level: str


def _summarise(name: str, arguments: dict[str, Any]) -> str:
    """A bounded, human-readable account of what the call is about to do."""
    text = call_summary(arguments) if name == "github_api" else ""
    for key in ("command", "path", "title", "name", "reference", "action", "actions"):
        if text:
            break
        if value := arguments.get(key):
            text = str(value)
    if not text:
        # Nested values last: a long one must not push the target of the call out of the summary.
        ordered = sorted(arguments, key=lambda k: (isinstance(arguments[k], list | dict), k))
        text = json.dumps({key: arguments[key] for key in ordered}, default=str)
    text = f"{name}: {text}"
    if len(text) > MAX_DESCRIPTION_CHARS:
        return text[: MAX_DESCRIPTION_CHARS - 1] + "…"
    return text


def requested_actions(arguments: dict[str, Any]) -> list[str]:
    """The actions a call asks for: the batched ``actions`` list, or a single ``action``."""
    actions = arguments.get("actions")
    if isinstance(actions, list):
        return [str(action or "") for action in actions]
    if isinstance(actions, str) and actions:
        return [actions]
    return [str(arguments.get("action") or "")]


def _classify_action(name: str, action: str) -> tuple[str, str]:
    if name == "github_issues":
        return ("read", "low") if not action else ("publish", "high")
    if action in _FORGE_READ_ACTIONS[name]:
        return "read", "low"
    return "publish", "critical" if (name, action) in _CRITICAL_FORGE_ACTIONS else "high"


_RISK_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}


def _classify_forge(name: str, arguments: dict[str, Any]) -> tuple[str, str]:
    if name == "github_api":
        if call_is_read(arguments):
            return "read", "low"
        return "publish", "critical" if call_is_critical(arguments) else "high"
    # A batch is as risky as its riskiest action: one write makes it a publish, one merge
    # makes it critical.
    verdicts = [_classify_action(name, action) for action in requested_actions(arguments)]
    return max(verdicts, key=lambda verdict: _RISK_ORDER[verdict[1]])


def is_read_call(name: str, arguments: dict[str, Any]) -> bool:
    """Whether this call changes nothing (what plan mode allows)."""
    return _classify(name, arguments)[0] == "read"


# Publications that leave the sandbox for the forge; the other publish tools stay local
# (commits, branches) or reach Slack.
FORGE_PUBLISH_TOOLS: frozenset[str] = frozenset({"git_push", "git_open_pr"})


def changes_forge(name: str, arguments: dict[str, Any]) -> bool:
    """Whether this call changes something on the forge (``GitPolicy.forge_writes`` refuses it)."""
    if name in FORGE_PUBLISH_TOOLS:
        return True
    return name in ACTION_CLASSIFIED_TOOLS and _classify_forge(name, arguments)[0] == "publish"


def _classify(name: str, arguments: dict[str, Any], active_repository: str = "") -> tuple[str, str]:
    """(kind, risk_level) of a tool call; unknown tools are treated as commands."""
    if name in ACTION_CLASSIFIED_TOOLS:
        return _classify_forge(name, arguments)
    if name in READ_TOOLS:
        return "read", "low"
    if name in EDIT_TOOLS or name in SELF_GATED_EDIT_TOOLS:
        return "edit", "medium"
    if name == "git_revert" and str(arguments.get("mode", "files")) == "hard":
        return "publish", "critical"
    if name in PUBLISH_TOOLS:
        return "publish", "high"
    if name in _COMMAND_TOOLS and wipes_workspace(
        str(arguments.get("command") or ""), _runs_in(name, arguments, active_repository)
    ):
        return "command", "critical"
    return "command", "medium"


def permission_class(name: str) -> str:
    """``read``, ``edit``, ``command`` or ``publish``: what a tool does with no arguments, which
    is how the agent editor groups it (a GitHub tool's actions may change it per call)."""
    return _classify(name, {})[0]


def approval_needed(
    mode: str, name: str, arguments: dict[str, Any], active_repository: str = ""
) -> ApprovalNeed | None:
    """The human gate ``mode`` raises before this call runs, or ``None`` to run it."""
    kind, risk = _classify(name, arguments, active_repository)
    if kind == "read" or name in SELF_GATED_EDIT_TOOLS:
        return None
    gated = (
        (kind == "edit" and mode in MODES_GATING_EDITS)
        or (kind == "command" and mode in MODES_GATING_COMMANDS)
        or (kind == "publish" and mode in MODES_GATING_COMMANDS)
        or (risk == "critical" and mode not in MODES_SKIPPING_CRITICAL)
    )
    if not gated:
        return None
    return ApprovalNeed(action_type=name, description=_summarise(name, arguments), risk_level=risk)


def asked_every_time(gated: Collection[str], name: str, arguments: dict[str, Any]) -> bool:
    """Whether the transport gates this call whatever the mode (``TurnPolicy.gated_tools``). Where
    publishing is gated, so is every change on the forge: a comment or a review speaks under the
    member's name as much as a push does, and the generic tool can write anything."""
    return name in gated or (
        not FORGE_PUBLISH_TOOLS.isdisjoint(gated) and changes_forge(name, arguments)
    )


def gated_call(name: str, arguments: dict[str, Any], active_repository: str = "") -> ApprovalNeed:
    """The gate of a tool the transport always gates (``TurnPolicy.gated_tools``)."""
    _, risk = _classify(name, arguments, active_repository)
    return ApprovalNeed(
        action_type=name,
        description=_summarise(name, arguments),
        risk_level=risk if risk in ("high", "critical") else "high",
    )


def _normalised_command(arguments: Mapping[str, Any]) -> str:
    """The command with its spacing evened out, line by line: a new line starts a new command."""
    lines = str(arguments.get("command") or "").splitlines()
    return "\n".join(line for raw in lines if (line := " ".join(raw.split())))


def rememberable_command(name: str, arguments: Mapping[str, Any]) -> str | None:
    """What a ``repository`` rule saved from these (approval card) arguments matches.

    ``""`` for a call that names no command (every such call of the tool), the command it names
    otherwise (``run_tests`` takes one too), and ``None`` when the card only showed part of it: a
    rule saved from a cut command would never match the real one.
    """
    raw = str(arguments.get("command") or "")
    if name not in _COMMAND_TOOLS or (name not in _SHELL_TOOLS and not raw.strip()):
        return ""
    if not raw.strip() or raw.endswith(CUT_NOTICE.format(limit=MAX_APPROVAL_ARGUMENT_CHARS)):
        return None
    return _normalised_command(arguments)


def covering_rule(
    remembered: RememberedApprovals,
    need: ApprovalNeed,
    arguments: Mapping[str, Any],
    repository: str,
) -> ApprovalRule | None:
    """The remembered approval that answers this gate, if one does.

    A rule never answers a critical call, nor a risk level the platform left out of
    ``remembered.risks`` (the organization denies or auto-approves it, switched remembered
    approvals off, or locked the permission mode).
    """
    if need.risk_level == "critical" or need.risk_level not in remembered.risks:
        return None
    command = _normalised_command(arguments)
    for rule in remembered.rules:
        if rule.tool != need.action_type:
            continue
        if rule.scope == "repository" and (
            not repository
            or rule.repository != repository
            or (rule.tool in _COMMAND_TOOLS and rule.command != command)
        ):
            continue
        if rule.scope in APPROVAL_RULE_SCOPES:
            return rule
    return None


def _bounded_arguments(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """The call's arguments as a person reads them: each long string cut, the whole bounded."""
    shown: dict[str, Any] = {}
    used = 0
    for key, value in arguments.items():
        text = value if isinstance(value, str) else json.dumps(value, default=str)
        text = clamp_text(text, MAX_APPROVAL_ARGUMENT_CHARS)
        if used + len(text) > MAX_APPROVAL_ARGUMENTS_CHARS:
            shown["…"] = f"{len(arguments) - len(shown)} more arguments not shown"
            break
        shown[key] = text
        used += len(text)
    return shown


def approval_details(name: str, arguments: Mapping[str, Any], repository: str) -> ApprovalDetails:
    """What an approval card shows for this call: its arguments and, for an edit, the diff."""
    if name in _COMMAND_TOOLS and arguments.get("command") is None:
        # Shown as text, a null would read as a command named "null", here and in a saved rule.
        arguments = {key: value for key, value in arguments.items() if key != "command"}
    return ApprovalDetails(
        tool=name,
        arguments=_bounded_arguments(arguments),
        diff=edit_preview(name, arguments, MAX_APPROVAL_DIFF_CHARS),
        repository=repository,
    )


def touches_workspace(name: str, arguments: dict[str, Any]) -> bool:
    """Whether the call may change the sandbox's files or repositories: what a turn checkpoint
    protects. Publishing to Slack or GitHub and external (MCP) tools act elsewhere, so they
    must not start a sandbox only to snapshot it."""
    # A skill's code runs in a scratch directory and an instructions skill runs nothing; the
    # skill callback starts the sandbox itself when the skill has code.
    if name.startswith("mcp__") or name == "execute_skill":
        return False
    kind = _classify(name, arguments)[0]
    if kind == "publish":
        return name.startswith("git_")
    return kind in ("edit", "command")
