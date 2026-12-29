"""Who may talk to the bot and how much: channel rules, rate limits, quotas, policy."""

import inspect
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from agent_core.permissions import FORGE_PUBLISH_TOOLS
from agent_core.tool_loading import ESSENTIAL_TOOLS

from slack_assistant.config import SlackAssistantSettings
from slack_assistant.guardrails import (
    DEFAULT_BLOCKED_TOOLS,
    QuotaDecision,
    failure_scope,
    parse_tool_csv,
)
from slack_assistant.policy import ChannelProfile, SlackOrgPolicy
from slack_assistant.state import SlackAssistantState
from specifications.interfaces.agent import TurnOverlay

logger = logging.getLogger(__name__)


def allowed_in_channel(
    policy: SlackOrgPolicy, profile: ChannelProfile | None
) -> tuple[str, ...] | None:
    """The tools the organization and the channel both allow; None when neither lists any."""
    everywhere = policy.allowed_tools or None
    here = (profile.allowed_tools or None) if profile is not None else None
    if everywhere is None or "*" in everywhere:
        return here or everywhere
    if here is None or "*" in here:
        return everywhere
    return tuple(tool for tool in everywhere if tool in here)


def tool_selection(
    settings: SlackAssistantSettings, allowed: tuple[str, ...] | None
) -> tuple[frozenset[str] | None, frozenset[str]]:
    """(allowed tool names or None for every tool, blocked tool names) for Slack turns;
    ``allowed`` is the organization's list, None leaving it to ``SLACK_ALLOWED_TOOLS``."""
    names = (
        parse_tool_csv(settings.slack_allowed_tools) or frozenset({"*"})
        if allowed is None
        else frozenset(allowed)
    )
    blocked = parse_tool_csv(settings.slack_blocked_tools) or frozenset(DEFAULT_BLOCKED_TOOLS)
    # A blocklist cannot take away what a platform gate sends the agent to.
    return (None if "*" in names else names), blocked - ESSENTIAL_TOOLS


@dataclass(frozen=True)
class Requester:
    """Who a Slack turn is for, as far as its limits go."""

    # The member the session belongs to: a direct message or a private request of their own.
    owns_session: bool = False
    # The member, of the thread's organization, who publishes as themselves in it.
    publishes_as: str | None = None
    # A linked member whose role only reads: they publish nothing, as in the web cockpit.
    read_only: bool = False


GUEST = Requester()


def turn_limits(
    settings: SlackAssistantSettings,
    policy: SlackOrgPolicy,
    channel_id: str,
    requester: Requester,
) -> TurnOverlay:
    """What a Slack turn may do: the one rule, for the turn a message starts and for one rebuilt
    from its session. ``channel_id`` is empty for a direct message, which has no channel rules.

    The blocklist guards against anyone in the workspace reaching publishing tools through the
    bot. A linked member's own session runs with their account and credentials, as in the web
    cockpit, unless the organization restricts members too.
    """
    profile = policy.profile_for(channel_id) if channel_id else None
    allowed, blocked = tool_selection(settings, allowed_in_channel(policy, profile))
    limits = TurnOverlay(
        # The channel's agent, else the routed or bot's agent, else the organization's.
        default_agent_id=(profile.agent_persona if profile else "")
        or policy.default_agent_persona
        or None,
        allowed_tools=allowed if policy.readable else frozenset(),
        denied_tools=blocked,
    )
    if requester.read_only:
        return limits.for_guest()
    if requester.owns_session:
        if not policy.restrict_linked_members:
            return replace(limits, denied_tools=frozenset())
        # A pull request opened through the GitHub API is still a pull request.
        return replace(limits, forge_writes=not blocked & FORGE_PUBLISH_TOOLS)
    if requester.publishes_as and not policy.restrict_linked_members:
        return limits.publishing_as(requester.publishes_as)
    return limits.for_guest()


