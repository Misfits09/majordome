"""The read-only git gateway sandboxes clone and fetch through (see ``services/git_gateway.py``).

Not part of the public API: git in a sandbox is its only client, and it authenticates with the
session's gateway capability rather than a user session.
"""

from __future__ import annotations

import anyio
from fastapi import APIRouter, Request, Response
from fastapi.responses import PlainTextResponse, StreamingResponse
from starlette.types import Receive, Scope, Send

from api.auth import git_gateway_token
from api.services.git_gateway import (
    EXPIRED_MESSAGE,
    UPLOAD_PACK,
    GatewayRefusal,
    GitGateway,
    parse_repository_path,
    response_headers,
)
from api.services.git_gateway_env import CAPABILITY_HEADER, ROUTE_PREFIX
from api.services.git_gateway_slots import UpstreamBody
from specifications.interfaces.git_host import FORGE_KINDS

router = APIRouter(prefix=ROUTE_PREFIX, include_in_schema=False)

_PUSH_REFUSED = (
    "Pushing is not available from the sandbox. Commit, then call the git_push tool "
    "(or git_open_pr): it publishes with the organization's policy."
)


# A tool that sees git fail can tell an expired capability from a missing branch by this header.
_ERROR_HEADER_EXPIRED = {"X-Majordome-Git-Error": "capability_expired"}


def _gateway(request: Request) -> GitGateway:
    gateway: GitGateway = request.app.state.git_gateway
    return gateway


class _PackResponse(StreamingResponse):
    """Gives the gateway's slot back even when the client left before the first byte."""

    def __init__(self, body: UpstreamBody, status_code: int, headers: dict[str, str]) -> None:
        super().__init__(body, status_code=status_code, headers=headers)
        self._body = body

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self._body.release()


async def _proxy(
    request: Request, repository_path: str, suffix: str, forge: str = "github"
) -> Response:
    expired = False
    try:
        grant = git_gateway_token.verify(request.headers.get(CAPABILITY_HEADER, ""))
    except git_gateway_token.GatewayCredentialExpired as err:
        grant, expired = err.grant, True
    except ValueError as err:
        return PlainTextResponse(str(err), status_code=401, headers=_ERROR_HEADER_EXPIRED)
    try:
        repository = parse_repository_path(repository_path, nested=forge == "gitlab")
        gateway = _gateway(request)
        session = await gateway.authorize(grant, expired=expired)
        headers = {name.lower(): value for name, value in request.headers.items()}
        body = request.stream() if request.method == "POST" else None
        upstream, stream = await gateway.forward(
            grant,
            session,
            repository,
            request.method,
            suffix,
            request.url.query,
            headers,
            body,
            forge,
        )
    except GatewayRefusal as refusal:
        refusal_headers = _ERROR_HEADER_EXPIRED if str(refusal) == EXPIRED_MESSAGE else None
        return PlainTextResponse(str(refusal), status_code=refusal.status, headers=refusal_headers)
    return _PackResponse(
        stream, status_code=upstream.status_code, headers=response_headers(upstream)
    )


def _serve_forge(forge: str) -> None:
    """The gateway's routes for the repositories of one forge besides GitHub."""

    async def advertise(repository_path: str, request: Request) -> Response:
        if request.query_params.get("service") != UPLOAD_PACK:
            return PlainTextResponse(_PUSH_REFUSED, status_code=403)
        return await _proxy(request, repository_path, "info/refs", forge)

    async def upload(repository_path: str, request: Request) -> Response:
        return await _proxy(request, repository_path, UPLOAD_PACK, forge)

    async def receive(repository_path: str) -> Response:
        return PlainTextResponse(_PUSH_REFUSED, status_code=403)

    base = f"/{forge}/{{repository_path:path}}"
    router.add_api_route(f"{base}/info/refs", advertise, methods=["GET"])
    router.add_api_route(f"{base}/git-upload-pack", upload, methods=["POST"])
    router.add_api_route(f"{base}/git-receive-pack", receive, methods=["POST"])


# Before the generic routes, which would take ``gitlab/<group>/<name>`` as a GitHub owner.
for _kind in FORGE_KINDS:
    _serve_forge(_kind)


@router.get("/{repository_path:path}/info/refs")
async def advertise_refs(repository_path: str, request: Request) -> Response:
    if request.query_params.get("service") != UPLOAD_PACK:
        return PlainTextResponse(_PUSH_REFUSED, status_code=403)
    return await _proxy(request, repository_path, "info/refs")


@router.post("/{repository_path:path}/git-upload-pack")
async def upload_pack(repository_path: str, request: Request) -> Response:
    return await _proxy(request, repository_path, UPLOAD_PACK)


@router.post("/{repository_path:path}/git-receive-pack")
async def receive_pack(repository_path: str) -> Response:
    return PlainTextResponse(_PUSH_REFUSED, status_code=403)
