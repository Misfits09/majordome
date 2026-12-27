"""External harnesses: what the organization allows, members' subscriptions and runners.

* ``GET /v1/harness``: the harnesses, their models and the organization's rules (the agent
  editor and the Keys page read it).
* ``/v1/harness/subscriptions``: a member's own Claude subscription (``claude setup-token``),
  connected only with the responsibility notice accepted. The token is sealed like any key and
  shown as a fingerprint; only its owner's turns use it.
* ``/v1/harness/runners``: a member's runners, each with a token shown once.
* ``/v1/runners/connect``: the runner's WebSocket, authenticated by its token in the first
  message; ``/v1/runners/package``: the runner package matching this server.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

import anyio
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from api.auth.access import _get_request_identity
from api.auth.origin import public_origin
from api.auth.roles import require_writer
from api.routers.credentials import credential_store
from api.services.audit import AuditService
from api.services.harness.admission import harness_setup_problem
from api.services.harness.catalogue import catalogue_for
from api.services.harness.credentials import (
    SUBSCRIPTION_KIND,
    HarnessCredentials,
    member_subscription,
    terms_accepted,
)
from api.services.harness.runner_hub import RUNNER_HUB, RunnerConnection
from api.services.harness.runners import (
    RunnerInfo,
    authenticate,
    create_runner,
    is_removed,
    isolation_problem,
    member_runners,
    record_presence,
    revoke_runner,
)
from api.services.harness.terms import TERMS_TEXT, TERMS_VERSION
from api.services.model_credentials import NewCredential, StoredCredential
from api.services.settings import effective_settings
from specifications.interfaces.harness import (
    HARNESS_KINDS,
    HARNESS_LIMITS,
    HARNESS_MISSING_TOOLS,
    HARNESS_PROVIDERS,
    HARNESS_TITLES,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1", tags=["External harnesses"])

HELLO_TIMEOUT_SECONDS = 15.0
PRESENCE_EVERY_SECONDS = 30.0
REMOVAL_CHECK_SECONDS = 15.0
# How many of its sessions a runner may ask about at once.
MAX_HELD_SESSIONS = 500
REFUSED_RUNNER = (
    "The platform refused this runner's token: it is wrong, or the runner was removed. "
    "Add a runner again in Settings > Subscriptions & runners."
)
RUNNER_PACKAGE_DIR_ENV = "MAJORDOME_RUNNER_PACKAGE_DIR"
# What a runner says of itself once its file writes cannot leave the session's folder.
CONFINED_WRITES = "confined_writes"


class HarnessModelView(BaseModel):
    id: str
    aliases: list[str]
    title: str
    small: bool


class HarnessKindView(BaseModel):
    kind: str
    title: str
    provider: str
    enabled: bool = Field(description="Whether agents may run through it in this organization")
    problem: str | None = Field(default=None, description="Why it cannot run, when it cannot")
    models: list[HarnessModelView]
    limits: list[str] = Field(description="What an agent gives up when it runs through this CLI")


class HarnessOverview(BaseModel):
    kinds: list[HarnessKindView]
    hosts: list[str] = Field(description="Where harness CLIs may run: sandbox, runner")
    subscriptions_allowed: bool
    subscriptions_in_sandboxes: bool
    org_keys: bool
    terms_version: str
    terms_text: str
    missing_tools: list[str] = Field(
        description="Platform tools no external harness offers and its CLI has no equivalent of"
    )


class SubscriptionRefusal(BaseModel):
    error: str = Field(description="What the provider answered")
    at: int = Field(description="When it first refused the token (Unix seconds)")


class SubscriptionView(BaseModel):
    id: str
    provider: str
    label: str
    fingerprint: str = Field(description="A preview of the token, never the token")
    created_at: int
    terms_accepted: bool = Field(description="Whether the current notice is accepted")
    quota: dict[str, Any] | None = Field(default=None, description="What the plan had left")
    refused: SubscriptionRefusal | None = Field(
        default=None,
        description="Set once the provider refused the token on a turn: runs it pays for fail "
        "until a new token is connected",
    )


class ConnectSubscriptionRequest(BaseModel):
    provider: Literal["anthropic"] = Field(
        default="anthropic", description="Claude (the token from `claude setup-token`)"
    )
    token: str = Field(..., min_length=20, max_length=4000, description="The long-lived token")
    label: str = Field(default="", max_length=255)
    accept_terms: bool = Field(
        default=False, description="The member accepts the responsibility notice"
    )


class RunnerView(BaseModel):
    id: str
    name: str
    version: str
    isolation: str
    online: bool
    capabilities: dict[str, Any]
    last_seen_at: int
    created_at: int
    update_command: str | None = Field(
        default=None,
        description="Set for a runner installed before its file writes were confined to the "
        "session's folder: the command that updates it, to run on its machine",
    )
    quota: dict[str, Any] = Field(
        default_factory=dict,
        description="The latest plan usage its CLI reported, per harness kind (with as_of)",
    )


class PlanUsageView(BaseModel):
    kind: str = Field(description="claude_code or codex")
    title: str
    source: Literal["subscription", "runner"] = Field(
        description="Where it was kept: the connected subscription, or the runner that ran it"
    )
    name: str = Field(description="The subscription's label or the runner's name")
    quota: dict[str, Any] = Field(
        description="windows (utilization %, resets_at, status), plan, and as_of: when the "
        "CLI last reported it"
    )


class CreateRunnerRequest(BaseModel):
    name: str = Field(default="My runner", min_length=1, max_length=100)


class RunnerCreated(BaseModel):
    runner: RunnerView
    token: str = Field(description="Shown once: the runner authenticates with it")
    install_command: str
    connect_command: str


async def _runner_package(request: Request) -> str:
    """What a member installs to get the runner matching this deployment."""
    wheel = await anyio.to_thread.run_sync(_bundled_wheel)
    if wheel is None:
        return "majordome-runner"
    return f"{public_origin(request).rstrip('/')}/v1/runners/package/{wheel.name}"


def _runner_view(runner: RunnerInfo, package: str) -> RunnerView:
    # A runner says who it is when it connects; one that never did has nothing to update.
    outdated = bool(runner.version) and not runner.capabilities.get(CONFINED_WRITES)
    return RunnerView(
        id=runner.id,
        name=runner.name,
        version=runner.version,
        isolation=runner.isolation,
        online=runner.online,
        capabilities=runner.capabilities,
        last_seen_at=runner.last_seen_at,
        created_at=runner.created_at,
        update_command=f"uv tool install --force {package}" if outdated else None,
        quota=runner.quota,
    )


def _subscription_view(item: StoredCredential) -> SubscriptionView:
    return SubscriptionView(
        id=item.id,
        provider=item.provider,
        label=item.label,
        fingerprint=item.fingerprint,
        created_at=item.created_at,
        terms_accepted=terms_accepted(item),
        quota=dict(item.quota) if item.quota else None,
        refused=_refusal(item.health),
    )


def _refusal(health: Mapping[str, Any] | None) -> SubscriptionRefusal | None:
    if not health or health.get("status") != "rejected":
        return None
    return SubscriptionRefusal(error=str(health.get("error") or ""), at=int(health.get("at") or 0))


def _db(request: Request | WebSocket) -> Any:
    return getattr(request.app.state, "db_manager", None)


async def _audit(request: Request, org_id: str, actor: str, summary: str) -> None:
    await AuditService(_db(request)).record(
        "harness.change", org_id=org_id, actor_user_id=actor, result_summary=summary
    )


@router.get("/harness", response_model=HarnessOverview)
async def harness_overview(request: Request) -> HarnessOverview:
    """The external harnesses, their models, and what this organization allows."""
    org_id, user_id, _ = _get_request_identity(request)
    settings = await effective_settings(_db(request), org_id, "harness", user_id)
    kinds = []
    for kind in HARNESS_KINDS:
        problem = await harness_setup_problem(_db(request), org_id, kind, "any")
        kinds.append(
            HarnessKindView(
                kind=kind,
                title=HARNESS_TITLES[kind],
                provider=HARNESS_PROVIDERS[kind],
                enabled=problem is None,
                problem=problem,
                models=[HarnessModelView(**m) for m in catalogue_for(kind)],  # type: ignore[arg-type]
                limits=list(HARNESS_LIMITS[kind]),
            )
        )
    return HarnessOverview(
        kinds=kinds,
        hosts=[str(h) for h in settings.get("hosts") or []],
        subscriptions_allowed=bool(settings.get("allow_subscriptions")),
        subscriptions_in_sandboxes=bool(settings.get("subscriptions_in_sandboxes")),
        org_keys=bool(settings.get("org_keys")),
        terms_version=TERMS_VERSION,
        terms_text=TERMS_TEXT,
        missing_tools=list(HARNESS_MISSING_TOOLS),
    )


@router.get("/harness/quota", response_model=list[PlanUsageView])
async def plan_usage(request: Request) -> list[PlanUsageView]:
    """The signed-in member's plan usage as their CLIs last reported it, newest first: from
    their connected subscriptions and their runners. Nothing is known before a first turn."""
    org_id, user_id, _ = _get_request_identity(request)
    found: list[PlanUsageView] = []
    items = await credential_store(request).list(org_id, owner_user_id=user_id, owner_kind="member")
    kind_of = {provider: kind for kind, provider in HARNESS_PROVIDERS.items()}
    for item in items:
        kind = kind_of.get(item.provider, "")
        if item.kind == SUBSCRIPTION_KIND and item.quota and kind:
            found.append(
                PlanUsageView(
                    kind=kind,
                    title=HARNESS_TITLES[kind],
                    source="subscription",
                    name=item.label,
                    quota=dict(item.quota),
                )
            )
    for runner in await member_runners(_db(request), org_id, user_id):
        for kind, quota in runner.quota.items():
            if kind in HARNESS_TITLES and isinstance(quota, dict):
                found.append(
                    PlanUsageView(
                        kind=kind,
                        title=HARNESS_TITLES[kind],
                        source="runner",
                        name=runner.name,
                        quota=quota,
                    )
                )
    return sorted(found, key=lambda u: int(u.quota.get("as_of") or 0), reverse=True)


@router.get("/harness/subscriptions", response_model=list[SubscriptionView])
async def list_subscriptions(request: Request) -> list[SubscriptionView]:
    """The signed-in member's own subscriptions (fingerprints and quota, never the token)."""
    org_id, user_id, _ = _get_request_identity(request)
    items = await credential_store(request).list(org_id, owner_user_id=user_id, owner_kind="member")
    return [_subscription_view(c) for c in items if c.kind == SUBSCRIPTION_KIND]


