"""Slack workspace binding endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from api.auth.access import _require_admin
from api.services.slack_bots import SlackBotStore
from api.services.slack_link import (
    bind_workspace,
    unbind_workspace,
    workspace_org,
)

router = APIRouter(prefix="/v1", tags=["Slack"])


class WorkspaceBinding(BaseModel):
    connected_team_id: str | None
    bound_org_id: str | None
    bound_to_this_org: bool


async def _connected_team(request: Request, org_id: str) -> str | None:
    """The workspace the organization's bots belong to (``auth.test`` on save)."""
    store = getattr(request.app.state, "slack_bot_store", None) or SlackBotStore(
        getattr(request.app.state, "db_manager", None)
    )
    return next((b.team_id for b in await store.list(org_id) if b.team_id), None)


@router.get("/admin/slack/workspace", response_model=WorkspaceBinding)
async def get_workspace_binding(request: Request) -> WorkspaceBinding:
    org_id, _, _ = _require_admin(request)
    team_id = await _connected_team(request, org_id)
    bound = await workspace_org(getattr(request.app.state, "db_manager", None), team_id or "")
    return WorkspaceBinding(
        connected_team_id=team_id, bound_org_id=bound, bound_to_this_org=bound == org_id
    )


@router.put("/admin/slack/workspace", response_model=WorkspaceBinding)
async def bind_connected_workspace(request: Request) -> WorkspaceBinding:
    """Bind the currently connected Slack workspace to the administrator's organization."""
    org_id, admin_id, _ = _require_admin(request)
    team_id = await _connected_team(request, org_id)
    if not team_id:
        raise HTTPException(status_code=409, detail="No Slack workspace is connected")
    db_mgr = getattr(request.app.state, "db_manager", None)
    try:
        await bind_workspace(db_mgr, team_id, org_id, admin_id)
    except ValueError as err:
        raise HTTPException(status_code=409, detail=str(err)) from err
    return WorkspaceBinding(connected_team_id=team_id, bound_org_id=org_id, bound_to_this_org=True)


@router.delete("/admin/slack/workspace", response_model=WorkspaceBinding)
async def unbind_connected_workspace(request: Request) -> WorkspaceBinding:
    org_id, _, _ = _require_admin(request)
    team_id = await _connected_team(request, org_id) or ""
    await unbind_workspace(getattr(request.app.state, "db_manager", None), team_id, org_id)
    bound = await workspace_org(getattr(request.app.state, "db_manager", None), team_id)
    return WorkspaceBinding(
        connected_team_id=team_id or None, bound_org_id=bound, bound_to_this_org=bound == org_id
    )
