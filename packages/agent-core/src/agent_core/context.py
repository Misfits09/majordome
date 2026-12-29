"""
Context hygiene and execution scope management for resilient agent orchestration.

Implements 3-tier hybrid compaction:
- Tier 1: Deterministic head/tail output clamping (via agent_core.tools.clamp).
- Tier 2: Tool-payload pruning replacing historical verbose results with receipts.
- Tier 3: Invariant anchor compaction preserving system prompt, initial user prompt,
  checklists, and the latest turns while summarizing filler.

Also provides coroutine/thread-safe ExecutionContext via standard Python contextvars.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from fnmatch import fnmatch
from typing import Any

import litellm
from llm_gateway.reasoning import binds_reasoning
from llm_gateway.tokens import request_tokens

from agent_core.compaction_bridge import (
    CHARS_PER_TOKEN,
    build_bridge,
    clip,
    compacted_blocks,
    is_decision,
    without_compacted_blocks,
)
from agent_core.compaction_summary import (
    RETRY_NOTE,
    SUMMARY_STATUS_DIGEST,
    SUMMARY_STATUS_MODEL,
    SUMMARY_STATUS_MODEL_RETRY,
    summary_prompt,
    tool_history_digest,
    valid_summary,
)
from agent_core.retry_policy import ProviderHealth
from agent_core.skill_blocks import is_skill_result
from agent_core.subagent_scope import SubagentFrame, TurnSpend
from agent_core.transcript import repair_tool_pairs
from agent_core.turn_context import is_context_note, last_said, without_superseded_parts
from specifications.interfaces.agent import (
    AgentEvent,
    GenerationParams,
    ServerGuidance,
    SubagentConfig,
    TurnCallbacks,
    TurnMark,
    TurnPolicy,
)
from specifications.interfaces.llm import (
    AttachmentRef,
    ChatMessage,
    ModelCatalogueProtocol,
    ToolDefinition,
    is_reminder,
    opens_turn,
)

# Sends a summary request (the conversation, then the summary prompt) and returns the text.
Summarizer = Callable[[list[ChatMessage]], Awaitable[str]]
logger = logging.getLogger(__name__)

# Families the provider library may not list under the name a gateway (OpenRouter, a BYOK
# proxy) uses. Consulted after the organization's own sizes and the library's model table.
DEFAULT_MODEL_CONTEXT_LIMITS: dict[str, int] = {
    "claude": 200_000,
    "gpt-4o": 128_000,
    "gpt-4.1": 1_000_000,
    "gpt-5": 400_000,
    "o3": 200_000,
    "o4": 200_000,
    "deepseek-r1": 64_000,
    "deepseek-v3": 64_000,
    "deepseek-v4": 1_048_576,
    "gemini": 1_000_000,
    "mimo": 1_000_000,
    "kimi": 256_000,
    "qwen3": 256_000,
    "glm": 200_000,
    "grok": 256_000,
    "llama-4": 1_000_000,
}
FALLBACK_CONTEXT_LIMIT = 128_000
# Where a model's window came from, from the most to the least trustworthy.
LIMIT_OVERRIDE = "override"
LIMIT_PROVIDER = "provider"
LIMIT_LITELLM = "litellm"
LIMIT_FAMILY = "family"
LIMIT_DEFAULT = "default"
# What a cached request is worth keeping whole for: an image in the conversation, in characters.
IMAGE_CHARS = 6_400
# The share of the window a pruning must free, to be worth the cache it costs.
MIN_PRUNE_RATIO = 0.15
# What the next requests may measure, of one a provider refused as too large.
OBSERVED_WINDOW_RATIO = 0.95
# A single item is never cut below this to make a request fit.
MIN_ITEM_CHARS = 2_000
_CUT_PASSES = 4


@dataclass(frozen=True)
class ContextLimit:
    """A model's input window and where that figure came from."""

    tokens: int
    source: str


def family_context_limit(model: str) -> int | None:
    """The window of the model family a name belongs to; the longest matching family wins."""
    name = model.lower().split("/")[-1]
    matches = [key for key in DEFAULT_MODEL_CONTEXT_LIMITS if key in name]
    return DEFAULT_MODEL_CONTEXT_LIMITS[max(matches, key=len)] if matches else None


