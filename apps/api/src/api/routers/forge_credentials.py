"""A member's token on a forge besides GitHub: cloning (through the git gateway), publishing and
the ``forge_*`` tools use it there. It is stored sealed, and checked with the forge first."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from git_engine.engine import GitEngine
from pydantic import BaseModel, Field

from api.auth.access import _get_request_identity
from api.auth.roles import require_writer
from api.services.credentials import (
    delete_user_credential,
    get_user_credential,
    store_user_credential,
)
from specifications.interfaces.git_host import (
    FORGE_KINDS,
    FORGE_LABELS,
    ForgeApiProtocol,
    ForgeError,
)

router = APIRouter(prefix="/v1", tags=["Git forges"])


class ForgeTokenRequest(BaseModel):
    token: str = Field(..., min_length=8, max_length=500)
    email: str = Field(
        "",
        max_length=254,
        description="Bitbucket only: the Atlassian account's e-mail, which its API tokens need.",
    )


class ForgeCredentialStatus(BaseModel):
    linked: bool
    username: str = ""
    # The forge's address in this deployment (``GITLAB_URL``, ...).
    url: str


def _forge(request: Request, kind: str) -> ForgeApiProtocol:
    engine = getattr(request.app.state, "git_engine", None) or GitEngine()
    forge: ForgeApiProtocol = engine.forges[kind]
    return forge


async def _status(kind: str, request: Request) -> ForgeCredentialStatus:
    org_id, user_id, _ = _get_request_identity(request)
    credential = await get_user_credential(
        getattr(request.app.state, "db_manager", None), user_id, kind, org_id=org_id
    )
    return ForgeCredentialStatus(
        linked=credential is not None,
        username=str((credential.metadata if credential else {}).get("username") or ""),
        url=_forge(request, kind).web_url,
    )


def _credential_of(kind: str, body: ForgeTokenRequest) -> str:
    token = body.token.strip()
    if kind != "bitbucket":
        return token
    if "@" not in body.email or ":" in body.email:
        raise HTTPException(
            status_code=422,
            detail="A Bitbucket API token needs the e-mail of its Atlassian account",
        )
    return f"{body.email.strip()}:{token}"


async def _save(kind: str, body: ForgeTokenRequest, request: Request) -> ForgeCredentialStatus:
    org_id, user_id, roles = _get_request_identity(request)
    require_writer(roles, "link credentials")
    forge, token = _forge(request, kind), _credential_of(kind, body)
    try:
        username = await forge.whoami(token)
    except ForgeError as err:
        raise HTTPException(
            status_code=422, detail=f"{FORGE_LABELS[kind]} did not accept this token: {err}"
        ) from err
    await store_user_credential(
        getattr(request.app.state, "db_manager", None),
        user_id,
        org_id,
        kind,
        token,
        {"username": username},
    )
    return ForgeCredentialStatus(linked=True, username=username, url=forge.web_url)


async def _remove(kind: str, request: Request) -> None:
    org_id, user_id, roles = _get_request_identity(request)
    require_writer(roles, "delete credentials")
    await delete_user_credential(
        getattr(request.app.state, "db_manager", None), user_id, kind, org_id=org_id
    )


def _serve(kind: str) -> None:
    """One forge's routes, by name: ``{kind}`` would also take ``/user/credentials/github``."""
    label = FORGE_LABELS[kind]

    async def status(request: Request) -> ForgeCredentialStatus:
        return await _status(kind, request)

    async def save(body: ForgeTokenRequest, request: Request) -> ForgeCredentialStatus:
        return await _save(kind, body, request)

    async def remove(request: Request) -> None:
        await _remove(kind, request)

    path = f"/user/credentials/{kind}"
    router.add_api_route(
        path,
        status,
        methods=["GET"],
        response_model=ForgeCredentialStatus,
        summary=f"{label} token status",
        description=f"Whether the caller added a {label} token, and as whom.",
    )
    router.add_api_route(
        path,
        save,
        methods=["PUT"],
        response_model=ForgeCredentialStatus,
        summary=f"Save a {label} token",
        description=f"Check an access token with {label}, then keep it sealed.",
    )
    router.add_api_route(
        path,
        remove,
        methods=["DELETE"],
        status_code=204,
        summary=f"Remove the {label} token",
        description=f"Forget the caller's {label} token.",
    )


for _kind in FORGE_KINDS:
    _serve(_kind)
