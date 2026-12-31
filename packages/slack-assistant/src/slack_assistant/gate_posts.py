"""What a thread shows of a call to approve: the call, where it acts, and as files what does
not fit, so nobody approves what they could not read."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from slack_assistant.block_kit import build_approval_blocks
from specifications.interfaces.agent import InteractiveQuestion
from specifications.interfaces.chat import approval_content, approval_target

# What the approval message shows of a long call; the rest goes in a file.
SHOWN_CHARS = 2000
# What the platform appends to a value it cut (``agent_core.edit_preview.CUT_NOTICE``).
_CUT_MARK = "(cut at "


@dataclass(frozen=True)
class GateFile:
    filename: str
    content: str
    title: str


@dataclass(frozen=True)
class ApprovalView:
    description: str
    # The repository and branch, and what is attached or left out.
    context: str
    files: tuple[GateFile, ...] = ()


def approval_view(payload: dict[str, Any], *, attach: bool, where: str) -> ApprovalView:
    """``payload`` is an ``ApprovalRequiredPayload``; ``attach`` when files may be posted, and
    ``where`` says where all of it can be read otherwise."""
    action = str(payload.get("action_type") or "action")
    asked = str(payload.get("command_or_path") or "")
    raw = payload.get("arguments")
    arguments = raw if isinstance(raw, dict) else {}
    diff = str(payload.get("diff") or "")
    # An edit's arguments are its diff; a command too long for the summary is its own file.
    attached = "command" if asked.endswith("…") else ""
    content = approval_content(asked, {k: v for k, v in arguments.items() if k != attached})
    description, whole = _described(asked, "" if diff else content)
    files = _files(asked, arguments, diff, whole)
    shown = (asked, diff, *arguments.values())
    cut = any(_CUT_MARK in str(value) for value in shown) or "…" in arguments
    notes = [line] if (line := _target(action, payload.get("repository"), arguments)) else []
    if files and attach:
        notes.append(f"Attached below: {', '.join(file.filename for file in files)}.")
    if (files and not attach) or cut:
        notes.append(f"Not all of it is shown here: read it {where} before you approve.")
    return ApprovalView(
        description=description,
        context="\n".join(notes),
        files=files if attach else (),
    )


def approval_card(
    payload: dict[str, Any], view: ApprovalView, *, session_id: str
) -> list[dict[str, Any]]:
    action = str(payload.get("action_type") or "action")
    return build_approval_blocks(
        action_id=str(payload.get("action_id", "")),
        title=f"Approval Required — {action} ({payload.get('risk_level', 'medium')} risk)",
        description=view.description,
        context=view.context,
        action_type=action,
        session_id=session_id,
    )


def question_of(payload: dict[str, Any]) -> InteractiveQuestion:
    """``payload`` is a ``DecisionRequiredPayload``."""
    return InteractiveQuestion(
        question_id=payload["question_id"],
        question_text=payload["question_text"],
        options=payload.get("options", []),
        is_multi_select=payload.get("is_multi_select", False),
        default_recommended_option=payload.get("default_recommended_option"),
    )


def _described(asked: str, content: str) -> tuple[str, bool]:
    """The call, then what it carries as written (no link or mention of Slack's); and whether
    all of that fits."""
    head = asked if len(asked) <= SHOWN_CHARS else f"{asked[:SHOWN_CHARS].rstrip()} …"
    if not content:
        return head, True
    body = _escaped(content.replace("```", "'''"))
    room = max(0, SHOWN_CHARS - len(head))
    if whole := len(body) <= room:
        return f"{head}\n```\n{body}\n```", whole
    # Never half of an escaped character.
    body = re.sub(r"&\w*$", "", body[:room]).rstrip()
    return f"{head}\n```\n{body} …\n```", whole


def _files(asked: str, arguments: dict[str, Any], diff: str, whole: bool) -> tuple[GateFile, ...]:
    files = []
    if len(asked) > SHOWN_CHARS:
        # A plan or a long request, which only the description carries whole.
        files.append(GateFile("request.md", asked, "What you are asked to approve"))
    elif arguments and (asked.endswith("…") or not whole):
        command = arguments.get("command")
        every = "\n".join(f"{name}: {value}" for name, value in arguments.items())
        full = command if isinstance(command, str) and whole else every
        files.append(GateFile("call.txt", full, "The call to approve"))
    if diff:
        files.append(GateFile("change.diff", diff, "The change to approve"))
    return tuple(files)


def _target(action: str, repository: Any, arguments: dict[str, Any]) -> str:
    """ "Repository `acme/api` · Branch `fix/login`"."""
    return " · ".join(
        f"{label} `{_literal(value)}`"
        for label, value in approval_target(action, repository, arguments)
    )


def _literal(value: str) -> str:
    return _escaped(value.replace("`", "'"))


def _escaped(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