def threshold(limit: int, ratio: float, reserve: int = 0) -> int:
    """Tokens at which a tier triggers: a share of the window, never closer to it than ``reserve``.

    A share alone leaves a 128K window with 13K tokens after a 90% trigger, less than the reply
    a reasoning model may write; the reserve is the room the reply needs. Never below half the
    window, so a large reply budget cannot make a small window compact on every step.
    """
    by_share = int(limit * ratio)
    if reserve <= 0:
        return by_share
    return max(min(by_share, limit - reserve), limit // 2)


def reply_reserve(max_tokens: int, limit: int) -> int:
    """The room kept for the reply: capped, so that a wildcard ``output_tokens`` setting (65K)
    does not take 50K of the working context."""
    return min(max(0, max_tokens), 16_384, limit // 4)


_unknown_windows_reported: set[str] = set()


@dataclass
class ExecutionContext:
    session_id: str
    event_queue: asyncio.Queue[AgentEvent | None]
    parent_model: str
    tenant_org_id: str = "default_org"
    tenant_user_id: str = "dev_user"
    # Someone other than the session's owner asked for this turn or wrote into it: the owner's
    # personal memory and collections are then not theirs to use.
    others_spoke: bool = False
    # The session, which ``session_id`` is not for a subagent working in its own sandbox.
    root_session_id: str = ""
    plan_mode: bool = False
    # Set once the workspace has been snapshotted for this turn, before its first change.
    checkpointed: bool = False
    # The message the turn is answering, which its checkpoints name (``message_taken``).
    turn: TurnMark | None = None
    checkpoint_label: str = "turn"
    # Held while the snapshot is taken. ``checkpoint_owner`` is the context that records it, for
    # a subagent working in its parent's tree: they share one snapshot.
    checkpoint_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    checkpoint_owner: ExecutionContext | None = None
    # Folders whose snapshot failed, which the person was told once in the turn.
    checkpoint_failures: set[str] = field(default_factory=set)
    # Which models failed during the turn, shared with its subagents' contexts.
    provider_health: ProviderHealth = field(default_factory=ProviderHealth)
    # Shell commands this turn that a dedicated tool covers (see ``tools/shell_intent.py``).
    shell_file_operations: int = 0
    # The checklist as the agent last sent it this turn, so an unchanged re-send is a no-op.
    checklist: list[dict[str, Any]] | None = None
    # Enforced tool scope for constrained callers (e.g. the unauthenticated Slack path).
    # None means no restriction; a frozenset is an allowlist the registry enforces server-side.
    allowed_tools: frozenset[str] | None = None
    # Never usable in this turn, whatever the allowlist (e.g. Slack's blocked tools).
    denied_tools: frozenset[str] = frozenset()
    # Allowed tools whose definitions are only sent once loaded (``load_tools``), and those the
    # session has loaded so far.
    deferred_tools: frozenset[str] = frozenset()
    loaded_tools: set[str] = field(default_factory=set)
    loaded_tools_order: list[str] = field(default_factory=list)
    # MCP servers with usage guidance this turn, and the guidance the agent has in effect so far
    # (server -> digest). ``guidance_pending`` holds what was put in effect during the turn and is
    # not in the request yet; the orchestrator moves it into the turn's context note.
    guidance_by_server: dict[str, ServerGuidance] = field(default_factory=dict)
    guidance_in_effect: dict[str, str] = field(default_factory=dict)
    guidance_pending: list[ServerGuidance] = field(default_factory=list)
    # A subagent has a conversation of its own and no context note: it reads guidance in the
    # result of ``load_guidance`` instead.
    guidance_in_result: bool = False
    # Skill instructions the agent has in effect (skill -> digest, and the texts), and standing
    # text added this turn that is not in the request yet (skills, a cloned repository's
    # AGENTS.md): the orchestrator moves it into the turn's context note.
    skills_in_effect: dict[str, str] = field(default_factory=dict)
    skill_texts: dict[str, str] = field(default_factory=dict)
    standing_pending: list[str] = field(default_factory=list)
    # The same for a subfolder's instructions, by folder: they add to the repository's.
    folders_pending: dict[str, str] = field(default_factory=dict)
    # Subfolders whose ``AGENTS.md`` was looked for this turn, and how much of them was added
    # (``tools/folder_instructions.py``).
    instruction_folders: set[str] = field(default_factory=set)
    instruction_chars: int = 0
    # Model data governance for every request this turn makes: propagated
    # onto each ModelRequest so the gateway can pass it to the provider.
    zero_retention: bool = False
    region: str = ""
    # Optional toolsets enabled for this turn (e.g. "slack"). Tools tagged with a toolset
    # are only visible/callable when their tag is in this set.
    enabled_toolsets: frozenset[str] = frozenset()
    # Turn-scoped tool collaborators (approvals, questions, sandbox provisioning, ...).
    callbacks: TurnCallbacks = field(default_factory=TurnCallbacks)
    # Organization/agent policy for this turn: generation parameters and git rules.
    policy: TurnPolicy = field(default_factory=TurnPolicy)
    # Copied from the turn policy so the tool registry can read it from the context.
    sandbox_capabilities: frozenset[str] | None = None
    # Images the agent asked to look at this turn (view_image). They ride every model request
    # of the turn but are never stored in the conversation, so they cannot reach a later turn.
    turn_images: list[AttachmentRef] = field(default_factory=list)
    # Where git, test and build tools act when the agent names no folder. Seeded from the
    # turn policy and set by the first ``clone_repository`` of a session that has none.
    active_repository: str = ""
    # Variables the agent set for the session's commands (``env_set``), seeded from the policy.
    agent_env: dict[str, str] = field(default_factory=dict)
    # The prompt size the provider reported for the turn's latest request (0 until one did, and
    # again after a compaction): the floor for the next request's estimate.
    measured_prompt_tokens: int = 0
    # Turn index in session execution (used for offload outputs naming and traces)
    turn_index: int = 1
    # Set by ``wait_for`` when it registered a wait that will wake the session: only then does
    # the step end the turn (a wait that settled at once is acted on in the same turn).
    wait_registered: bool = False
    # The post-edit diagnostics said once this turn that the project is not set up; later edits
    # with the same environment failure stay quiet.
    setup_noted: bool = False
    # Folders whose setups were checked this turn (``prepare_folder``): checked once, not before
    # every command.
    prepared_folders: set[str] = field(default_factory=set)
    # Setups that failed this turn (folder -> their fingerprint): not run again before it ends.
    failed_setups: dict[str, str] = field(default_factory=dict)
    # folder -> ``owner/name`` of its clone ("" for none), looked up when a gated call raised the
    # question of which repository a remembered approval applies to.
    repository_slugs: dict[str, str] = field(default_factory=dict)
    # The turn's spend, shared with its subagents' contexts (see ``subagent_scope``).
    turn_spend: TurnSpend = field(default_factory=TurnSpend)
    # Set on a subagent's own context: which child it is.
    subagent: SubagentFrame | None = None
    # Roles a repository defines in ``.majordome/agents/*.md``, found when it was cloned.
    repository_subagents: dict[str, SubagentConfig] = field(default_factory=dict)

    # The text of the reply being streamed, until it joins the conversation.
    partial_reply: Callable[[], str] | None = None

    def message_taken(self) -> None:
        """A message sent during the turn joined the conversation: the next change is snapshotted
        again, so the workspace can go back to just before that message too."""
        if self.turn is not None:
            self.turn = replace(self.turn, index=self.turn.index + 1)
        if self.checkpointed:
            # "Latest turn" in the Changes view measures from the turn's first snapshot.
            self.checkpoint_label = "message"
            self.checkpointed = False


current_execution_ctx: contextvars.ContextVar[ExecutionContext | None] = contextvars.ContextVar(
    "current_execution_ctx", default=None
)


class CompactionResult(list[ChatMessage]):
    """Result of context hygiene pass containing messages and compaction metadata."""

    def __init__(
        self,
        messages: Sequence[ChatMessage] = (),
        *,
        compacted: bool = False,
        tokens_before: int = 0,
        tokens_after: int = 0,
        summary: str | None = None,
        summary_status: str = "",
        compacted_count: int = 0,
        kept: Sequence[ChatMessage] = (),
    ) -> None:
        super().__init__(messages)
        self.compacted = compacted
        self.tokens_before = tokens_before
        self.tokens_after = tokens_after
        self.summary = summary
        self.summary_status = summary_status
        self.compacted_count = compacted_count
        # What the checkpoint stores: the conversation as it is sent from now on.
        self.kept = list(kept)


@dataclass
class _Compaction:
    """The pieces and the result of one Tier-3 compaction."""

    middle: list[ChatMessage]
    summary: str | None
    summary_status: str
    composed: list[ChatMessage]


class ContextManager:
    """Manages token budgeting, Tier 2 tool payload pruning, and Tier 3 anchor compaction."""

    def __init__(
        self,
        tier2_threshold_ratio: float = 0.70,
        tier3_threshold_ratio: float = 0.85,
        target_prune_ratio: float = 0.45,
        target_summary_ratio: float = 0.35,
        recent_turns_to_preserve: int = 3,
        min_steps_between_compactions: int = 5,
        emergency_threshold_ratio: float = 0.90,
        catalogue: ModelCatalogueProtocol | None = None,
    ) -> None:
        self.tier2_threshold_ratio = tier2_threshold_ratio
        self.tier3_threshold_ratio = tier3_threshold_ratio
        self.target_prune_ratio = target_prune_ratio
        self.target_summary_ratio = target_summary_ratio
        self.recent_turns_to_preserve = recent_turns_to_preserve
        self.min_steps_between_compactions = min_steps_between_compactions
        self.emergency_threshold_ratio = emergency_threshold_ratio
        self.catalogue = catalogue

    def get_model_context_limit(self, model: str, overrides: Sequence[tuple[str, int]] = ()) -> int:
        """The model's input window (see ``resolve_context_limit`` for where it comes from)."""
        return self.resolve_context_limit(model, overrides).tokens

    def resolve_context_limit(
        self, model: str, overrides: Sequence[tuple[str, int]] = ()
    ) -> ContextLimit:
        """The input window: the organization's own size, the catalogue, the library's, a family's.

        A catalogue that only has the default for a model (it never heard of it) does not count:
        the later sources are better informed than a guess.
        """
        name = model.lower()
        for pattern, size in overrides:
            if name == pattern.lower() or fnmatch(name, pattern.lower()):
                return ContextLimit(size, LIMIT_OVERRIDE)
        if self.catalogue is not None:
            spec = self.catalogue.get_model_spec(model)
            source = getattr(spec, "context_source", LIMIT_PROVIDER)
            if spec and spec.context_window > 0 and source != LIMIT_DEFAULT:
                return ContextLimit(spec.context_window, source)
        try:
            # `max_input_tokens` is the context window; `get_max_tokens` is the *output* cap.
            info = litellm.get_model_info(model)
            window = info.get("max_input_tokens") or info.get("max_tokens")
            if window and isinstance(window, int):
                return ContextLimit(window, LIMIT_LITELLM)
        except Exception:
            pass
        if (family := family_context_limit(model)) is not None:
            return ContextLimit(family, LIMIT_FAMILY)
        if name not in _unknown_windows_reported:
            _unknown_windows_reported.add(name)
            logger.warning(
                "No context window known for %s; assuming %d tokens. Set one under "
                "context_windows if it is larger.",
                model,
                FALLBACK_CONTEXT_LIMIT,
            )
        return ContextLimit(FALLBACK_CONTEXT_LIMIT, LIMIT_DEFAULT)

    def count_tokens(
        self, model: str, messages: list[ChatMessage], tools: Sequence[ToolDefinition] = ()
    ) -> int:
        """Everything the request sends (see ``llm_gateway.tokens.request_tokens``)."""
        return request_tokens(model, messages, tools)

    def _prune_single_message(
        self, msg: ChatMessage, names: dict[str, str]
    ) -> tuple[ChatMessage, int]:
        """Prune one message if eligible, returning (new_msg, chars_freed)."""
        name = names.get(msg.tool_call_id or "", "")
        if msg.role == "tool" and (
            is_skill_result(name, msg.content) or is_decision(name, msg.content)
        ):
            return msg, 0
        if msg.attachments and is_reminder(msg):
            # An image the agent opened: its note names the file, which can be opened again.
            return replace(msg, attachments=None), IMAGE_CHARS * len(msg.attachments)
        if msg.role == "tool" and msg.content:
            lines = msg.content.splitlines()
            if len(lines) > 5 or len(msg.content) > 300:
                receipt = _result_receipt(msg.content, name)
                return replace(msg, content=receipt), max(0, len(msg.content) - len(receipt))
            return msg, 0
        if msg.role == "assistant" and msg.tool_calls:
            pruned_calls = _prune_arguments(msg.tool_calls)
            if pruned_calls != msg.tool_calls:
                before_len = sum(len(str(c)) for c in msg.tool_calls)
                after_len = sum(len(str(c)) for c in pruned_calls)
                return replace(msg, tool_calls=pruned_calls), max(0, before_len - after_len)
        return msg, 0

    def prune_tool_payloads(
        self,
        messages: list[ChatMessage],
        recent_turns_to_preserve: int | None = None,
        target_chars_to_free: int | None = None,
    ) -> list[ChatMessage]:
        """
        Tier 2 Compaction: Replace verbose tool results and the large arguments of older calls
        (a file written, a patch, an artifact) with compact receipts.
        When target_chars_to_free is set, prunes oldest step groups forward until the target
        savings are met so large-context models retain recent unpruned steps down to target_prune_ratio.
        """
        preserve_count = (
            recent_turns_to_preserve
            if recent_turns_to_preserve is not None
            else self.recent_turns_to_preserve
        )
        split_index = self._recent_start(messages, preserve_count)
        if split_index is None:
            return list(messages)
        names = _tool_names(messages)
        said = last_said(messages)
        pruned_messages: list[ChatMessage] = []
        freed_chars = 0
        stop_pruning = False

        for idx, msg in enumerate(messages):
            if idx >= split_index:
                pruned_messages.append(msg)
                continue
            if (
                target_chars_to_free is not None
                and freed_chars >= target_chars_to_free
                and msg.role == "assistant"
            ):
                stop_pruning = True
            if stop_pruning:
                pruned_messages.append(msg)
                continue
            if is_context_note(msg):
                new_msg = without_superseded_parts(msg, said, idx)
                freed = len(msg.content or "") - len(new_msg.content or "")
            else:
                new_msg, freed = self._prune_single_message(msg, names)
            freed_chars += freed
            pruned_messages.append(new_msg)

        return pruned_messages

    def _recent_start(self, messages: list[ChatMessage], steps: int) -> int | None:
        """Where the last ``steps`` model steps begin (an assistant message), or ``None`` when the
        conversation has no more steps than that. A step is never split from its tool results."""
        boundaries = [i for i, message in enumerate(messages) if message.role == "assistant"]
        if len(boundaries) <= steps:
            return None
        return boundaries[-steps]

    def _recent_start_by_budget(
        self,
        messages: list[ChatMessage],
        max_tail_tokens: int = 24_000,
        min_turns: int = 2,
        max_turns: int = 32,
    ) -> int | None:
        """Where the recent tail begins, accumulating whole step groups up to max_tail_tokens."""
        boundaries = [i for i, message in enumerate(messages) if message.role == "assistant"]
        if len(boundaries) <= min_turns:
            return None

        accumulated_chars = 0
        target_chars = max_tail_tokens * 4
        chosen_steps = min_turns

        for step_idx in range(1, min(len(boundaries), max_turns + 1)):
            start_i = boundaries[-step_idx]
            end_i = boundaries[-step_idx + 1] if step_idx > 1 else len(messages)
            step_chars = sum(
                len(m.content or "")
                + len(m.reasoning or "")
                + sum(len(str(c)) for c in (m.tool_calls or []))
                for m in messages[start_i:end_i]
            )
            if step_idx > min_turns and (accumulated_chars + step_chars) > target_chars:
                break
            accumulated_chars += step_chars
            chosen_steps = step_idx

        return boundaries[-chosen_steps]

    def _partition(
        self,
        messages: list[ChatMessage],
        recent_turns_to_preserve: int | None = None,
        max_tail_tokens: int | None = None,
    ) -> tuple[list[ChatMessage], list[ChatMessage], list[ChatMessage]] | None:
        """Split into (anchors, compactable middle, preserved tail).

        The anchors are the system prompt and the message that opened the turn, whoever sent it,
        never the session's first message: in a long session that is an old question, and
        compacting the current one away would lose the goal.
        """
        if max_tail_tokens is not None and recent_turns_to_preserve is None:
            tail_start = self._recent_start_by_budget(messages, max_tail_tokens=max_tail_tokens)
        else:
            steps = (
                recent_turns_to_preserve
                if recent_turns_to_preserve is not None
                else self.recent_turns_to_preserve
            )
            tail_start = self._recent_start(messages, steps)
        if tail_start is None:
            return None
        lead = 0
        while lead < len(messages) and messages[lead].role == "system":
            lead += 1
        current = _current_request(messages)
        anchored = current is not None and lead <= current < tail_start
        anchor_msgs: list[ChatMessage] = []
        # An earlier bridge merged into the anchored request: it leaves the anchor, and goes to
        # the middle, so the skills and messages it carried are carried again.
        earlier_bridge: list[ChatMessage] = []
        if anchored and current is not None:
            anchor = messages[current]
            content = anchor.content or ""
            if blocks := compacted_blocks(content):
                earlier_bridge = [ChatMessage(role="user", content=block) for block in blocks]
                anchor = replace(anchor, content=without_compacted_blocks(content).strip())
            anchor_msgs.append(_with_file_excerpts(anchor))
        head = [*messages[:lead], *anchor_msgs]
        middle = earlier_bridge + [
            message
            for index, message in enumerate(messages[lead:tail_start], start=lead)
            if not (anchored and index == current)
        ]
        if not middle:
            return None
        return head, middle, messages[tail_start:]

    async def _compact(
        self,
        messages: list[ChatMessage],
        summarize: Summarizer | None,
        recent_turns_to_preserve: int | None,
        max_tail_tokens: int | None = None,
        window_tokens: int = FALLBACK_CONTEXT_LIMIT,
    ) -> _Compaction | None:
        """The one compaction both entry points use: anchors kept, the middle summarised."""
        parts = self._partition(
            messages,
            recent_turns_to_preserve=recent_turns_to_preserve,
            max_tail_tokens=max_tail_tokens,
        )
        if parts is None:
            return None
        head, middle, tail = parts
        summary, status = await _summarize(messages, middle, summarize)
        bridge = build_bridge(middle, summary, window_tokens)
        composed = repair_tool_pairs([*head, bridge, *tail])
        return _Compaction(middle, summary, status, composed)

    async def compact_with_summary(
        self,
        messages: list[ChatMessage],
        summarize: Summarizer | None = None,
        recent_turns_to_preserve: int | None = None,
        max_tail_tokens: int | None = None,
    ) -> list[ChatMessage]:
        """Tier 3: anchors kept, the middle replaced by a bridge (with a model-written summary
        when ``summarize`` is given, and when it fails the bridge alone)."""
        compaction = await self._compact(
            messages,
            summarize,
            recent_turns_to_preserve,
            max_tail_tokens=max_tail_tokens,
        )
        return list(messages) if compaction is None else compaction.composed

    def ratios(self) -> tuple[float, float]:
        """(prune, compact) shares of the window for the running turn: its organization's
        settings when the turn carries them, else this manager's own."""
        ctx = current_execution_ctx.get()
        return self._ratios_of(ctx.policy.generation if ctx is not None else GenerationParams())

    def _ratios_of(self, generation: GenerationParams) -> tuple[float, float]:
        return (
            generation.context_prune_ratio or self.tier2_threshold_ratio,
            generation.context_compact_ratio or self.tier3_threshold_ratio,
        )

    def figures(self, model: str, generation: GenerationParams) -> dict[str, Any]:
        """The window and thresholds a turn on ``model`` works with, as its events carry them."""
        window = self.resolve_context_limit(model, generation.context_windows)
        target = generation.context_target_tokens
        limit = min(window.tokens, target) if target > 0 else window.tokens
        reserve = reply_reserve(generation.max_tokens or 0, limit)
        prune, compact = self._ratios_of(generation)
        return {
            "context_limit": limit,
            "context_model_limit": window.tokens,
            "context_target_tokens": target,
            "context_source": window.source,
            "context_tier2_tokens": threshold(limit, prune, reserve),
            "context_tier3_tokens": threshold(limit, compact, reserve),
        }

    def should_compact_tier3(
        self,
        tokens: int,
        limit: int,
        step: int | None = None,
        last_compaction_step: int | None = None,
        force_compaction: bool = False,
        reserve_tokens: int = 0,
    ) -> bool:
        """Determines whether Tier 3 compaction should trigger, enforcing hysteresis.

        Never sooner than some steps after the last one, however full the window: what a
        compaction keeps can be too large by itself, and then another would only summarise the
        summary. ``enforce_hygiene_async`` cuts the largest items instead.
        """
        if force_compaction:
            return True
        if tokens < threshold(limit, self.ratios()[1], reserve_tokens):
            return False
        if step is not None and last_compaction_step is not None:
            if step - last_compaction_step < self.min_steps_between_compactions:
                return False
        return True

    async def enforce_hygiene_async(
        self,
        model: str,
        messages: list[ChatMessage],
        summarize: Summarizer | None = None,
        *,
        tools: Sequence[ToolDefinition] = (),
        measured_tokens: int = 0,
        overrides: Sequence[tuple[str, int]] = (),
        step: int | None = None,
        last_compaction_step: int | None = None,
        force_compaction: bool = False,
        target_tokens: int = 0,
        reserve_tokens: int = 0,
    ) -> CompactionResult:
        """Runs progressive Tier 2 & Tier 3 hygiene checks against model context limits.

        ``target_tokens`` caps the window the thresholds apply to: a model with a 1M window
        otherwise works for hundreds of steps at half a million tokens per request, each step
        slower and costlier, and loses track of its own progress well before the window ends.
        ``reserve_tokens`` is the room the model's reply needs: no tier triggers closer to the
        window than that (a quarter of the window at most).
        """
        limit = self.get_model_context_limit(model, overrides)
        if target_tokens > 0:
            limit = min(limit, target_tokens)
        reserve_tokens = reply_reserve(reserve_tokens, limit)
        counted = self.count_tokens(model, messages, tools)
        # What the provider measured beyond the count holds for what is left of the request too.
        unseen = max(0, measured_tokens - counted)
        tokens = tokens_before = counted + unseen
        given = messages

        # Tier 2 check (> 70%): batch-prune oldest payloads down to target_prune_ratio (45%)
        compacts = self.should_compact_tier3(
            tokens, limit, step, last_compaction_step, force_compaction, reserve_tokens
        )
        if tokens >= threshold(limit, self.ratios()[0], reserve_tokens):
            target_chars = max(0, tokens - int(limit * self.target_prune_ratio)) * CHARS_PER_TOKEN
            pruned = _without_bound_reasoning(
                self.prune_tool_payloads(messages, target_chars_to_free=target_chars), model
            )
            left = self.count_tokens(model, pruned, tools) + unseen
            full = threshold(limit, self.emergency_threshold_ratio, reserve_tokens)
            enough = left < threshold(limit, self.ratios()[1], reserve_tokens)
            # Every rewrite costs the provider's cache of what follows it: one that frees a
            # step's worth would be paid again at the next. A conversation about to be compacted
            # is summarised as it stands, from that cache, unless it is too full for the summary.
            worthwhile = tokens - left >= limit * MIN_PRUNE_RATIO
            compacts = compacts and (force_compaction or not (worthwhile and enough))
            if (worthwhile and not compacts) or tokens >= full:
                messages, tokens = pruned, left

        # Tier 3 (> 85% or forced), when pruning is not enough
        compaction: _Compaction | None = None
        if compacts:
            max_tail = (
                None
                if force_compaction
                else min(24_000, max(4_000, int(limit * self.target_summary_ratio)))
            )
            compaction = await self._compact(
                messages,
                summarize,
                self.recent_turns_to_preserve if force_compaction else None,
                max_tail_tokens=max_tail,
                window_tokens=limit,
            )
            if compaction is not None:
                messages = compaction.composed
                tokens = self.count_tokens(model, messages, tools) + unseen

        # What is kept is itself too large for the window: its largest items are cut.
        # In a few passes, since a character is only roughly a quarter of a token.
        for _ in range(_CUT_PASSES):
            if tokens < threshold(limit, self.emergency_threshold_ratio, reserve_tokens):
                break
            fits = int(threshold(limit, self.ratios()[1], reserve_tokens) * 0.9)
            messages = _cut_largest(messages, (tokens - fits) * CHARS_PER_TOKEN)
            tokens = self.count_tokens(model, messages, tools) + unseen

        if messages != given:
            messages = _without_bound_reasoning(messages, model)
        if compaction is None:
            return CompactionResult(messages, tokens_before=tokens_before, tokens_after=tokens)
        return CompactionResult(
            messages,
            compacted=True,
            tokens_before=tokens_before,
            tokens_after=tokens,
            summary=compaction.summary,
            summary_status=compaction.summary_status,
            compacted_count=len(compaction.middle),
            # Without the turn's files, whose bytes are never stored.
            kept=[replace(m, attachments=None) for m in messages if m.role != "system"],
        )


# Tool-call arguments longer than this (a whole file, a patch, an artifact) are replaced in
# older steps; the file or artifact itself is where the content lives.
ARGUMENT_PRUNE_CHARS = 1_500
_OFFLOAD_PATH = re.compile(r"Full output saved to (/workspace/\.majordome/outputs/\S+?\.txt)")


def _tool_names(messages: Sequence[ChatMessage]) -> dict[str, str]:
    """Tool call id -> tool name, for the receipts of the calls' results."""
    names: dict[str, str] = {}
    for message in messages:
        for call in message.tool_calls or []:
            name = (call.get("function") or {}).get("name")
            if call.get("id") and name:
                names[str(call["id"])] = str(name)
    return names


def _result_receipt(content: str, tool_name: str) -> str:
    """What stands in for an old tool result: its size, and where the full output can be read."""
    label = f"Tool result of {tool_name}" if tool_name else "Tool result"
    saved = _OFFLOAD_PATH.search(content)
    where = f"; full output: {saved.group(1)}" if saved else ""
    return (
        f"[{label} ({len(content.splitlines())} lines, {len(content)} chars) pruned to "
        f"preserve active reasoning context{where}]"
    )


def _prune_arguments(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The calls with every long string argument replaced by its size; the JSON stays valid."""
    pruned: list[dict[str, Any]] = []
    for call in calls:
        function = call.get("function") or {}
        raw = function.get("arguments")
        if not isinstance(raw, str) or len(raw) <= ARGUMENT_PRUNE_CHARS:
            pruned.append(call)
            continue
        try:
            arguments = json.loads(raw)
        except ValueError:
            pruned.append(call)
            continue
        if not isinstance(arguments, dict):
            pruned.append(call)
            continue
        shortened = {
            key: f"[{len(value)} chars omitted from an older step]"
            if isinstance(value, str) and len(value) > ARGUMENT_PRUNE_CHARS // 3
            else value
            for key, value in arguments.items()
        }
        pruned.append({**call, "function": {**function, "arguments": json.dumps(shortened)}})
    return pruned


async def _ask_for_summary(summarize: Summarizer, request: list[ChatMessage]) -> str | None:
    try:
        return (await summarize(request)).strip()
    except Exception as err:
        logger.warning("Summarising a compaction failed: %s", err)
        return None


async def _summarize(
    messages: list[ChatMessage], middle: list[ChatMessage], summarize: Summarizer | None
) -> tuple[str, str]:
    """The checkpoint for ``middle`` and how it was made.

    The model is asked on the conversation as it stands, then once more with a stricter note;
    an answer that is empty, carries tool-call markup or lacks the headings is never kept. When
    both fail, the digest of the tool history stands in, so a compaction never leaves nothing.
    """
    if summarize is not None:
        prompt = summary_prompt(messages)
        attempts = (
            (prompt, SUMMARY_STATUS_MODEL),
            (f"{prompt}\n\n{RETRY_NOTE}", SUMMARY_STATUS_MODEL_RETRY),
        )
        for text, status in attempts:
            answer = await _ask_for_summary(
                summarize, [*messages, ChatMessage(role="user", content=text)]
            )
            if valid_summary(answer):
                return str(answer), status
            logger.warning("Compaction summary rejected (%s chars)", len(answer or ""))
    return tool_history_digest(middle), SUMMARY_STATUS_DIGEST


def _current_request(messages: Sequence[ChatMessage]) -> int | None:
    """Index of the message that opened the turn: the person's (not one sent while it ran), or
    the platform's own opener of an automatic turn."""
    for index in range(len(messages) - 1, -1, -1):
        if opens_turn(messages[index]) and messages[index].name != "user_steering":
            return index
    return None


def latest_person_request(messages: Sequence[ChatMessage]) -> str:
    """The text of the person's latest request, which an automatic turn carries on from."""
    for message in reversed(messages):
        if (
            message.role == "user"
            and not is_reminder(message)
            and message.name != "user_steering"
            and message.content
        ):
            return message.content
    return ""


def _without_bound_reasoning(messages: list[ChatMessage], model: str) -> list[ChatMessage]:
    """A rewritten conversation without its signed reasoning, for a model that takes a block back
    only after the exact conversation that led to it: sent all the same, the request is refused."""
    if not binds_reasoning(model):
        return messages
    return [replace(m, reasoning_blocks=None) if m.reasoning_blocks else m for m in messages]


def _texts(message: ChatMessage) -> list[str]:
    """What can be cut of a message: its text, then the text of each file attached to it."""
    if message.role == "system":
        return []
    return [message.content or "", *(file.text or "" for file in message.attachments or [])]


def _with_text(message: ChatMessage, part: int, text: str) -> ChatMessage:
    """``message`` with one of its ``_texts`` replaced."""
    if part == 0:
        return replace(message, content=text)
    files = list(message.attachments or [])
    files[part - 1] = replace(files[part - 1], text=text)
    return replace(message, attachments=files)


def _with_file_excerpts(message: ChatMessage) -> ChatMessage:
    """``message`` with its text files cut to an excerpt: the agent has their paths."""
    for part, text in enumerate(_texts(message)):
        if part > 0 and len(text) > MIN_ITEM_CHARS:
            message = _with_text(message, part, clip(text, MIN_ITEM_CHARS))
    return message


def _cut_largest(messages: list[ChatMessage], excess_chars: int) -> list[ChatMessage]:
    """``messages`` with the largest texts, attached files and call arguments cut until
    ``excess_chars`` are gone (or nothing is left worth cutting), whatever their age: a request
    that does not fit answers nobody. The transcript and the files stay whole."""
    cut = list(messages)
    while excess_chars > 0:
        items = [(len(t), i, part) for i, m in enumerate(cut) for part, t in enumerate(_texts(m))]
        size, index, part = max(items, default=(0, 0, 0))
        if size <= MIN_ITEM_CHARS:
            break
        smaller = clip(_texts(cut[index])[part], max(MIN_ITEM_CHARS, size - excess_chars))
        excess_chars -= size - len(smaller)
        cut[index] = _with_text(cut[index], part, smaller)
    if excess_chars > 0:
        cut = [
            replace(m, tool_calls=_prune_arguments(m.tool_calls)) if m.tool_calls else m
            for m in cut
        ]
    return cut


def _render_call(call: dict[str, Any]) -> str:
    function = call.get("function", {})
    name = str(function.get("name", "?"))
    arguments = " ".join(str(function.get("arguments", "")).split())
    limit = 1500 if name == "update_task_checklist" else 300
    return f"{name}({arguments[:limit]}{'...' if len(arguments) > limit else ''})"


def render_transcript(messages: list[ChatMessage], max_chars: int = 120_000) -> str:
    """Plain-text rendering of messages for a summarizer prompt (bounded).

    Each call keeps its arguments (which file, which command, which pull request), since the
    summary is all that survives of them. Over the bound the middle of the rendering is cut,
    not its start: the first steps hold the decisions everything after builds on.
    """
    lines: list[str] = []
    # Few messages leave room for more of each.
    each = max(600, max_chars // max(1, 2 * len(messages)))
    for message in messages:
        if message.reasoning and message.role == "assistant":
            lines.append(f"assistant thought: {' '.join(message.reasoning.split())[:400]}")
        if message.content:
            snippet = " ".join(message.content.split())[:each]
            lines.append(f"{message.role}: {snippet}")
        for call in message.tool_calls or []:
            lines.append(f"assistant called {_render_call(call)}")
    text = "\n".join(lines)
    if len(text) <= max_chars:
        return text
    half = max_chars // 2
    return f"{text[:half]}\n[... {len(text) - max_chars} characters omitted ...]\n{text[-half:]}"
