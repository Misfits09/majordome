"""Organization policy for the Slack assistant, as resolved from the `slack` settings domain."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

# Slack event `channel_type` -> the policy vocabulary used by `allowed_channel_types`.
_EVENT_TO_POLICY_TYPE = {"channel": "public", "group": "private", "im": "im", "mpim": "mpim"}
ALL_CHANNEL_TYPES = frozenset({"public", "private", "im", "mpim"})
# An ``outbound_channels`` entry: every channel the bot has been invited to (never a direct
# message), so a bot can be used wherever it is invited without listing channel ids.
INVITED_CHANNELS = "*"
# How a thread reply that does not mention the bot is taken: ignored ("mention"), answered when
# it reads like a request ("auto"), or answered when a classifier model says it asks the bot
# for something ("classifier").
THREAD_FOLLOW_UP_MODES = ("mention", "auto", "classifier")


def _as_list(raw: Any) -> list[str]:
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(",") if part.strip()]
    if isinstance(raw, list | tuple):
        return [str(item).strip() for item in raw if str(item).strip()]
    return []


# How long the last policy read stands in for one that cannot be read.
LAST_POLICY_SECONDS = 900.0
RULES_UNREADABLE = (
    "⚠️ I could not read this organization's Slack rules, so I did not start. "
    "Please try again in a few minutes."
)


@dataclass(frozen=True)
class ChannelProfile:
    """How the assistant behaves in one channel: its persona, house rules, tools and image."""

    agent_persona: str = ""
    instructions: str = ""
    allowed_tools: tuple[str, ...] = ()
    sandbox_image: str = ""
    # "thread" or "private"; empty keeps the bot's (or its route's) mode.
    response_mode: str = ""
    # The repository ("owner/name") and branch a session in this channel works on. Sessions
    # still start blank: the turn's prompt names them and the agent clones them first.
    repository: str = ""
    branch: str = ""

    @classmethod
    def from_mapping(cls, raw: Any) -> ChannelProfile | None:
        if not isinstance(raw, Mapping):
            return None
        return cls(
            agent_persona=str(raw.get("agent_persona") or ""),
            instructions=str(raw.get("instructions") or "")[:2000],
            allowed_tools=tuple(_as_list(raw.get("allowed_tools"))),
            sandbox_image=str(raw.get("sandbox_image") or ""),
            response_mode=str(raw.get("response_mode") or ""),
            repository=str(raw.get("repository") or "").strip()[:200],
            branch=str(raw.get("branch") or "").strip()[:200],
        )


def _profiles(raw: Any) -> Mapping[str, ChannelProfile]:
    if not isinstance(raw, Mapping):
        return {}
    found = {str(channel): ChannelProfile.from_mapping(value) for channel, value in raw.items()}
    return {channel: profile for channel, profile in found.items() if profile is not None}


@dataclass(frozen=True)
class SlackOrgPolicy:
    """What the org permits the assistant to do (all fields default to the permissive value)."""

    # ``False``: the settings could not be read, so nobody can tell what they forbid. A turn then
    # keeps no tool but the ones no list takes away: it can only answer.
    readable: bool = True
    dm_policy: str = ""
    outbound_channels: frozenset[str] = field(default_factory=frozenset)
    allowed_channel_types: frozenset[str] = ALL_CHANNEL_TYPES
    auto_link_by_verified_email: bool = False
    # "allow" or "refuse" guests and people of other organizations; anything else leaves it to
    # the deployment (``SLACK_EXTERNAL_PEOPLE``).
    external_people: str = ""
    # Empty means "no organization restriction" (the deployment's env allowlist applies).
    allowed_tools: tuple[str, ...] = ()
    # The agent of the bot (or of its routing decision) a thread runs; set by the bot, not
    # by an organization setting.
    default_agent_persona: str = ""
    # Where "Open in Majordome" links point (empty: no link).
    web_base_url: str = ""
    live_progress: bool = True
    long_output_to_file: bool = True
    long_output_chars: int = 3500
    # Let the agent's messages notify a whole channel or user group.
    broadcast_mentions: bool = False
    # Apply the deployment's blocked tools to linked members' own requests too.
    restrict_linked_members: bool = False
    channel_profiles: Mapping[str, ChannelProfile] = field(default_factory=dict)
    # A top-level direct message continues the person's last DM session when it was active in
    # the last this many minutes (0: every top-level message starts a new session).
    dm_continue_minutes: int = 60
    thread_follow_ups: str = "mention"
    # The follow-up classifier's model (empty: the router's classifier model, else the
    # organization's default model).
    follow_up_classifier_model: str = ""

    def profile_for(self, channel_id: str) -> ChannelProfile | None:
        return self.channel_profiles.get(channel_id)

    def allows_channel_type(self, event_channel_type: str | None) -> bool:
        policy_type = _EVENT_TO_POLICY_TYPE.get(event_channel_type or "im", "public")
        return policy_type in self.allowed_channel_types

    @classmethod
    def from_settings(cls, settings: Mapping[str, Any] | None) -> SlackOrgPolicy:
        source = settings or {}
        types = frozenset(_as_list(source.get("allowed_channel_types"))) or ALL_CHANNEL_TYPES
        return cls(
            dm_policy=str(source.get("dm_policy") or ""),
            outbound_channels=frozenset(_as_list(source.get("outbound_channels"))),
            allowed_channel_types=types,
            auto_link_by_verified_email=bool(source.get("auto_link_by_verified_email", False)),
            external_people=str(source.get("external_people") or "").strip().lower(),
            allowed_tools=tuple(_as_list(source.get("allowed_tools"))),
            web_base_url=str(source.get("web_base_url") or "").rstrip("/"),
            live_progress=bool(source.get("live_progress", True)),
            long_output_to_file=bool(source.get("long_output_to_file", True)),
            long_output_chars=int(source.get("long_output_chars") or 3500),
            broadcast_mentions=bool(source.get("broadcast_mentions", False)),
            restrict_linked_members=bool(source.get("restrict_linked_members", False)),
            channel_profiles=_profiles(source.get("channel_profiles")),
            dm_continue_minutes=max(0, int(source.get("dm_continue_minutes", 60) or 0)),
            thread_follow_ups=_follow_up_mode(source.get("thread_follow_ups")),
            follow_up_classifier_model=str(source.get("follow_up_classifier_model") or "").strip(),
        )


def _follow_up_mode(raw: Any) -> str:
    mode = str(raw or "").strip().lower()
    return mode if mode in THREAD_FOLLOW_UP_MODES else "mention"
