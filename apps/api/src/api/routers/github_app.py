"""Mapping GitHub App installations to organizations.

The administrator starts from Majordome: ``install-url`` returns GitHub's install link with a
signed ``state`` naming the organization and the administrator. GitHub redirects back to
``/v1/github/setup`` with the new installation id; the state must verify, belong to the caller,
and GitHub must confirm the installation, before it is mapped.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from git_engine.engine import GitEngine
from pydantic import BaseModel, Field

from api.auth import oauth_state
from api.auth.access import _require_admin
from api.auth.identity import resolve_identity
from api.auth.roles import is_admin, with_live_roles
from api.services.audit import AuditService
from api.services.git_credentials import exchange_github_code, linked_github_token
from api.services.github_installations import (
    bind_installation,
    install_url,
    installations_for_org,
    unbind_installation,
)

router = APIRouter(prefix="/v1", tags=["GitHub App"])

_STATE_PURPOSE = "github_install"
INSTALLATION_LOOKUP_ATTEMPTS = 4
INSTALLATION_LOOKUP_DELAY_SECONDS = 1.0

logger = logging.getLogger(__name__)


class InstallationInfo(BaseModel):
    installation_id: int
    account_login: str


class InstallationList(BaseModel):
    app_configured: bool = Field(..., description="GitHub App credentials are configured")
    install_url: str | None = Field(
        default=None,
        description="Where to install the App for this organization (needs GITHUB_APP_SLUG)",
    )
    installations: list[InstallationInfo] = Field(default_factory=list)


def _engine(request: Request) -> GitEngine | None:
    engine = getattr(request.app.state, "git_engine", None)
    return engine if isinstance(engine, GitEngine) else None


@router.get("/admin/github/installations", response_model=InstallationList)
async def list_installations(request: Request) -> InstallationList:
    org_id, _, _ = _require_admin(request)
    engine = _engine(request)
    settings = engine.settings if engine else None
    configured = bool(settings and settings.github_app_id and settings.github_app_private_key)
    # A link of ours that mints GitHub's install link when clicked: the signed state then lives
    # ten minutes from the click, not from when the settings page was opened.
    url = (
        "/v1/admin/github/install" if configured and settings and settings.github_app_slug else None
    )
    found = await installations_for_org(getattr(request.app.state, "db_manager", None), org_id)
    return InstallationList(
        app_configured=configured,
        install_url=url,
        installations=[InstallationInfo(**vars(i)) for i in found],
    )


@router.get("/admin/github/install")
async def start_installation(request: Request) -> RedirectResponse:
    """Send the administrator to GitHub to install the App, with a fresh signed state."""
    org_id, user_id, _ = _require_admin(request)
    engine = _engine(request)
    slug = engine.settings.github_app_slug if engine else None
    if not slug:
        raise HTTPException(status_code=409, detail="Set GITHUB_APP_SLUG to install the App.")
    state = oauth_state.sign({"purpose": _STATE_PURPOSE, "org_id": org_id, "user_id": user_id})
    return RedirectResponse(install_url(slug, state), status_code=303)


@router.get("/github/setup")
async def finish_installation(
    request: Request, installation_id: int, state: str = "", setup_action: str = ""
) -> RedirectResponse:
    """GitHub's post-install redirect: map the installation to the organization in ``state``."""
    return await map_installation(request, installation_id, state)


def is_install_state(state: str | None) -> bool:
    """Whether ``state`` is a signed install link of ours, expired or not (not a sign-in)."""
    return oauth_state.signed_purpose(state or "") == _STATE_PURPOSE


async def _caller(request: Request) -> tuple[str, str, list[str]]:
    """The signed-in member, with their roles as stored now.

    GitHub's redirect can land on ``/api/auth/*``, which the authentication middleware does
    not handle: without it the roles would be the ones frozen in the session cookie at sign-in.
    """
    ctx = resolve_identity(request)
    live = ctx and await with_live_roles(ctx, getattr(request.app.state, "db_manager", None))
    if not live:
        raise HTTPException(status_code=401, detail="Sign in to Majordome, then start again.")
    return live.org_id, live.user_id, list(live.roles)