@router.post("/harness/subscriptions", response_model=SubscriptionView)
async def connect_subscription(
    body: ConnectSubscriptionRequest, request: Request
) -> SubscriptionView:
    """Connect the member's own subscription; the notice must be accepted."""
    org_id, user_id, roles = _get_request_identity(request)
    require_writer(roles, "connect a subscription")
    settings = await effective_settings(_db(request), org_id, "harness")
    if not settings.get("allow_subscriptions"):
        raise HTTPException(403, "This organization does not allow members' subscriptions.")
    if not body.accept_terms:
        raise HTTPException(422, "Accept the notice to connect a subscription.")
    store = credential_store(request)
    previous = await member_subscription(store, org_id, user_id, "claude_code")
    created = await store.create(
        org_id,
        NewCredential(
            owner_kind="member",
            owner_user_id=user_id,
            provider=body.provider,
            api_key=body.token.strip(),
            label=body.label or "Claude subscription",
            kind=SUBSCRIPTION_KIND,
            default_for_provider=False,
        ),
    )
    accepted = await HarnessCredentials(_db(request), store).accept_terms(org_id, created.id)
    if previous is not None:
        # One subscription per provider: connecting again replaces the old token.
        await store.delete(org_id, previous.id)
    await _audit(
        request,
        org_id,
        user_id,
        f"connected a {body.provider} subscription ({created.fingerprint})",
    )
    return _subscription_view(accepted or created)


