"""The Slack thread and policy of the session a tool call runs for.

Any replica may run a session's turn (a resumed one, one sent from the web app), so both come
from what every replica reads: the session's record and the organization's settings. A session
whose thread or rules cannot be read gets no answer rather than a wider one: ``ScopeUnknownError``
ends the call, as "no thread" would lift a private channel's confinement.
"""

from __future__ import annotations

import re
from typing import Any

from agent_core.context import current_execution_ctx

from slack_assistant.people import SlackPeopleMixin
from slack_assistant.policy import SlackOrgPolicy
from specifications.interfaces.agent import SlackAccess
from specifications.interfaces.session import SessionSource

DM_POLICIES = ("none", "paired", "all")
_SLACK_USER = re.compile(r"[UW][A-Z0-9_]*")
_MENTION = re.compile(r"<@([UW][A-Z0-9_]+)(?:\|[^>]*)?>")


class ScopeUnknownError(RuntimeError):
    """Where the session belongs in Slack, or what it may do there, could not be read."""


class SlackSessionScopeMixin(SlackPeopleMixin):
    def _slack_access(self) -> SlackAccess:
        ctx = current_execution_ctx.get()
        access = getattr(getattr(ctx, "policy", None), "slack", None)
        return access if isinstance(access, SlackAccess) else SlackAccess()

    async def _current_slack_context(self) -> tuple[str, str] | None:
        """The (channel, thread) the executing session answers in; None for one that did not
        start in Slack."""
        ctx = current_execution_ctx.get()
        session_id = ctx.session_id if ctx else ""
        if not ctx or not session_id:
            return None
        known = self._session_meta.get(session_id)
        if self.session_store is None:
            return known
        from_slack = session_id.startswith("slack_") or self._slack_access().mode == "thread"
        try:
            record = await self.session_store.get_session(
                session_id, ctx.tenant_org_id, include_history=False
            )
        except Exception as err:
            if known is not None:
                return known
            raise ScopeUnknownError("this conversation's Slack thread could not be read") from err
        if not from_slack and (record is None or record.source != SessionSource.SLACK):
            return known
        metadata = record.metadata if record and isinstance(record.metadata, dict) else {}
        channel = str(metadata.get("slack_channel_id") or "")
        thread_ts = str(metadata.get("slack_thread_ts") or "")
        if channel and thread_ts:
            return channel, thread_ts
        if known is None:
            raise ScopeUnknownError("this conversation's Slack thread is not known")
        return known

    async def _turn_policy(self) -> SlackOrgPolicy:
        """The organization's Slack policy, as its settings are now."""
        ctx = current_execution_ctx.get()
        policy = await self._load_org_policy(ctx.tenant_org_id if ctx else "")
        if not policy.readable:
            raise ScopeUnknownError("this organization's Slack policy could not be read")
        return policy

    async def _dm_policy(self) -> str:
        chosen = (await self._turn_policy()).dm_policy or self.settings.slack_dm_policy or ""
        chosen = chosen.strip().lower()
        return chosen if chosen in DM_POLICIES else "paired"

    async def _outbound_allowlist(self, *, in_thread: bool) -> frozenset[str]:
        """The channels the organization lists. The deployment's list stands in for an empty one
        only where the session has no Slack thread: it never widens what a thread may do."""
        policy = await self._turn_policy()
        organization_decides = in_thread and self._resolve_slack_policy_fn is not None
        if policy.outbound_channels or organization_decides:
            return policy.outbound_channels
        listed = (self.settings.slack_outbound_channels or "").split(",")
        return frozenset(item.strip() for item in listed if item.strip())

    async def _find_users(self, query: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def _slack_id_of(self, target: str) -> str | None:
        """The Slack user ``target`` names: their Slack id or mention, their e-mail address, or
        the id of the Majordome member they are linked to."""
        wanted = target.strip()
        if mention := _MENTION.fullmatch(wanted):
            return mention.group(1)
        if _SLACK_USER.fullmatch(wanted):
            return wanted
        if "@" in wanted.lstrip("@"):
            found = [
                str(user.get("id") or "")
                for user in await self._find_users(wanted)
                if str((user.get("profile") or {}).get("email") or "").lower() == wanted.lower()
            ]
            return found[0] if len(found) == 1 else None
        ctx = current_execution_ctx.get()
        if self._slack_user_fn is None or ctx is None:
            return None
        return await self._slack_user_fn(ctx.tenant_org_id, wanted)

    async def _is_linked(self, slack_user_id: str) -> bool:
        """Whether the Slack user is a member of the session's organization."""
        ctx = current_execution_ctx.get()
        org_id = ctx.tenant_org_id if ctx else ""
        policy = await self._turn_policy()
        return await self._linked_member(slack_user_id, org_id, policy) is not None
