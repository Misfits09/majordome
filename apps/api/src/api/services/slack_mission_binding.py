"""Binding a mission to the Slack channels the command was run in, on behalf of the person.

Running the bot's command in the channel is the proof the person is in it (Slack only lets a
member of a channel run a command there), and the bot being in it is what lets the runs read it.
Who may bind is who may manage the mission. A mission holds several (read two private channels,
report in a third), all through one bot. A binding is made only here and removed here or by a
manager in the cockpit: saving a mission never changes it.
"""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Any

from api.services.agent_access import principal_for
from api.services.audit import AuditService
from api.services.missions import MissionStore
from api.services.ownership import manageable, visible
from specifications.interfaces.automation import (
    MAX_SLACK_BINDINGS,
    Mission,
    SlackBinding,
    confines_posts,
)


async def bind_mission(
    db_mgr: Any,
    missions: MissionStore,
    org_id: str,
    member_id: str,
    mission_id: str,
    binding: SlackBinding,
    bind: bool,
) -> str:
    """Bind (or unbind) ``mission_id`` to ``binding.channel``; the answer for the person."""
    viewer = (await principal_for(db_mgr, org_id, member_id)).viewer
    mission = await missions.get(org_id, mission_id)
    if mission is None or not (visible(mission, viewer) or manageable(mission, viewer)):
        return f"I found no mission `{mission_id}` you can see in this organization."
    if not manageable(mission, viewer):
        return f"You may not change *{mission.name}*: only those who manage it can bind it."
    stored = replace(binding, bound_by=member_id, bound_at=int(time.time()))
    refusal: list[str] = []

    def change(current: tuple[SlackBinding, ...]) -> tuple[SlackBinding, ...]:
        # Decided under the row's lock, on the bindings as they are now.
        problem = _bind_problem(current, stored) if bind else _unbind_problem(current, stored)
        if problem:
            refusal.append(problem)
            return current
        if bind:
            return (*current, stored)
        return tuple(b for b in current if b.channel != stored.channel)

    changed = await missions.change_bindings(org_id, mission.id, change)
    if changed is None:
        return f"I could not change *{mission.name}*: it was deleted meanwhile."
    if refusal:
        return refusal[0].format(name=mission.name, channel=f"<#{binding.channel}>")
    await _audit(
        db_mgr,
        org_id,
        member_id,
        mission.id,
        binding.channel,
        "slack_bind" if bind else "slack_unbind",
    )
    return _bound_reply(changed, binding) if bind else _unbound_reply(changed, binding)


def _bind_problem(current: tuple[SlackBinding, ...], wanted: SlackBinding) -> str | None:
    if any(b.channel == wanted.channel for b in current):
        return "*{name}* is already bound to {channel}."
    if any(b.bot_id != wanted.bot_id for b in current):
        return (
            "*{name}* reads its other channels through another bot: bind {channel} with that "
            "bot's command, so one bot reads them all."
        )
    if len(current) >= MAX_SLACK_BINDINGS:
        return f"*{{name}}* is bound to {MAX_SLACK_BINDINGS} channels already: unbind one first."
    return None


def _unbind_problem(current: tuple[SlackBinding, ...], wanted: SlackBinding) -> str | None:
    if all(b.channel != wanted.channel for b in current):
        return "*{name}* is not bound to {channel}."
    return None


def _channels(bindings: tuple[SlackBinding, ...]) -> str:
    return ", ".join(f"<#{b.channel}>" for b in bindings)


def _bound_reply(mission: Mission, binding: SlackBinding) -> str:
    head = f"*{mission.name}* is bound to <#{binding.channel}>: its runs read this channel."
    if confines_posts(mission.slack_bindings) is None:
        return f"{head} They read public channels too."
    return (
        f"{head} As one of its channels is private, everything the runs post goes only to its "
        f"bound channels: {_channels(mission.slack_bindings)}."
    )


def _unbound_reply(mission: Mission, binding: SlackBinding) -> str:
    left = f" It still reads {_channels(mission.slack_bindings)}." if mission.slack_bindings else ""
    return f"*{mission.name}* no longer reads <#{binding.channel}>.{left}"


async def _audit(
    db_mgr: Any, org_id: str, member_id: str, mission_id: str, channel: str, action: str
) -> None:
    await AuditService(db_mgr).record(
        "settings_change",
        org_id=org_id,
        actor_user_id=member_id,
        result_summary=f"{action.replace('_', ' ')} {channel} for mission {mission_id}",
        metadata={"action": action, "mission_id": mission_id, "slack_channel": channel},
    )