async def _own_subscription(
    request: Request, org_id: str, user_id: str, item_id: str
) -> StoredCredential:
    found = await credential_store(request).get(org_id, item_id)
    if found is None or found.owner_user_id != user_id or found.kind != SUBSCRIPTION_KIND:
        raise HTTPException(404, "Subscription not found")
    return found


@router.post("/harness/subscriptions/{item_id}/accept-terms", response_model=SubscriptionView)
async def accept_subscription_terms(item_id: str, request: Request) -> SubscriptionView:
    """Accept the current responsibility notice for the member's subscription."""
    org_id, user_id, roles = _get_request_identity(request)
    require_writer(roles, "accept the notice")
    await _own_subscription(request, org_id, user_id, item_id)
    accepted = await HarnessCredentials(_db(request), credential_store(request)).accept_terms(
        org_id, item_id
    )
    if accepted is None:
        raise HTTPException(404, "Subscription not found")
    await _audit(request, org_id, user_id, f"accepted the harness notice {TERMS_VERSION}")
    return _subscription_view(accepted)


@router.delete("/harness/subscriptions/{item_id}", status_code=204)
async def disconnect_subscription(item_id: str, request: Request) -> None:
    """Remove the member's subscription; nothing uses it from now on."""
    org_id, user_id, roles = _get_request_identity(request)
    require_writer(roles, "disconnect a subscription")
    found = await _own_subscription(request, org_id, user_id, item_id)
    await credential_store(request).delete(org_id, item_id)
    await _audit(request, org_id, user_id, f"disconnected a subscription ({found.fingerprint})")


