"""What a turn shares with its subagents: the money spent, and who a child is.

A child runs on a copy of the turn's execution context (``dataclasses.replace``), so anything
the parent must see change has to be an object both copies point to: ``TurnSpend`` is that
object for cost. ``SubagentFrame`` marks a context as a child's, so the gates it raises carry
its identity and are refused when the role may not ask the person.
"""

from __future__ import annotations

import contextvars
import posixpath
import re
from dataclasses import dataclass, field


@dataclass
class TurnSpend:
    """Dollars the turn's model calls cost: the agent's own steps and every child's."""

    parent_usd: float = 0.0
    subagents_usd: float = 0.0
    # Child cost the parent has not folded into its own running total yet.
    unreported_usd: float = 0.0
    by_subagent: dict[str, float] = field(default_factory=dict)

    @property
    def total_usd(self) -> float:
        return self.parent_usd + self.subagents_usd

    def add_subagent(self, subagent_id: str, cost_usd: float) -> None:
        if cost_usd <= 0:
            return
        self.subagents_usd += cost_usd
        self.unreported_usd += cost_usd
        self.by_subagent[subagent_id] = self.by_subagent.get(subagent_id, 0.0) + cost_usd

    def take_unreported(self) -> float:
        """Child cost since the last call, for the parent's running total."""
        taken, self.unreported_usd = self.unreported_usd, 0.0
        return taken


# What no mapping reaches into: the repository's own metadata, and the platform's folder (the
# children's trees live there).
_NOT_MAPPED = (".git", ".majordome")
# A heredoc that writes its body into a file: the body is that file's content, not a path the
# command acts on, so it is left as written.
_HEREDOC = re.compile(r"(?<!<)<<(?!<)-?\s*(['\"]?)([A-Za-z_]\w*)\1")
_WRITES_ITS_BODY = re.compile(r"\b(cat|tee)\b")


@dataclass(frozen=True)
class OwnTree:
    """A child's tree standing for the session's repository (see ``own_tree``)."""

    repository: str  # the parent's, absolute and normalised
    tree: str  # the child's

    def path(self, absolute: str) -> str:
        normal = posixpath.normpath(absolute)
        if normal == self.repository:
            return self.tree
        if not normal.startswith(f"{self.repository}/"):
            return absolute
        rest = normal[len(self.repository) + 1 :]
        return absolute if rest.split("/")[0] in _NOT_MAPPED else f"{self.tree}/{rest}"

    def command(self, command: str) -> str:
        kept = "|".join(re.escape(name) for name in _NOT_MAPPED)
        pattern = re.compile(
            rf"(?<![\w./~-]){re.escape(self.repository)}(?![\w.-])(?!/(?:{kept})(?![\w.-]))"
        )
        lines: list[str] = []
        until = ""  # the word that ends the file content being written
        for line in command.split("\n"):
            if until:
                lines.append(line)
                until = "" if line.strip() == until else until
                continue
            lines.append(pattern.sub(lambda _: self.tree, line))
            opened = _HEREDOC.search(line)
            if opened and _WRITES_ITS_BODY.search(line):
                until = opened.group(2)
        return "\n".join(lines)


@dataclass(frozen=True)
class SubagentFrame:
    """The child a context belongs to."""

    subagent_id: str
    role: str
    can_ask_user: bool
    parent_tool_call_id: str | None = None
    own_tree: OwnTree | None = None  # set when the child works in a worktree


# The tools that run a child inside their own call. A child has its own steps, dollars and wall
# clock and its calls take their own permits, so the delegation is held to neither a tool's time
# budget nor its permit: the first would cut a long task and lose its report, and the second
# leaves no permit for the children once enough delegations wait for them.
DELEGATION_TOOLS = frozenset({"delegate_subagent", "delegate_subagents_parallel"})
# Those, and the plan approval, which runs the reviewer first when the organization asks for it.
CHILD_RUNNING_TOOLS = DELEGATION_TOOLS | {"exit_plan_mode"}


# The id of the tool call being executed, set by the dispatcher around each call: a delegation
# reads it so the child's steps nest under the call that started it.
current_tool_call_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "current_tool_call_id", default=None
)


def gate_identity(frame: SubagentFrame | None) -> dict[str, str]:
    """The keys a child's approval or question carries, so the card says who is asking."""
    if frame is None:
        return {}
    return {"subagent_id": frame.subagent_id, "subagent_role": frame.role}
