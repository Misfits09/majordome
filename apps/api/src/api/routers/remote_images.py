"""Images from other sites in an answer, fetched by the platform when the reader asks.

A page that instructs the agent can have it write an image whose address holds private text; a
browser that loads it sends that text away. The cockpit therefore loads none by itself (its content
security policy forbids it) and asks for one here: on a click, or at once for the hosts the
organization trusts. A POST, so no address written in an answer can trigger it.
"""

from __future__ import annotations

from functools import partial

import httpx
from agent_core.tools.safe_http import safe_get
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from api.auth.access import _get_request_identity
from api.services.settings import effective_settings
from api.services.untrusted_content import raster_image_type, untrusted_response

router = APIRouter(prefix="/v1", tags=["Sessions & Telemetry"])

MAX_IMAGE_BYTES = 10 * 1024 * 1024


class TrustedImageHosts(BaseModel):
    hosts: list[str] = Field(
        ..., description="Host names, or *.example.com for every host under a domain"
    )


class LoadImageRequest(BaseModel):
    url: str = Field(..., max_length=4096, description="The image's http or https address")
    automatic: bool = Field(
        default=False,
        description="Nobody clicked: every host on the way, redirects included, must be trusted",
    )


async def _trusted_hosts(request: Request, org_id: str) -> list[str]:
    general = await effective_settings(
        getattr(request.app.state, "db_manager", None), org_id, "general"
    )
    hosts = [str(host).strip().lower() for host in general.get("image_hosts") or []]
    return [host for host in hosts if host]


def _is_trusted(host: str, trusted: list[str]) -> bool:
    return any(
        host.endswith(entry[1:]) if entry.startswith("*.") else host == entry for entry in trusted
    )


@router.get("/remote-images/hosts", response_model=TrustedImageHosts)
async def trusted_image_hosts(request: Request) -> TrustedImageHosts:
    """The hosts whose images show without a click (the organization's `general.image_hosts`)."""
    org_id, _, _ = _get_request_identity(request)
    return TrustedImageHosts(hosts=await _trusted_hosts(request, org_id))


@router.post(
    "/remote-images",
    response_model=None,
    responses={200: {"content": {"image/*": {}}}},
)
async def load_remote_image(body: LoadImageRequest, request: Request) -> Response:
    """Fetch an image from another site for the reader who asked for it.

    PNG, JPEG, GIF, WebP, BMP and ICO only: an SVG is a document that can run script.
    """
    org_id, _, _ = _get_request_identity(request)
    allow_host = None
    if body.automatic:
        allow_host = partial(_is_trusted, trusted=await _trusted_hosts(request, org_id))
    try:
        answer, content = await safe_get(
            body.url, max_bytes=MAX_IMAGE_BYTES + 1, allow_host=allow_host
        )
    except (ValueError, httpx.HTTPError, httpx.InvalidURL) as err:
        raise HTTPException(status_code=502, detail="The image could not be fetched") from err
    if answer.status_code != 200:
        raise HTTPException(status_code=502, detail="The image could not be fetched")
    media_type = raster_image_type(answer.headers.get("content-type", ""))
    if media_type is None:
        raise HTTPException(status_code=415, detail="That address is not an image shown here")
    if len(content) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="The image is larger than 10 MiB")
    return untrusted_response(content, media_type)