async def map_installation(
    request: Request, installation_id: int, state: str, code: str | None = None
) -> RedirectResponse:
    """Map ``installation_id`` to the organization the signed ``state`` names.

    GitHub sends the administrator back here after an install or a configuration change: to the
    Setup URL, or, when the App asks for user authorization during installation, to its OAuth
    callback URL (which hands the request over). The state must verify and name this same
    administrator, GitHub must confirm the installation, and the administrator's own GitHub
    account must own the account it is on (``code`` from that redirect, else their linked one),
    before it is mapped: an installation id is a plain number anyone can put in the address.
    """
    try:
        org_id, user_id, roles = await _caller(request)
    except HTTPException as err:
        raise _refused(err.status_code, str(err.detail), installation_id) from err
    try:
        claims: dict[str, Any] = oauth_state.verify(state)
    except ValueError as err:
        raise _refused(400, "The install link expired; start again.", installation_id) from err
    if (
        claims.get("purpose") != _STATE_PURPOSE
        or claims.get("org_id") != org_id
        or claims.get("user_id") != user_id
        or not is_admin(roles)
    ):
        raise _refused(403, "This install link was not issued to you.", installation_id)
    engine = _engine(request)
    login = await _installation_account(engine, installation_id)
    if engine is None or login is None:
        raise _refused(400, "GitHub does not know that installation.", installation_id)
    db_mgr = getattr(request.app.state, "db_manager", None)
    if not engine.settings.allow_unverified_installation_mapping:
        await _require_access(engine, db_mgr, org_id, user_id, installation_id, code)
    try:
        await bind_installation(db_mgr, installation_id, org_id, login, user_id)
    except ValueError as err:
        raise _refused(409, str(err), installation_id) from err
    await AuditService(db_mgr).record(
        "credential_change",
        org_id=org_id,
        actor_user_id=user_id,
        result_summary=f"mapped GitHub installation {installation_id} ({login})",
        metadata={"provider": "github_app", "installation_id": installation_id},
    )
    return RedirectResponse("/settings/org/git?installation=connected", status_code=303)


async def _require_access(
    engine: GitEngine,
    db_mgr: Any,
    org_id: str,
    user_id: str,
    installation_id: int,
    code: str | None,
) -> None:
    """Refuse unless the administrator's own GitHub account owns the installation's account."""
    token = await exchange_github_code(code) if code else None
    token = token or await linked_github_token(db_mgr, user_id, org_id)
    if not token:
        raise _refused(
            403,
            "Link your GitHub account (Settings > Git identity) so that your access to this "
            "installation can be checked, then start again.",
            installation_id,
        )
    if not await engine.user_owns_installation(token, installation_id):
        raise _refused(
            403,
            "Your GitHub account does not own that installation's account: it must be that user, "
            "or an owner of that organization (checking an owner needs the App's organization "
            "permission Members: Read-only).",
            installation_id,
        )


def _refused(status: int, reason: str, installation_id: int) -> HTTPException:
    # The reason only reaches the browser in a redirect; the operator needs it in the logs.
    logger.warning("GitHub installation %s was not mapped: %s", installation_id, reason)
    return HTTPException(status_code=status, detail=reason)


async def _installation_account(engine: GitEngine | None, installation_id: int) -> str | None:
    """The installation's account, asking again briefly: GitHub redirects the administrator
    back the moment an installation is created, before its API knows the new installation."""
    if engine is None:
        return None
    for attempt in range(INSTALLATION_LOOKUP_ATTEMPTS):
        if attempt:
            await asyncio.sleep(INSTALLATION_LOOKUP_DELAY_SECONDS)
        if login := await engine.get_installation_account(installation_id):
            return login
    return None


@router.delete("/admin/github/installations/{installation_id}", response_model=InstallationList)
async def remove_installation(installation_id: int, request: Request) -> InstallationList:
    org_id, user_id, _ = _require_admin(request)
    db_mgr = getattr(request.app.state, "db_manager", None)
    if not await unbind_installation(db_mgr, installation_id, org_id):
        raise HTTPException(status_code=404, detail="Installation not mapped to this organization")
    await AuditService(db_mgr).record(
        "credential_change",
        org_id=org_id,
        actor_user_id=user_id,
        result_summary=f"unmapped GitHub installation {installation_id}",
        metadata={"provider": "github_app", "installation_id": installation_id},
    )
    return await list_installations(request)