class SlackAdmissionMixin(SlackAssistantState):
    """Who may talk to the bot and how much: channel rules, rate limits, quotas, policy."""

    def should_respond_to_thread_message(
        self,
        text: str,
        channel_type: str | None,
        user_id: str | None,
    ) -> bool:
        """Determines if an incoming message in a thread warrants a bot response."""
        # 1. Direct Messages (IM) always get a response
        if channel_type == "im":
            return True

        # 2. If the bot is explicitly mentioned, always respond
        if self.bot_user_id and f"<@{self.bot_user_id}>" in text:
            return True

        # 3. If the message starts with an @mention of someone else who is NOT the bot, ignore it
        mention_match = re.search(r"^<@([A-Z0-9]+)>", text.strip())
        if mention_match:
            target_id = mention_match.group(1)
            if self.bot_user_id and target_id != self.bot_user_id:
                return False

        # 4. Skip common conversational pleasantries / acknowledgments between users
        clean = text.strip().lower()
        pleasantries = {
            "thanks",
            "thank you",
            "thx",
            "ty",
            "ok",
            "okay",
            "k",
            "cool",
            "great",
            "nice",
            "awesome",
            "perfect",
            "got it",
            "understood",
            "lgtm",
            "looks good",
            "sounds good",
            "done",
            "+1",
            "agreed",
            "np",
            "no problem",
            "you're welcome",
            "welcome",
        }
        if clean in pleasantries or clean.rstrip("!.") in pleasantries:
            return False

        # 5. In public threads, if bot is not mentioned, only respond if message appears to be an instruction
        action_keywords = (
            "can you",
            "could you",
            "please",
            "help",
            "fix",
            "run",
            "why",
            "what",
            "how",
            "show",
            "check",
            "do ",
            "build",
            "deploy",
            "debug",
        )
        if any(kw in clean for kw in action_keywords):
            return True

        return False

    def _slack_whitelisted_tools(
        self,
        base: list[str] | None = None,
        org_allowed: tuple[str, ...] = (),
        blocked: frozenset[str] | None = None,
    ) -> list[str] | None:
        """The tool allowlist for a Slack turn, ``None`` meaning every tool.

        ``SLACK_ALLOWED_TOOLS`` (or the organization's list) narrowed to the bound agent's
        whitelist when it declares one. A wildcard on both sides stays unrestricted rather than
        becoming a list of the tools registered now: MCP tools only exist once the turn starts,
        and a list would hide them. The blocked tools are enforced apart, as the overlay's
        ``denied_tools``; ``blocked`` is that turn's set (default: the deployment's list), so an
        agent's own allowlist never takes back what the turn was given.
        """
        allowed, default_blocked = tool_selection(self.settings, org_allowed or None)
        blocked = default_blocked if blocked is None else blocked
        return TurnOverlay(allowed_tools=allowed, denied_tools=blocked).tool_scope(base)

    def _rate_limit_decision(
        self, team_id: str, user_id: str | None, channel_id: str, now: float
    ) -> QuotaDecision | None:
        """Token-bucket check per ``(team,user)`` then ``(team,channel)``; consumes on pass."""
        if user_id and self._user_rate_limiter is not None:
            verdict = self._user_rate_limiter.evaluate((f"user:{team_id}:{user_id}",), now)
            if not verdict.allowed:
                self._rate_counters["rate_limit_user_denied"] += 1
                return QuotaDecision(
                    False,
                    "rate_limit_user",
                    "🚦 *Rate limit reached.* You have sent requests faster than this "
                    f"workspace allows; please try again in about "
                    f"{verdict.retry_after_seconds} seconds.",
                    verdict.retry_after_seconds,
                )
        if self._channel_rate_limiter is not None:
            verdict = self._channel_rate_limiter.evaluate((f"channel:{team_id}:{channel_id}",), now)
            if not verdict.allowed:
                self._rate_counters["rate_limit_channel_denied"] += 1
                return QuotaDecision(
                    False,
                    "rate_limit_channel",
                    "🚦 *Channel rate limit reached.* This Slack channel is sending "
                    "requests faster than the workspace allows; please try again in about "
                    f"{verdict.retry_after_seconds} seconds.",
                    verdict.retry_after_seconds,
                )
        self._rate_counters["rate_limit_admitted"] += 1
        return None

    async def _pre_dispatch_guard(
        self,
        *,
        team_id: str,
        session_id: str,
        org_id: str,
        user_id: str | None,
        channel_id: str,
    ) -> QuotaDecision | None:
        """Everything that must be checked *before* an orchestrator turn is admitted.

        Returns ``None`` when the request may proceed, otherwise a denial carrying the
        message to surface to the user. Order: consecutive-failure breaker, token-bucket
        rate limits, then the per-workspace quota gate — cheapest and most-local first.
        """
        now = self._clock()
        scope_key = failure_scope(team_id or session_id, user_id, channel_id)
        if self._failures.is_blocked(scope_key, now):
            wait = self._failures.retry_after_seconds(scope_key, now)
            return QuotaDecision(
                False,
                "failure_breaker",
                "⚠️ *Temporarily paused.* Your last requests all failed on my side; "
                f"please retry in about {wait} seconds.",
                wait,
            )
        rate_denial = self._rate_limit_decision(team_id, user_id, channel_id, now)
        if rate_denial is not None:
            return rate_denial
        if self.quota_gate is not None:
            decision = await self.quota_gate.evaluate(
                team_id=team_id,
                org_id=org_id,
                user_id=user_id,
                channel_id=channel_id,
                active_sessions=len(self._active_turns),
                now=now,
            )
            # The gate returns a decision object whether it allows or denies — it does NOT
            # return None on allow. Returning it unconditionally would treat every allowed
            # turn as a denial and refuse it with the generic policy message.
            return None if decision.allowed else decision
        return None

    @staticmethod
    def _denial_text(denial: QuotaDecision) -> str:
        """The message to surface for a denial, always naming the reason."""
        if denial.message:
            return denial.message
        reason = denial.reason or "unspecified"
        return (
            f"Your request was not permitted by the workspace policy ({reason}). "
            "A workspace administrator can raise the Slack quota or rate limits in the "
            "settings; use the web cockpit where the full toolset is available meanwhile."
        )

    async def _send_ephemeral(
        self,
        *,
        text: str,
        channel_id: str,
        user_id: str | None,
        thread_ts: str,
        is_dm: bool,
        ephemeral_fn: Callable[..., Any] | None,
        fallback_say: Callable[..., Any],
    ) -> None:
        """Deliver a denial notice to the caller, ephemerally where Slack supports it.

        Ephemeral messages are not supported in 1:1 DMs, so those (and any failure to post
        ephemerally) fall back to the normal thread reply rather than dropping the notice
        — a denial that is never delivered is exactly the invisible failure invariant 10
        forbids.
        """
        if is_dm or not user_id:
            await fallback_say(text=text, thread_ts=thread_ts)
            return
        if ephemeral_fn is not None:
            outcome = ephemeral_fn(text=text, thread_ts=thread_ts, user=user_id)
            if inspect.isawaitable(outcome):
                await outcome
            return
        client = getattr(self.app, "client", None)
        poster = getattr(client, "chat_postEphemeral", None)
        if callable(poster):
            try:
                await poster(channel=channel_id, user=user_id, text=text, thread_ts=thread_ts)
                return
            except Exception as err:
                logger.warning("Ephemeral Slack reply failed, falling back to thread: %s", err)
        await fallback_say(text=text, thread_ts=thread_ts)

    async def _load_org_policy(self, org_id: str) -> SlackOrgPolicy:
        """The organization's Slack policy. When it cannot be read, the last one read a short time
        ago, else one marked unreadable, under which no turn starts."""
        bot = getattr(self, "bot", None)
        if self._resolve_slack_policy_fn is None:
            return bot.apply_to(SlackOrgPolicy()) if bot is not None else SlackOrgPolicy()
        policy = SlackOrgPolicy()
        try:
            # The resolver applies the bot's overrides as a preset (locks win).
            policy = await self._resolve_slack_policy_fn(org_id)
            self._last_policies[org_id] = policy
        except Exception as err:
            logger.warning("Slack policy resolution failed for %s: %s", org_id, err)
            policy = self._last_policies.get(org_id) or SlackOrgPolicy(readable=False)
        return bot.with_agent(policy) if bot is not None else policy

    def quota_counters(self) -> dict[str, int]:
        """Rate-limit and quota counters for ``GET /v1/slack/status``."""
        counters = dict(self._rate_counters)
        counters["rate_limit_active_buckets"] = (
            self._user_rate_limiter.active_buckets if self._user_rate_limiter else 0
        ) + (self._channel_rate_limiter.active_buckets if self._channel_rate_limiter else 0)
        if self.quota_gate is not None:
            counters.update(self.quota_gate.counters())
        counters.update(self._health.as_counters(self._clock()))
        return counters
