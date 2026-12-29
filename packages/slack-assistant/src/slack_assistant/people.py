"""Who writes to the bot: a colleague of its workspace, or someone from outside.

Slack Connect brings people of other organizations into a shared channel, and a workspace may
have guest accounts. Slack's own description of the person (``users.info``) tells them apart;
what they write about themselves (a name, an e-mail address) proves nothing.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Literal

from slack_sdk.errors import SlackApiError

from slack_assistant.policy import SlackOrgPolicy
from slack_assistant.state import SlackAssistantState

logger = logging.getLogger(__name__)

PersonKind = Literal["colleague", "external", "guest", "unknown"]
# Slack's answers for someone the bot's workspace does not know.
_NOT_VISIBLE = frozenset({"user_not_found", "user_not_visible", "users_not_found"})

OUTSIDER_REFUSAL = (
    "🔒 Only full members of this Slack workspace can use this bot. An administrator can also "
    "allow guests and people from other organizations in Majordome (Settings > Slack)."
)
UNKNOWN_PERSON_REFUSAL = (
    "🔒 I could not check with Slack who you are, so I did not start. Please try again in a moment."
)


@dataclass(frozen=True)
class Workspace:
    """The workspace the bot is installed in, and its Enterprise Grid organization if any."""

    team_id: str = ""
    enterprise_id: str = ""

    def has(self, profile: dict[str, Any]) -> bool | None:
        """Whether the person's account is the workspace's; None when Slack does not say."""
        grid = profile.get("enterprise_user")
        grid = grid if isinstance(grid, dict) else {}
        if self.enterprise_id and grid.get("enterprise_id"):
            # Someone of another workspace of the same company is a colleague.
            return bool(grid["enterprise_id"] == self.enterprise_id)
        team = profile.get("team_id")
        return None if not (self.team_id and team) else bool(team == self.team_id)


def kind_of(profile: dict[str, Any], workspace: Workspace) -> PersonKind:
    if profile.get("is_stranger") or workspace.has(profile) is False:
        return "external"
    if profile.get("is_restricted") or profile.get("is_ultra_restricted"):
        return "guest"
    return "colleague"


def confirmed_email(profile: dict[str, Any], workspace: Workspace) -> str:
    """The address the workspace itself vouches for: a full account's, confirmed. Empty for
    anyone else, whose profile another organization may control."""
    if not workspace.has(profile) or kind_of(profile, workspace) != "colleague":
        return ""
    if profile.get("is_email_confirmed") is not True or profile.get("deleted"):
        return ""
    return str((profile.get("profile") or {}).get("email") or "")


class SlackPeopleMixin(SlackAssistantState):
    @property
    def _workspace(self) -> Workspace:
        return Workspace(self.team_id or "", self.enterprise_id or "")

    async def _slack_profile(self, user_id: str) -> dict[str, Any] | None:
        """The person as Slack describes them, for at most ``PROFILE_TTL_SECONDS`` from memory;
        None when Slack describes nobody. Raises when it does not answer."""
        if (cached := self._slack_user_cache.get(user_id)) is not None:
            return cached
        response = await self.app.client.users_info(user=user_id)
        data = response.data if hasattr(response, "data") else response
        user = data.get("user") if isinstance(data, dict) else None
        if not isinstance(user, dict):
            return None
        self._slack_user_cache[user_id] = user
        return user

    async def _fetch_slack_user(self, user_id: str) -> dict[str, Any] | None:
        """The same, None when Slack does not answer either."""
        if not user_id:
            return None
        try:
            return await self._slack_profile(user_id)
        except Exception as err:
            logger.debug("Failed fetching Slack user %s: %s", user_id, err)
            return None

    async def _kind_of_person(self, user_id: str) -> PersonKind:
        try:
            profile = await self._slack_profile(user_id)
        except SlackApiError as err:
            code = str(err.response.get("error") or "")
            if code in _NOT_VISIBLE:
                return "external"
            logger.warning("Slack did not say who %s is: %s", user_id, code)
            return "unknown"
        except Exception as err:
            logger.warning("Slack did not say who %s is: %s", user_id, type(err).__name__)
            return "unknown"
        return kind_of(profile, self._workspace) if profile is not None else "colleague"

    def _admits_outsiders(self, policy: SlackOrgPolicy) -> bool:
        chosen = policy.external_people
        if chosen not in ("allow", "refuse"):
            chosen = self.settings.slack_external_people.strip().lower()
        return chosen == "allow"

    async def _outsider_refusal(
        self, user_id: str | None, org_id: str, policy: SlackOrgPolicy
    ) -> str | None:
        """Why this person may not use the bot, or None when they may. A member who connected
        their own Slack account is one, whatever kind of account it is."""
        # Without a connection there is nobody to ask (and no message to answer).
        if not user_id or not self._slack_api_ready or self._admits_outsiders(policy):
            return None
        kind = await self._kind_of_person(user_id)
        if kind == "colleague" or await self._linked_member(user_id, org_id, policy):
            return None
        return UNKNOWN_PERSON_REFUSAL if kind == "unknown" else OUTSIDER_REFUSAL