@router.get("/harness/runners", response_model=list[RunnerView])
async def list_runners(request: Request) -> list[RunnerView]:
    """The signed-in member's runners."""
    org_id, user_id, _ = _get_request_identity(request)
    package = await _runner_package(request)
    return [_runner_view(r, package) for r in await member_runners(_db(request), org_id, user_id)]


@router.post("/harness/runners", response_model=RunnerCreated)
async def add_runner(body: CreateRunnerRequest, request: Request) -> RunnerCreated:
    """A new runner for the signed-in member, with its token (shown once) and commands."""
    org_id, user_id, roles = _get_request_identity(request)
    require_writer(roles, "add a runner")
    runner, token = await create_runner(_db(request), org_id, user_id, body.name)
    base = public_origin(request).rstrip("/")
    package = await _runner_package(request)
    await _audit(request, org_id, user_id, f"added the runner {runner.name}")
    return RunnerCreated(
        runner=_runner_view(runner, package),
        token=token,
        install_command=f"uv tool install {package}",
        connect_command=f"majordome-runner connect --url {base} --token {token}",
    )


@router.delete("/harness/runners/{runner_id}", status_code=204)
async def remove_runner(runner_id: str, request: Request) -> None:
    """Revoke one of the member's runners; a connected one is disconnected."""
    org_id, user_id, roles = _get_request_identity(request)
    require_writer(roles, "remove a runner")
    if not await revoke_runner(_db(request), org_id, user_id, runner_id):
        raise HTTPException(404, "Runner not found")
    await RUNNER_HUB.remove_everywhere(runner_id, getattr(request.app.state, "event_bus", None))
    await _audit(request, org_id, user_id, f"removed the runner {runner_id}")


def _bundled_wheel() -> Path | None:
    """The runner wheel this deployment ships (built with the release), if any."""
    folder = Path(os.getenv(RUNNER_PACKAGE_DIR_ENV) or "/app/runner")
    wheels = sorted(folder.glob("majordome_runner-*.whl")) if folder.is_dir() else []
    return wheels[-1] if wheels else None


@router.get("/runners/package/{filename}", include_in_schema=False)
async def runner_package(filename: str) -> FileResponse:
    """The runner package (a wheel) matching this server; public, it holds no secret."""
    wheel = await anyio.to_thread.run_sync(_bundled_wheel)
    if wheel is None or wheel.name != filename:
        raise HTTPException(404, "The runner package is not bundled with this deployment.")
    return FileResponse(wheel, media_type="application/zip", filename=wheel.name)


@router.websocket("/runners/connect")
async def runner_socket(websocket: WebSocket) -> None:
    """A runner's connection: authenticated by the token in its first message."""
    await websocket.accept()
    db_mgr = _db(websocket)
    try:
        hello = await asyncio.wait_for(websocket.receive_json(), HELLO_TIMEOUT_SECONDS)
    except (TimeoutError, WebSocketDisconnect, ValueError):
        await websocket.close(code=4400)
        return
    runner = (
        await authenticate(db_mgr, str(hello.get("token") or ""))
        if isinstance(hello, dict)
        else None
    )
    if runner is None or hello.get("op") != "hello":
        # Said in words too: a runner from before stops on it instead of reconnecting for ever.
        await websocket.send_json({"op": "refused", "message": REFUSED_RUNNER})
        await websocket.close(code=4401)
        return
    isolation = str(hello.get("isolation") or "container")
    if problem := await isolation_problem(db_mgr, runner.org_id, isolation):
        await websocket.send_json({"op": "refused", "message": problem})
        await websocket.close(code=4403)
        return
    replica = socket.gethostname()
    # Before the welcome: a runner that has it is online.
    await record_presence(
        db_mgr,
        runner.org_id,
        runner.id,
        replica=replica,
        version=str(hello.get("version") or ""),
        capabilities=hello.get("capabilities")
        if isinstance(hello.get("capabilities"), dict)
        else {},
        isolation=isolation,
    )
    connection, generation = await _welcome(websocket, runner, hello)
    try:
        await _serve_until_removed(websocket, connection, db_mgr, replica)
    finally:
        # A newer socket of this replica may serve the runner by now: leave it alone.
        if connection.generation == generation:
            current = RUNNER_HUB.holds(connection)
            RUNNER_HUB.detach(connection, generation)
            if current:
                with contextlib.suppress(Exception):
                    await record_presence(
                        db_mgr, runner.org_id, runner.id, replica="", leaving=replica
                    )


