"""The MCP servers a mission's callers supply values for: checked when the mission is saved, and
asked of each call before its run starts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from api.services.mcp_turn import servers_by_id
from api.services.missions import MissionError
from api.services.ownership import visible
from api.services.run_credentials import (
    MAX_VALUES_CHARS,
    Sealed,
    caller_value_names,
    seal,
)
from api.services.teams import member_viewer
from specifications.interfaces.automation import Mission
from specifications.interfaces.ownership import Viewer

# {server id or name: {header or variable: value}}, as a caller sends them.
Given = Mapping[str, Mapping[str, str]]


@dataclass(frozen=True)
class ServerNeeds:
    """One server of the mission and the values its caller provides."""

    server_id: str
    name: str
    transport: str
    endpoint: str
    names: tuple[str, ...]
    required: bool


async def _viewer_of(db_mgr: Any, mission: Mission) -> Viewer:
    """Whose servers the mission's runs may use."""
    if mission.scope == "user" and mission.user_id:
        return await member_viewer(db_mgr, mission.org_id, mission.user_id)
    return Viewer(user_id="", teams=frozenset({mission.team_id} if mission.team_id else ()))


async def needs_of(db_mgr: Any, mission: Mission) -> list[ServerNeeds]:
    """What the mission's callers provide; ``MissionError`` when one of its servers cannot be used
    that way (any more)."""
    if not mission.caller_servers:
        return []
    rows = await servers_by_id(
        db_mgr, mission.org_id, [s.server_id for s in mission.caller_servers]
    )
    viewer = await _viewer_of(db_mgr, mission)
    needs: list[ServerNeeds] = []
    for wanted in mission.caller_servers:
        row = rows.get(wanted.server_id)
        if row is None or not visible(row, viewer):
            raise MissionError(
                f"The mission's runs cannot use the MCP server '{wanted.server_id}'.",
                "caller_servers",
            )
        names = tuple(caller_value_names(row["encrypted_auth"]))
        if not names:
            raise MissionError(
                f"The MCP server '{row['name']}' has no value its caller provides: mark one in its "
                "settings.",
                "caller_servers",
            )
        needs.append(
            ServerNeeds(
                wanted.server_id,
                row["name"],
                row["transport"],
                row["endpoint_or_command"],
                names,
                wanted.required,
            )
        )
    return needs


async def seal_given(
    db_mgr: Any, mission: Mission, given: Given, *, update: bool = False
) -> Sealed:
    """The call's values, sealed, or ``MissionError`` saying what is missing or not expected. No
    message carries a value. An ``update`` names only the servers whose values change."""
    needs = await needs_of(db_mgr, mission)
    if sum(len(v) for values in given.values() for v in values.values()) > MAX_VALUES_CHARS:
        raise MissionError(f"The credentials are limited to {MAX_VALUES_CHARS:,} characters.")
    left = dict(given)
    sealed: Sealed = {}
    for need in needs:
        key = need.server_id if need.server_id in left else need.name
        values = left.pop(key, None)
        if not values:
            if need.required and not update:
                raise MissionError(
                    f"Missing credentials for '{need.name}': {', '.join(need.names)}."
                )
            continue
        _check_values(need, values)
        sealed[need.server_id] = seal(need.endpoint, values)
    if left:
        raise MissionError(f"The mission takes no credentials for: {', '.join(sorted(left))}.")
    return sealed


def _check_values(need: ServerNeeds, values: Mapping[str, str]) -> None:
    unknown = sorted(set(values) - set(need.names))
    if unknown:
        raise MissionError(f"'{need.name}' takes no value for: {', '.join(unknown)}.")
    missing = [name for name in need.names if not values.get(name)]
    if missing:
        raise MissionError(f"Missing credentials for '{need.name}': {', '.join(missing)}.")
    # Sent as HTTP headers: a line break would add another one, and only ASCII goes through.
    if need.transport != "stdio":
        for name, value in values.items():
            if not value.isascii() or not value.isprintable():
                raise MissionError(
                    f"The value of '{name}' for '{need.name}' is not a header value."
                )
