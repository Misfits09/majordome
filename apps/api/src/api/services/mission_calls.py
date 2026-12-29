"""Who may call a mission's trigger, and whether a call was already taken.

A called trigger (``CALLED_SOURCES``) has one ``TriggerAccess``: how the caller proves itself and,
in any mode, the address ranges it must come from. Every check fails closed. The run never gains
the caller's rights: a member who calls is only recorded as who asked for it.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets as token_source
import time
from dataclasses import dataclass
from typing import Any

from config_engine.crypto import CredentialCipher
from fastapi import HTTPException, Request

from api.auth.api_tokens import GUEST_ROLE, ApiTokens, is_api_token
from api.auth.context import RequestContext
from api.auth.identity import resolve_token_identity
from api.auth.roles import can_write, with_live_roles
from api.services.client_address import client_ip, in_ranges, parse_network
from api.services.mission_delayed import DelayedRunStore
from api.services.mission_records import RunStore
from api.services.outbound_webhooks import sign
from api.services.teams import teams_of
from api.services.trigger_intake import (
    DELIVERY_RETENTION_SECONDS,
    claim_delivery,
    settle_delivery,
)
from specifications.interfaces.automation import (
    CALLED_SOURCES,
    AccessMode,
    Mission,
    TriggerAccess,
)

# A signed call older (or newer) than this is refused: a captured one cannot be replayed later.
SIGNATURE_TOLERANCE_SECONDS = 300
MAX_IDEMPOTENCY_KEY_CHARS = 255

# The secret each access mode keeps with the mission, by its name in ``secrets``: the signing
# secret is needed in clear to verify a call (sealed), the one in the address is only compared.
SIGNING_SECRET = "inbound"
URL_SECRET = "inbound_url"
SECRET_OF_MODE: dict[AccessMode, str] = {"signature": SIGNING_SECRET, "url_secret": URL_SECRET}

_cipher = CredentialCipher()


@dataclass(frozen=True)
class Call:
    """What a caller presented, read from the request once."""

    body: bytes = b""
    url_secret: str = ""
    timestamp: str = ""
    signature: str = ""
    idempotency_key: str = ""


@dataclass(frozen=True)
class Caller:
    """An accepted caller; ``user_id`` only when it proved to be a member."""

    actor: str
    user_id: str = ""


def new_secret(which: str) -> tuple[str, str]:
    """A new secret: (as stored, as shown once)."""
    if which == URL_SECRET:
        plain = f"rcu_{token_source.token_urlsafe(32)}"
        return _hash(plain), plain
    plain = f"rcm_{token_source.token_urlsafe(32)}"
    return _cipher.encrypt(plain), plain


def _hash(secret: str) -> str:
    # 256 random bits: a fast hash is enough, as for API tokens.
    return hashlib.sha256(secret.encode()).hexdigest()


def access_of(mission: Mission, source: str) -> TriggerAccess | None:
    """The policy of the mission's ``source`` trigger, ``None`` when it has none (triggers of one
    source share theirs, which saving a mission checks)."""
    if source not in CALLED_SOURCES:
        return None
    return next((t.access for t in mission.triggers if t.source == source), None)


async def authorise(
    request: Request, mission: Mission, access: TriggerAccess, stored: dict[str, str], call: Call
) -> Caller:
    """The caller, or the HTTP refusal."""
    _check_address(request, access)
    if access.mode == "member":
        member = await _member(request, mission, access)
        return Caller(actor=member.user_id, user_id=member.user_id)
    if access.mode == "url_secret":
        kept = stored.get(URL_SECRET, "")
        if not kept or not hmac.compare_digest(kept, _hash(call.url_secret)):
            raise HTTPException(status_code=401, detail="Invalid webhook address")
        return Caller(actor="webhook")
    sealed = stored.get(SIGNING_SECRET, "")
    if not sealed or not _signed(_cipher.decrypt(sealed), call):
        raise HTTPException(status_code=401, detail="Invalid or expired signature")
    return Caller(actor="webhook")


def _check_address(request: Request, access: TriggerAccess) -> None:
    if not access.ip_ranges:
        return
    address = client_ip(request)
    if address is None:
        raise HTTPException(status_code=403, detail="The caller's address cannot be told.")
    if not in_ranges(address, map(parse_network, access.ip_ranges)):
        raise HTTPException(status_code=403, detail=f"Calls from {address} are not allowed.")


async def _member(request: Request, mission: Mission, access: TriggerAccess) -> RequestContext:
    """The member behind the call's bearer token, when the policy lets them call.

    Only a bearer token counts: a browser sends its session cookie with any page's request, so
    accepting one would let any site a member visits start runs."""
    header = request.headers.get("authorization", "")
    raw = header[7:].strip() if header.startswith("Bearer ") else ""
    db_mgr = getattr(request.app.state, "db_manager", None)
    if is_api_token(raw):
        caller = await ApiTokens(db_mgr).authenticate(raw)
    else:
        caller = resolve_token_identity(raw)
    if caller is not None:
        caller = await with_live_roles(caller, db_mgr)
    if caller is None or caller.org_id != mission.org_id:
        raise HTTPException(
            status_code=401,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if GUEST_ROLE in caller.roles or not can_write(caller.roles):
        raise HTTPException(status_code=403, detail="Your role may not start this mission.")
    if not (access.users or access.teams) or caller.user_id in access.users:
        return caller
    if set(access.teams) & set(await teams_of(db_mgr, mission.org_id, caller.user_id)):
        return caller
    raise HTTPException(status_code=403, detail="You are not allowed to start this mission.")


def _signed(secret: str, call: Call) -> bool:
    try:
        moment = int(call.timestamp)
    except ValueError:
        return False
    if abs(time.time() - moment) > SIGNATURE_TOLERANCE_SECONDS:
        return False
    return hmac.compare_digest(sign(secret, moment, call.body), call.signature)


@dataclass(frozen=True)
class Claim:
    """Whether a call was not taken yet, and the run it is (or was) for."""

    first: bool
    run_id: str = ""
    # A call taken before, sent again and signed again by whoever holds the secret (a copy of the
    # first one cannot be): it may be given what the first one was.
    again: bool = False
    # What the call is recognised by, held until ``settle_claim``.
    marks: tuple[str, ...] = ()


def _run_named_by(mark: str) -> str:
    return f"run_{mark.rsplit(':', 1)[1][:24]}" if mark else ""


async def _started_for(db_mgr: Any, org_id: str, run_id: str, member: str) -> bool:
    """Whether ``run_id`` waits, or started within a day, for this member's call."""
    waiting = await DelayedRunStore(db_mgr).get(org_id, run_id)
    if waiting is not None:
        return waiting.event.caller_user_id == member
    found = await RunStore(db_mgr).get(org_id, run_id)
    since = time.time() - DELIVERY_RETENTION_SECONDS
    return found is not None and found[0].caller_user_id == member and found[0].started_at > since