async def _welcome(
    websocket: WebSocket, runner: RunnerInfo, hello: dict[str, Any]
) -> tuple[RunnerConnection, int]:
    """Welcome the runner: on the connection it comes back to, or on a new one."""
    asked = hello.get("resume")
    resume = asked if isinstance(asked, dict) else None
    welcome = {"op": "welcome", "runner": runner.id, "owner": f"{runner.org_id}/{runner.user_id}"}
    if resume is not None:
        held = RUNNER_HUB.resumable(runner.id, str(resume.get("link") or ""))
        if held is not None:
            await held.resume(
                websocket.send_json, {**welcome, "link": held.link_id}, resume.get("received")
            )
            return held, held.generation
    connection = RunnerConnection(
        runner.id,
        runner.org_id,
        runner.user_id,
        websocket.send_json,
        resumable=resume is not None,
    )
    # Before the hub offers it to turns, so nothing reaches the runner ahead of its welcome.
    await websocket.send_json({**welcome, "link": connection.link_id, "resumed": False})
    RUNNER_HUB.attach(connection)
    await RUNNER_HUB.announce_moved(runner.id, getattr(websocket.app.state, "event_bus", None))
    return connection, connection.generation


async def _serve_until_removed(
    websocket: WebSocket, connection: RunnerConnection, db_mgr: Any, replica: str
) -> None:
    """Serve the runner until it leaves or is removed; a removed one is hung up on at once,
    whether or not it cooperates."""
    serving = asyncio.ensure_future(_serve_runner(websocket, connection, db_mgr, replica))
    removed = asyncio.ensure_future(connection.removed.wait())
    superseded = asyncio.ensure_future(connection.superseded.wait())
    watching = asyncio.ensure_future(_watch_removal(connection, db_mgr))
    try:
        done, _ = await asyncio.wait(
            {serving, removed, superseded}, return_when=asyncio.FIRST_COMPLETED
        )
    finally:
        for task in (serving, removed, superseded, watching):
            task.cancel()
    if serving in done:
        serving.result()
    if connection.removed.is_set():
        with contextlib.suppress(Exception):
            await websocket.close(code=4401)


async def _watch_removal(connection: RunnerConnection, db_mgr: Any) -> None:
    """A removal this replica was not told of (the announcement was lost) still ends it."""
    while True:
        await asyncio.sleep(REMOVAL_CHECK_SECONDS)
        try:
            if await is_removed(db_mgr, connection.org_id, connection.runner_id):
                connection.remove()
                return
        except Exception:
            logger.warning("Could not check the runner %s", connection.runner_id, exc_info=True)


async def _serve_runner(
    websocket: WebSocket, connection: RunnerConnection, db_mgr: Any, replica: str
) -> None:
    loop = asyncio.get_running_loop()
    last_presence = loop.time()
    while True:
        try:
            message = await websocket.receive_json()
        except (WebSocketDisconnect, RuntimeError, ValueError):
            return
        if not isinstance(message, dict):
            continue
        if message.get("op") == "ping" or loop.time() - last_presence > PRESENCE_EVERY_SECONDS:
            last_presence = loop.time()
            await record_presence(db_mgr, connection.org_id, connection.runner_id, replica=replica)
            if message.get("op") == "ping":
                await connection.ping(message)
                continue
        if message.get("op") == "sessions":
            await _forget_deleted(websocket.app.state, connection, message.get("sessions"))
            continue
        await connection.receive(message)


async def _forget_deleted(state: Any, connection: RunnerConnection, held: object) -> None:
    """Tell the runner which of the sessions it keeps were deleted: only one the store says is
    gone, never one it could not read."""
    store = getattr(state, "session_store", None)
    if store is None or not isinstance(held, list):
        return
    gone: list[str] = []
    try:
        for session_id in [str(item) for item in held[:MAX_HELD_SESSIONS]]:
            record = await store.get_session(
                session_id, tenant_org_id=connection.org_id, include_history=False
            )
            if record is None:
                gone.append(session_id)
    except Exception:
        logger.warning("Could not check the runner's sessions", exc_info=True)
        return
    if gone:
        await connection.control({"op": "forget", "sessions": gone})
