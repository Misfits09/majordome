"""What the organization decided for Microsoft Teams, Mattermost and Discord (the ``chat``
settings), read at each message so a change applies at once on every replica."""

from __future__ import annotations

from typing import Any

from api.services.personas import find_agent
from api.services.settings import effective_settings
from specifications.interfaces.chat import ChatPolicy, channel_of
from specifications.interfaces.ownership import Viewer


async def _in_use(db_mgr: Any, org_id: str, agent_id: str) -> str:
    """The chosen agent, or "" once it is deleted or disabled: a stale setting must not stop the
    bot from answering. Who may use it is checked at each turn."""
    if not agent_id:
        return ""
    agent = await find_agent(db_mgr, org_id, Viewer(user_id="", is_org_admin=True), agent_id)
    return agent_id if agent is not None and agent.enabled else ""


async def chat_policy(db_mgr: Any, org_id: str) -> ChatPolicy:
    values = await effective_settings(db_mgr, org_id, "chat")
    listed = (channel_of(str(c).strip()) for c in values["allowed_channels"] or [])
    return ChatPolicy(
        agent_id=await _in_use(db_mgr, org_id, str(values["agent"] or "").strip()),
        allowed_channels=frozenset(c for c in listed if c),
        allow_guests=bool(values["allow_guests"]),
    )
