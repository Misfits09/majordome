"""The read-only git gateway: how a sandbox with no GitHub credential clones and fetches.

The sandbox's git is configured (through a file of the sandbox user's home, outside the workspace,
written and renewed by the platform: ``services/git_gateway_config.py``) to rewrite ``https://github.com/…`` and ``git@github.com:…`` to the
gateway and to send its gateway capability with every request. The gateway checks the capability,
adds the GitHub App's read token for that repository or the member's own token, and passes git's
smart-HTTP protocol through to GitHub as a stream. A credential is added only for a repository the
session has open (``services/opened_repositories.py``) or one of its submodules; any other is
fetched anonymously, so public dependencies keep working and private ones are refused. Only ``git-upload-pack`` (clone, fetch) is
served: commits leave the sandbox through ``git_push``, which publishes from the platform.
Repositories on another forge go through ``/v1/git/<forge>/`` the same way, with the member's
credential for it.
"""

from __future__ import annotations

import base64
import logging
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx
from git_engine.engine import GitEngine

from api.auth.git_gateway_token import GitGatewayGrant
from api.db.session import DatabaseSessionManager, current_tenant_org_id
from api.services.audit import AuditService
from api.services.git_credentials import credentials_version, resolve_session_git_credentials
from api.services.git_gateway_env import ROUTE_PREFIX, gateway_url
from api.services.git_gateway_redirects import moved_path
from api.services.git_gateway_slots import GatewaySlots, UpstreamBody
from api.services.git_submodules import is_submodule
from api.services.opened_repositories import opened_repositories, remember_opened
from api.services.settings import effective_settings
from specifications.interfaces.git_host import ForgeError, github_api_url, github_web_url
from specifications.interfaces.session import SessionRecord, SessionStoreProtocol

logger = logging.getLogger(__name__)

UPLOAD_PACK = "git-upload-pack"
EXPIRED_MESSAGE = "Invalid or expired git gateway credential"

CONNECT_TIMEOUT_SECONDS = 10.0
IDLE_TIMEOUT_SECONDS = 300.0
# The negotiation a fetch sends (wants and haves) is small; a pack never travels this way.
MAX_REQUEST_BYTES = 64 * 1024 * 1024
# A credential is resolved (and checked against GitHub) once per member and repository, then
# reused until shortly before an App installation token would expire, what it came from changes
# (``credentials_version``), or the forge refuses it. That there is none is never remembered.
CREDENTIAL_CACHE_SECONDS = 50 * 60
SESSION_CONCURRENCY = 4
SUBMODULES_CACHE_SECONDS = 5 * 60
MAX_REMEMBERED = 10_000
NOT_OPENED_MESSAGE = (
    "{repository} is not open in this session, so it was fetched without credentials and was "
    "not served. Open it with clone_repository first, then retry."
)
PROCESS_CONCURRENCY = 32

_OWNER = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}"
_NAME = r"[A-Za-z0-9_.-]{1,100}"
REPOSITORY_PATH = re.compile(rf"^({_OWNER})/({_NAME}?)(?:\.git)?$")
NESTED_REPOSITORY_PATH = re.compile(rf"^({_OWNER}(?:/{_OWNER}){{0,9}})/({_NAME}?)(?:\.git)?$")
# What git sends that GitHub needs; everything else (cookies, the capability) stays here.
_FORWARDED_REQUEST_HEADERS = (
    "accept",
    "accept-encoding",
    "content-encoding",
    "content-type",
    "git-protocol",
    "user-agent",
)
# ``location`` is only ever one the gateway wrote itself: see ``_moved``.
_FORWARDED_RESPONSE_HEADERS = (
    "cache-control",
    "content-encoding",
    "content-type",
    "expires",
    "location",
)
MOVED_ELSEWHERE_MESSAGE = (
    "{repository} has moved to an address outside its server, so it was not followed."
)


