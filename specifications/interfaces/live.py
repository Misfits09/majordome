"""Live mission runs: the program that starts a run stays connected and works with its agent.

The caller opens a run over HTTP (checked like a webhook call: the trigger's ``TriggerAccess``),
declaring the tools it offers, and gets a one-time ticket. It connects a WebSocket, sends the ticket
and the run starts. The agent's calls to those tools travel to the caller, whose answers are their
results. When the caller leaves, the run waits ``grace_seconds`` and is then paused: its turn stops,
and the caller resumes it with the token it was given as it connected.

**One-time tokens.** Every connection hands out a new resume token. The one it replaces works until
the caller shows it received the new one (its first ``pong``), so a connection lost in between
strands nobody.

**A call is delivered at least once, and run at most once by the platform.** A call the caller had
not answered is sent again, with the same ``call_id`` and ``redelivered``, when it reconnects within
the grace period. After a pause the agent is told the call has no result and decides itself.

Everything that must survive (the run's state, its calls and their answers) is stored; messages
between replicas only wake whoever waits.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, NotRequired, TypedDict

# The <server> of the tools a caller declares: ``mcp__caller__<name>``. No MCP server may take it.
CALLER_SLUG = "caller"
CALLER_TOOL_PREFIX = f"mcp__{CALLER_SLUG}__"

MAX_CALLER_TOOLS = 20
MAX_CALLER_TOOL_DESCRIPTION_CHARS = 2000
# Names, descriptions and schemas together: every step of the run sends them to the model.
MAX_CALLER_TOOLS_CHARS = 16_000
MAX_CALLER_TOOL_TIMEOUT_SECONDS = 24 * 3600
# One message from the caller, whatever its type.
MAX_CALLER_FRAME_CHARS = 256_000
MAX_CALLER_MESSAGE_CHARS = 8000
# Open live runs of one mission: each holds a connection, a session and maybe a sandbox.
MAX_LIVE_RUNS_PER_MISSION = 50

# What the caller is told of the work: what the agent is doing, or also what it writes.
LiveEvents = Literal["status", "messages"]
LIVE_EVENTS: tuple[LiveEvents, ...] = ("status", "messages")


@dataclass(frozen=True)
class LiveOptions:
    """How a ``live`` trigger treats its connection."""

    # The connection is taken for dead after this many unanswered pings in a row.
    ping_seconds: int = 20
    allowed_misses: int = 2
    # How long the work goes on without the caller before the run is paused.
    grace_seconds: int = 15
    # How long a paused run can be resumed; 0: a run whose caller left ends.
    resume_minutes: int = 60
    events: LiveEvents = "status"


# {field: (least, most)}
LIVE_BOUNDS: dict[str, tuple[int, int]] = {
    "ping_seconds": (5, 300),
    "allowed_misses": (1, 10),
    "grace_seconds": (0, 600),
    "resume_minutes": (0, 24 * 60),
}


@dataclass(frozen=True)
class CallerTool:
    """A tool the caller declares for its run."""

    name: str
    description: str
    input_schema: dict[str, Any] = field(default_factory=dict)
    # Changes nothing: may run while the session is in plan mode.
    read_only: bool = False
    # The agent is told the call timed out after this; 0: it waits as long as the caller is there.
    timeout_seconds: int = 0


# ``opening``: a ticket was given. ``pausing``: the caller is gone and the turn is being stopped.
# ``over``: the run ended; kept so a caller that was away can still read how.
LiveState = Literal["opening", "connected", "disconnected", "pausing", "paused", "over"]


# -- what the platform sends -------------------------------------------------------------------


class StartedMessage(TypedDict):
    """The answer to ``start`` and ``resume``."""

    type: Literal["started", "resumed"]
    run_id: str
    resume_token: str
    ping_seconds: int
    grace_seconds: int
    resume_seconds: int
    # Only for a caller that is a member: they may open the session.
    session_id: NotRequired[str]


class ToolCallMessage(TypedDict):
    type: Literal["tool.call"]
    call_id: str
    name: str
    arguments: dict[str, Any]
    # Sent before on another connection: it may already have run.
    redelivered: bool


class ToolCancelMessage(TypedDict):
    """The answer is not waited for any more (the turn stopped, or the call timed out)."""

    type: Literal["tool.cancel"]
    call_id: str


class CredentialsRejectedMessage(TypedDict):
    """An MCP server refused the caller's credentials; ``credentials.update`` answers."""

    type: Literal["credentials.rejected"]
    server_id: str
    server: str


class EventMessage(TypedDict):
    type: Literal["event"]
    kind: Literal["status", "text"]
    text: str


class PingMessage(TypedDict):
    type: Literal["ping"]
    id: int


class RunCompletedMessage(TypedDict):
    type: Literal["run.completed"]
    run_id: str
    status: str
    result: dict[str, Any] | None
    error_kind: str | None
    # Only for a caller that is a member.
    error: NotRequired[str | None]


class ErrorMessage(TypedDict):
    """A message from the caller that was not taken; the connection stays."""

    type: Literal["error"]
    message: str
    call_id: NotRequired[str]


ServerMessage = (
    StartedMessage
    | ToolCallMessage
    | ToolCancelMessage
    | CredentialsRejectedMessage
    | EventMessage
    | PingMessage
    | RunCompletedMessage
    | ErrorMessage
)

# Why the platform closed the connection.
CLOSE_BAD_HELLO = 4400
CLOSE_REFUSED = 4401
CLOSE_UNANSWERED = 4408
CLOSE_REPLACED = 4409
CLOSE_TOO_LARGE = 1009
CLOSE_DRAINING = 1001
# The caller read too slowly and missed events: it resumes.
CLOSE_FELL_BEHIND = 1013
