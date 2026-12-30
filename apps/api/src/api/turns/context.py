"""The data one turn carries: what was asked, what it accumulates, and what it resolved.

``TurnRequest`` is immutable input. ``TurnState`` is the mutable bookkeeping that must be
readable from the ``finally`` of a turn even when it failed half way. ``TurnContext`` exists
only once the turn has been planned and holds everything the phases and event handlers need.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.permissions import changes_forge
from agent_core.tools.registry import ToolRegistry
from config_engine.cascading import ModelRouter
from git_engine.engine import GitEngine

from api.db.session import DatabaseSessionManager
from api.services.attachments import AttachmentService
from api.services.audit import AuditService, GovernancePolicy
from api.services.mcp_runtime import McpToolProvider
from api.services.metrics import GlobalConcurrencyGate, SessionWriteLocks
from api.services.redaction import Redactor
from api.services.turn_trace import TurnTraceAccumulator
from api.turns.outcome import Outcome
from specifications.interfaces.agent import (
    AgentBinding,
    SystemPrompt,
    TurnOverlay,
    TurnStopProtocol,
)
from specifications.interfaces.events import EventBusProtocol
from specifications.interfaces.llm import CallRefusal
from specifications.interfaces.sandbox import SandboxDriverProtocol
from specifications.interfaces.session import SessionRecord, SessionStoreProtocol

if TYPE_CHECKING:
    from api.services.accepted_turns import AcceptedTurn

# A platform step a turn runs in its sandbox before the model's first request (a mission's
# pre-checks): it gets the driver, the turn's way to bring the sandbox up and the session, and
# what it returns is added to the instruction the model reads.
WorkspaceStep = Callable[
    [SandboxDriverProtocol, Callable[[str], Awaitable[None]], str], Awaitable[str]
]


@dataclass(frozen=True)
class TurnSelection:
    """What the person chose for this turn in the composer: an agent, or a raw model.

    ``raw`` runs no agent at all (generic prompt, every tool loaded) on the turn's model;
    otherwise ``agent_id`` names the agent, falling back to the session's.
    """

    agent_id: str | None = None
    raw: bool = False


@dataclass(frozen=True)
class TurnRequest:
    session_id: str
    prompt: str
    orchestrator: AsyncReActOrchestrator
    event_bus: EventBusProtocol
    driver: SandboxDriverProtocol | None
    registry: ToolRegistry | None
    store: SessionStoreProtocol
    model: str | None = None
    git_engine: GitEngine | None = None
    db_mgr: DatabaseSessionManager | None = None
    message_id: str | None = None
    author_user_id: str | None = None
    attachment_service: AttachmentService | None = None
    attachment_ids: list[str] | None = None
    overlay: TurnOverlay | None = None
    resume_attempt: int = 0
    selection: TurnSelection | None = None
    synthetic_prompt: bool = False
    concurrency_gate: GlobalConcurrencyGate | None = None
    session_locks: SessionWriteLocks | None = None
    reasoning_effort: str | None = None
    # Run once, by this turn only: a follow-up turn does not repeat it.
    workspace_step: WorkspaceStep | None = None
    # The turn's durable record and its stop switch, both taken when it is accepted.
    accepted: AcceptedTurn | None = None
    stop: TurnStopProtocol | None = None


@dataclass
class TurnState:
    """Everything a turn accumulates; read by the ``finally`` even after a failure."""

    # TTFT instrumentation: the first non-reasoning token marks the
    # conversational end of prefill; a turn that ran any tool counts as sandbox-class.
    started_at: float = field(default_factory=time.monotonic)
    first_token_at: float | None = None
    assistant_parts: list[str] = field(default_factory=list)
    reasoning_parts: list[str] = field(default_factory=list)
    executed_tools: list[dict[str, Any]] = field(default_factory=list)
    # Reasoning already saved with the part of the turn before a message the person sent
    # during it (see ``TurnEventHandlers._user_steer``); kept for the turn's trace.
    earlier_reasoning: list[str] = field(default_factory=list)
    # How many of ``reasoning_parts`` are saved with the tool call they led to (the rest is
    # the reasoning after the turn's last call, saved on the answer).
    reasoning_attached: int = 0
    had_post_failure_synthesis: bool = False
    synthesis_turns: int = 30
    trace: TurnTraceAccumulator | None = None
    mcp_tools: McpToolProvider | None = None
    # The current instructions of the skills the session has in effect (skill -> text).
    skill_texts: dict[str, str] = field(default_factory=dict)
    # MCP servers the member must sign in to before their tools exist in this turn.
    mcp_needs_sign_in: list[str] = field(default_factory=list)
    mcp_unavailable: list[str] = field(default_factory=list)
    mcp_refused: list[str] = field(default_factory=list)
    mcp_notices: list[str] = field(default_factory=list)
    # Turn-context parts (plan, progress) kept with the session that the workspace lacks.
    unrestored: set[str] = field(default_factory=set)
    turn_error: BaseException | None = None
    # The question the turn is paused on, until the next event shows it was answered.
    open_decision: dict[str, Any] | None = None
    orchestrator_error: str | None = None
    # What kind of failure the orchestrator reported, when it named one (an external harness's
    # ``harness_limit``...), and when a limit it hit resets.
    orchestrator_error_kind: str | None = None
    orchestrator_resets_at: int | None = None
    # The turn's system prompt, as built (an external harness sends its parts its own way).
    system_prompt: SystemPrompt | None = None
    # The platform's refusal behind ``orchestrator_error`` (a spend limit, a withdrawn key).
    orchestrator_refusal: CallRefusal | None = None
    # What the orchestrator said the turn answers with; None when it ended without one (an
    # error, a wait), and the streamed text is stored instead.
    final_answer: str | None = None
    # Resolved while planning; pre-declared so the `finally` (summary, title) can reason
    # about them even when routing fails before assignment.
    effective_model: str | None = None
    router: ModelRouter | None = None
    is_continuation: bool = False
    cost_limit_reached: bool = False
    # How the turn ended (``turns/outcome.py``); None while it runs.
    outcome: Outcome | None = None
    is_waiting: bool = False
    wait_target: str | None = None
    wait_summary: str | None = None


@dataclass
class TurnContext:
    """A planned turn: the request, its state and the policies resolved for it."""

    req: TurnRequest
    state: TurnState
    session: SessionRecord
    trace: TurnTraceAccumulator
    binding: AgentBinding
    governance: GovernancePolicy
    redactor: Redactor
    audit: AuditService
    effective_model: str
    routing_reason: str
    effective_max_turns: int

    @property
    def session_id(self) -> str:
        return self.req.session_id


def publisher_of(ctx: TurnContext) -> str:
    """Whose git credentials and identity the turn publishes with: a transport may name the
    requester (a linked Slack member in a workspace thread), else the session's owner."""
    overlay = ctx.req.overlay
    if overlay is not None and overlay.publish_as_user_id:
        return overlay.publish_as_user_id
    return ctx.session.tenant_user_id


def requester_of(ctx: TurnContext) -> str:
    """Whom the turn is for: who asked, else (a turn nobody asked for) the session's owner."""
    return ctx.binding.policy.attribution.requester_user_id or ctx.session.tenant_user_id


def sole_member(ctx: TurnContext) -> str | None:
    """The one member whose words reach the turn: it runs on their runner or subscription."""
    harness = ctx.binding.policy.harness
    return requester_of(ctx) if harness is not None and harness.serves_one_member else None


def approver_of(ctx: TurnContext, call: Mapping[str, Any]) -> str | None:
    """The one member whose yes counts for this call (an approval's payload): whose machine or
    plan it runs on, or whose name it publishes in. None: anyone who may write here."""
    if (sole := sole_member(ctx)) is not None:
        return sole
    overlay = ctx.req.overlay
    if overlay is None or overlay.publish_as_user_id is None:
        return None
    tool = str(call.get("tool") or call.get("action_type") or "")
    arguments = dict(call.get("arguments") or {})
    publishes = tool in overlay.gated_tools or changes_forge(tool, arguments)
    return overlay.publish_as_user_id if publishes else None