class GatewayRefusal(Exception):
    """The request is refused; ``status`` and the message are returned to git."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def parse_repository_path(path: str, *, nested: bool = False) -> str:
    """``owner/name`` (``group/subgroup/name`` for GitLab) from the gateway path, or a refusal."""
    match = (NESTED_REPOSITORY_PATH if nested else REPOSITORY_PATH).match(path.strip("/"))
    if match is None or ".." in path:
        raise GatewayRefusal(404, "Not a repository path.")
    return f"{match.group(1)}/{match.group(2).removesuffix('.git')}"


@dataclass
class _CachedCredential:
    token: str
    # What it was resolved from (``credentials_version``).
    version: str
    expires_at: float


@dataclass
class GitGateway:
    """Checks a gateway request and streams it to GitHub with the right credential."""

    db_mgr: DatabaseSessionManager | None
    store: SessionStoreProtocol
    git_engine: GitEngine | None
    client: httpx.AsyncClient = field(
        default_factory=lambda: httpx.AsyncClient(
            timeout=httpx.Timeout(IDLE_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS),
            follow_redirects=False,
        )
    )
    _credentials: dict[tuple[str, str, str], _CachedCredential] = field(default_factory=dict)
    slots: GatewaySlots = field(
        default_factory=lambda: GatewaySlots(SESSION_CONCURRENCY, PROCESS_CONCURRENCY)
    )
    _gitmodules: dict[tuple[str, str, str, str], tuple[str, float]] = field(default_factory=dict)
    _audited: set[tuple[str, str]] = field(default_factory=set)

    @property
    def api_url(self) -> str:
        return self.git_engine.settings.github_api_url if self.git_engine else github_api_url()

    async def authorize(self, grant: GitGatewayGrant, *, expired: bool = False) -> SessionRecord:
        """The session the capability names must still exist in the organization it names.

        An ``expired`` capability (``GatewayCredentialExpired``) is served only while the session
        has a turn running: a process the turn started may hold a token from before its renewal.
        """
        tenant = current_tenant_org_id.set(grant.org_id)
        try:
            record = await self.store.get_session(grant.session_id, include_history=False)
        finally:
            current_tenant_org_id.reset(tenant)
        if record is None or record.tenant_org_id != grant.org_id:
            raise GatewayRefusal(403, "The session this credential belongs to is gone.")
        if expired and not record.is_processing:
            raise GatewayRefusal(401, EXPIRED_MESSAGE)
        return record

    async def credential(
        self, grant: GitGatewayGrant, repository: str, forge: str = "github"
    ) -> str | None:
        """The App's read token for ``repository``, else the member's token, else none (public).
        On another forge: the turn's credential for it (``GitCredentialBundle.forge_tokens``)."""
        key = _credential_key(grant, repository, forge)
        tenant = current_tenant_org_id.set(grant.org_id)
        try:
            # Read each time: another replica may have served the change.
            version = await credentials_version(self.db_mgr, grant.user_id, grant.org_id)
            cached = self._credentials.get(key)
            if cached and cached.version == version and cached.expires_at > time.monotonic():
                return cached.token
            self._credentials.pop(key, None)
            preferences = await effective_settings(
                self.db_mgr, grant.org_id, "user_preferences", grant.user_id
            )
            bundle = await resolve_session_git_credentials(
                user_id=grant.user_id,
                org_id=grant.org_id,
                git_engine=self.git_engine,
                db_mgr=self.db_mgr,
                user_overrides=preferences,
                repo=repository,
            )
        finally:
            current_tenant_org_id.reset(tenant)
        if forge != "github":
            token = bundle.forge_tokens.get(forge)
        else:
            token = bundle.token or bundle.user_token
        if token:
            if len(self._credentials) >= MAX_REMEMBERED:
                self._credentials.clear()
            self._credentials[key] = _CachedCredential(
                token, version, time.monotonic() + CREDENTIAL_CACHE_SECONDS
            )
        return token

    def _web_urls(self) -> dict[str, str]:
        urls = {"github": github_web_url(self.api_url)}
        if self.git_engine is not None:
            urls.update({kind: forge.web_url for kind, forge in self.git_engine.forges.items()})
        return urls

    async def _may_use_credential(
        self, grant: GitGatewayGrant, session: SessionRecord, repository: str, forge: str
    ) -> bool:
        """Whether the session has ``repository`` open, itself or as a submodule, or its
        organization does not limit git to those."""
        tenant = current_tenant_org_id.set(grant.org_id)
        try:
            settings = await effective_settings(self.db_mgr, grant.org_id, "github")
            if not settings["limit_git_to_opened_repositories"]:
                return True
            web_urls = self._web_urls()
            opened = opened_repositories(session, web_urls)
            wanted = repository.lower()
            if (forge, wanted) in opened:
                return True

            async def read(path: str, ref: str) -> str:
                return await self._read_gitmodules(grant, forge, path, ref)

            parents = [(path, refs) for (kind, path), refs in opened.items() if kind == forge]
            return await is_submodule(wanted, parents, web_urls.get(forge, ""), read)
        finally:
            current_tenant_org_id.reset(tenant)

    async def _read_gitmodules(
        self, grant: GitGatewayGrant, forge: str, repository: str, ref: str
    ) -> str:
        key = (grant.org_id, grant.user_id, f"{forge}:{repository}", ref)
        cached = self._gitmodules.get(key)
        if cached is not None and cached[1] > time.monotonic():
            return cached[0]
        token = await self.credential(grant, repository, forge)
        try:
            text = await self._fetch_gitmodules(forge, repository, ref, token)
        except (httpx.HTTPError, ForgeError) as err:
            logger.warning("Could not read the submodules of %s: %s", repository, err)
            return ""
        if len(self._gitmodules) >= MAX_REMEMBERED:
            self._gitmodules.clear()
        self._gitmodules[key] = (text, time.monotonic() + SUBMODULES_CACHE_SECONDS)
        return text

    async def _fetch_gitmodules(
        self, forge: str, repository: str, ref: str, token: str | None
    ) -> str:
        if forge != "github" and self.git_engine is not None:
            host = self.git_engine.forges[forge]
            return await host.read_file(repository, ".gitmodules", ref or "HEAD", token or "")
        headers = {"Accept": "application/vnd.github.raw+json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        response = await self.client.get(
            f"{self.api_url.rstrip('/')}/repos/{repository}/contents/.gitmodules",
            headers=headers,
            params={"ref": ref} if ref else None,
        )
        return response.text if response.status_code == 200 else ""

    async def _audit(
        self, grant: GitGatewayGrant, repository: str, forge: str, *, credential: bool
    ) -> None:
        """One audit row for each repository a session is served."""
        served = (grant.session_id, f"{forge}:{repository.lower()}")
        if served in self._audited:
            return
        if len(self._audited) >= MAX_REMEMBERED:
            self._audited.clear()
        self._audited.add(served)
        tenant = current_tenant_org_id.set(grant.org_id)
        try:
            await AuditService(self.db_mgr).record(
                "git_read",
                org_id=grant.org_id,
                actor_user_id=grant.user_id,
                session_id=grant.session_id,
                result_summary=f"sandbox git read {repository}",
                metadata={"repository": repository, "forge": forge, "credential": credential},
            )
        finally:
            current_tenant_org_id.reset(tenant)

    def upstream_url(self, repository: str, suffix: str, forge: str = "github") -> str:
        if forge != "github" and self.git_engine is not None:
            return f"{self.git_engine.forges[forge].web_url}/{repository}.git/{suffix}"
        return f"{github_web_url(self.api_url)}/{repository}.git/{suffix}"

    async def _moved(
        self,
        grant: GitGatewayGrant,
        repository: str,
        forge: str,
        url: str,
        location: str,
        suffix: str,
        allowed: bool,
    ) -> str:
        """Where to send git for a renamed repository: its new name, through the gateway. A
        session that had the old name open has the new one open too."""
        web_url = self._web_urls().get(forge, "")
        path = moved_path(url, web_url, location, suffix) if suffix == "info/refs" else None
        if path is None:
            raise GatewayRefusal(403, MOVED_ELSEWHERE_MESSAGE.format(repository=repository))
        renamed = parse_repository_path(path, nested=forge == "gitlab")
        if allowed:
            entry = renamed if forge == "github" else f"{web_url.rstrip('/')}/{renamed}"
            tenant = current_tenant_org_id.set(grant.org_id)
            try:
                opening = remember_opened(entry)
                await self.store.mutate_session(grant.session_id, grant.org_id, opening)
            finally:
                current_tenant_org_id.reset(tenant)
        kind = "" if forge == "github" else f"{forge}/"
        query = urlsplit(url).query
        address = f"{gateway_url()}{ROUTE_PREFIX}/{kind}{renamed}.git/{suffix}"
        return f"{address}?{query}" if query else address

    async def forward(
        self,
        grant: GitGatewayGrant,
        session: SessionRecord,
        repository: str,
        method: str,
        suffix: str,
        query: str,
        headers: dict[str, str],
        body: AsyncIterator[bytes] | None,
        forge: str = "github",
    ) -> tuple[httpx.Response, UpstreamBody]:
        """Send the request upstream; the response, and its body, which the caller releases."""
        allowed = await self._may_use_credential(grant, session, repository, forge)
        token = await self.credential(grant, repository, forge) if allowed else None
        upstream_headers = {
            name: value for name, value in headers.items() if name in _FORWARDED_REQUEST_HEADERS
        }
        if token:
            user, password = ("x-access-token", token)
            if forge != "github" and self.git_engine is not None:
                user, password = self.git_engine.forges[forge].git_login(token)
            basic = base64.b64encode(f"{user}:{password}".encode()).decode()
            upstream_headers["authorization"] = f"Basic {basic}"
        url = self.upstream_url(repository, suffix, forge) + (f"?{query}" if query else "")
        slot = await self.slots.acquire(grant.session_id)
        upstream = UpstreamBody(slot=slot)
        try:
            request = self.client.build_request(
                method, url, headers=upstream_headers, content=_capped(body) if body else None
            )
            response = await self.client.send(request, stream=True)
            upstream = UpstreamBody(response, slot)
            if token and response.status_code in (401, 403, 404):
                # Revoked, or no longer allowed here: the next request resolves it again.
                self._credentials.pop(_credential_key(grant, repository, forge), None)
            if response.has_redirect_location:
                await upstream.release()
                location = response.headers["location"]
                moved = await self._moved(grant, repository, forge, url, location, suffix, allowed)
                return httpx.Response(301, headers={"location": moved}), UpstreamBody()
            if not allowed and response.status_code in (401, 403, 404):
                raise GatewayRefusal(403, NOT_OPENED_MESSAGE.format(repository=repository))
            if response.status_code == 200 and suffix == "info/refs":
                await self._audit(grant, repository, forge, credential=bool(token))
        except BaseException:
            await upstream.release()
            raise
        return response, upstream


def _credential_key(grant: GitGatewayGrant, repository: str, forge: str) -> tuple[str, str, str]:
    return grant.org_id, grant.user_id, f"{forge}:{repository.lower()}"


async def _capped(body: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    received = 0
    async for chunk in body:
        received += len(chunk)
        if received > MAX_REQUEST_BYTES:
            raise GatewayRefusal(413, "The git request is too large.")
        yield chunk


def response_headers(response: httpx.Response) -> dict[str, Any]:
    return {
        name: response.headers[name]
        for name in _FORWARDED_RESPONSE_HEADERS
        if name in response.headers
    }