async def claim(
    db_mgr: Any, mission: Mission, access: TriggerAccess, call: Call, caller: Caller
) -> Claim:
    """Take the call: an accepted one, retried or replayed, starts one run. The claim holds once
    ``settle_claim`` says that its run started, or is kept.

    The run's id follows from what makes the call the same one, so a retry is told the run the
    first call started. A signature is claimed even beside an ``Idempotency-Key``: the key is not
    signed, so a captured call could be sent again under another one. A member's key is theirs:
    another member who picks the same one makes another call."""
    if len(call.idempotency_key) > MAX_IDEMPOTENCY_KEY_CHARS:
        raise HTTPException(
            status_code=422,
            detail=f"Idempotency-Key is limited to {MAX_IDEMPOTENCY_KEY_CHARS} characters.",
        )

    def mark(what: str) -> str:
        digest = hashlib.sha256(f"{mission.id}:{what}".encode()).hexdigest()
        return f"{mission.id}:{digest}"

    async def take(one: str) -> bool:
        return not one or await claim_delivery(
            db_mgr, mission.org_id, "webhook", one, starting=True
        )

    key = mark(f"key:{call.idempotency_key}") if call.idempotency_key else ""
    if key and caller.user_id:
        # Up to 0.19 a key was not its member's: a call taken then and retried now is known by its run.
        if await _started_for(db_mgr, mission.org_id, _run_named_by(key), caller.user_id):
            return Claim(first=False, run_id=_run_named_by(key), again=True)
        key = mark(f"key of {caller.user_id}:{call.idempotency_key}")
    signature = mark(f"sig:{call.signature}") if access.mode == "signature" else ""
    run_id = _run_named_by(key or signature)
    new_signature = await take(signature)
    if not await take(key):
        if new_signature:
            await settle_claim(db_mgr, mission, Claim(False, marks=(signature,)), True)
        return Claim(first=False, run_id=run_id, again=new_signature)
    if not new_signature:
        # Taken under another key: this one names a run that was never started.
        await settle_claim(db_mgr, mission, Claim(False, marks=(key,)), False)
        return Claim(first=False, run_id="" if key else run_id)
    return Claim(first=True, run_id=run_id, marks=tuple(m for m in (key, signature) if m))


async def settle_claim(db_mgr: Any, mission: Mission, taken: Claim, started: bool) -> None:
    """Hold the call as taken, or give it back: the same call, sent again, then starts its run."""
    for one in taken.marks:
        await settle_delivery(db_mgr, mission.org_id, "webhook", one, started)
