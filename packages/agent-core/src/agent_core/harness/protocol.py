"""What every CLI adapter implements, and what the engine gives it."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from agent_core.harness.cli_tools import PlatformCall
from specifications.interfaces.harness import HarnessFile, HarnessLaunch, HarnessQuota

# Tool results a CLI step shows in the cockpit and stores in the trace are clamped to this.
MAX_SHOWN_RESULT_CHARS = 20_000


@dataclass(frozen=True)
class StepUsage:
    """One model call of the CLI, as it reported it."""

    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    # The CLI's own price for the call, at API list prices (a subscription pays nothing).
    list_cost_usd: float | None = None
    context_window: int = 0

    @property
    def prompt_tokens(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.cache_creation_tokens


@dataclass(frozen=True)
class CliImage:
    """An image attached to the person's message, as the CLI is given it."""

    mime: str
    data: str  # base64


@dataclass
class TurnEnd:
    """How the CLI ended the turn."""

    answer: str = ""
    error: str | None = None
    error_kind: str | None = None
    interrupted: bool = False
    resets_at: int | None = None
    # A platform tool registered a durable wait (``wait_for``): the turn ends ``waiting`` and a
    # later turn wakes the thread with the result.
    waiting: bool = False
    # The CLI no longer has the thread it was asked to resume.
    lost_thread: bool = False
    # Not the end yet: the CLI has a message of this turn to answer still.
    more: bool = False


class HarnessSink(Protocol):
    """The engine's side of a turn, as an adapter sees it."""

    async def emit(self, event_type: str, payload: dict[str, Any]) -> None:
        """Publish an ``AgentEvent`` of the turn."""
        ...

    async def send(self, line: str) -> None:
        """Write one line to the CLI's stdin."""
        ...

    async def gate(self, call: PlatformCall) -> str | None:
        """Judge one of the CLI's own actions: ``None`` runs it, else the refusal."""
        ...

    async def model_seen(self, model: str) -> None:
        """The CLI reported this model serving the turn (a disallowed one stops it)."""
        ...

    async def usage(self, step: StepUsage) -> None:
        """Record one model call of the CLI."""
        ...

    async def quota(self, quota: HarnessQuota) -> None:
        """What the subscription has left, as the CLI reported it."""
        ...

    async def thread(self, thread_id: str) -> None:
        """The CLI named the thread the next turn resumes."""
        ...

    async def file_changed(self, path: str) -> None:
        """The CLI changed a file: show its diff."""
        ...

    async def taken(self, key: str) -> None:
        """The CLI took into the turn the message steered under ``key``."""
        ...

    async def refused(self, key: str) -> None:
        """The CLI will not take the message steered under ``key``."""
        ...

    async def after_tool(self, call: PlatformCall, result: str) -> str | None:
        """One of the CLI's own actions is done: what a ``post_tool`` hook reported, if it
        failed."""
        ...


class CliAdapter(ABC):
    """One CLI process's protocol. Lives as long as the (possibly warm) process."""

    kind: str = ""
    supports_steering: bool = True
    # An interrupt also stops the commands the turn started (else the process is closed).
    stops_commands: bool = True
    # The CLI holds the turn's spend cap itself (else the engine does).
    enforces_budget: bool = False
    # The session's permission mode (``plan`` ... ``bypass``), set by the engine at start.
    permission_mode: str = "auto"

    def __init__(self, launch: HarnessLaunch, sink: HarnessSink) -> None:
        self.launch = launch
        self.sink = sink
        # Control requests sent but not answered yet: the engine lets them settle before it
        # hands the process to the next turn.
        self.awaiting_controls: set[str] = set()

    def place(self, relative: str) -> str:
        """Where a launch file given relative to the harness home (``skills/<name>/SKILL.md``)
        is written for this CLI."""
        return f"{self.launch.home}/{self.kind}/{relative}"

    async def request_context_usage(self) -> None:
        """Ask the CLI for its context breakdown after a turn (when it can tell)."""
        return None

    def rebind(self, launch: HarnessLaunch, sink: HarnessSink) -> None:
        """A warm process serves a new turn: its launch (context, model list) and sink."""
        self.launch = launch
        self.sink = sink

    @abstractmethod
    def argv(self, mcp_command: list[str]) -> list[str]:
        """The CLI's command line inside its host."""

    def env(self) -> dict[str, str]:
        """Variables for the CLI (never a secret)."""
        return {}

    def secret_fd_env(self) -> str | None:
        """The variable naming the descriptor the credential is read from; ``None`` when the
        credential travels another way (Codex: over stdin) or there is none."""
        return None

    def config_files(self, mcp_command: list[str]) -> list[HarnessFile]:
        """Files the CLI reads at start (settings, MCP config, persona)."""
        return []

    async def begin(self) -> None:
        """Once the process runs: handshakes before the first turn."""
        return None

    @property
    def owes_answer(self) -> bool:
        """A message was sent that the CLI has not taken into a turn yet: it may start one for
        it by itself, so the process must not serve another turn."""
        return False

    @abstractmethod
    async def start_turn(self, prompt: str, images: Sequence[CliImage] = ()) -> None:
        """Send the person's message (with the turn's context in front)."""

    @abstractmethod
    async def on_line(self, line: str) -> TurnEnd | None:
        """Handle one line the CLI wrote; the turn's end once the CLI finished it."""

    async def steer(self, key: str, text: str) -> bool:
        """Hand a message sent during the turn to the CLI; False when it cannot be sent now.
        ``HarnessSink.taken`` or ``refused`` says what became of it."""
        return False

    @abstractmethod
    async def interrupt(self) -> None:
        """Stop the running turn (the process stays, for the next turn)."""
