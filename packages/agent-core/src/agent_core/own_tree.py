"""An isolated child's paths: what names the session's repository names the child's own tree.

A worktree child shares the session's sandbox, so the parent's repository is one absolute path
away, and tasks name files that way. Every place that decides where a tool acts maps such a path
into the child's tree. A ``cd`` a command builds by itself escapes this: the runner compares the
parent's tree before and after the child and reports what changed there.
"""

from __future__ import annotations

from agent_core.context import current_execution_ctx
from agent_core.subagent_scope import OwnTree


def _own_tree() -> OwnTree | None:
    ctx = current_execution_ctx.get()
    frame = ctx.subagent if ctx is not None else None
    return frame.own_tree if frame is not None else None


def in_own_tree(path: str) -> str:
    """``path`` (absolute) where the calling turn reads and writes it."""
    tree = _own_tree()
    return tree.path(path) if tree is not None and path else path


def command_in_own_tree(command: str) -> str:
    """A shell command with the parent's repository replaced by the child's tree."""
    tree = _own_tree()
    return tree.command(command) if tree is not None else command
