"""Native backend authentication router handling OAuth 2.0 / OIDC flows, login, callback, and session lifecycle."""

import logging
import os
import secrets
import urllib.parse
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

from api.auth import oauth_state
from api.auth.context import RequestContext
from api.auth.identity import dev_identity_enabled, is_production
from api.auth.local import (
    MAX_PASSWORD_LENGTH,
    AccountLocked,
    AddressThrottle,
    LocalAccounts,
    LoginFailed,
    WeakPassword,
)
from api.auth.oidc import (
    OidcConfig,
    OidcError,
    begin_login,
    complete_login,
    email_verification_assumed,
    groups_in,
)
from api.auth.origin import public_origin, safe_return_path
from api.auth.roles import (
    ADMIN,
    MEMBER,
    OWNER,
    canonical_role,
    expand_roles,
    is_admin,
    roles_for,
    with_live_roles,
)
from api.auth.session_manager import (
    clear_session_cookie,
    create_session_token,
    extract_session_context,
    set_session_cookie,
)
from api.auth.session_versions import end_sign_ins, session_version_of
from api.auth.sign_in_admission import (
    Admission,
    IdpIdentity,
    admit,
    claim_account,
    find_person,
    is_admin_email,
    named_after,
)
from api.auth.sso_policy import (
    default_org_id,
    domain_permitted,
    github_sign_in_enabled,
    google_sign_in_enabled,
    map_org,
)
from api.auth.user_ids import ID_PREFIX, free_user_id, id_from_address
from api.db.models import MembershipModel, OrganizationModel, UserModel
from api.db.session import DatabaseSessionManager
from api.routers.github_app import is_install_state, map_installation
from api.services.audit import AuditService
from api.services.client_address import client_address
from api.services.credentials import store_user_credential
from api.services.git_credentials import expiring_token_metadata
from api.services.github_identity import primary_verified_email
from api.services.identity_groups import GroupChange, announce, identity_of, note_sign_in
from api.services.member_removal import lock_members
from api.services.memberships import (
    AccessEnded,
    InviteInvalid,
    accept_invite,
    ensure_membership,
    let_back_in,
    member_count,
    membership_row,
    organization_to_enter,
    set_by_hand,
    still_belongs,
    was_removed,
)
from api.services.provisioned_people import (
    link_record,
    record_of,
    removed_by_hand,
    restore_member,
    uses_groups,
    uses_provider,
)
from api.services.settings import load_org_config
from specifications.interfaces.git_host import GITHUB_COM, github_api_url, github_web_url

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["authentication"])

STATE_COOKIE_NAME = "majordome_oauth_state"


class DevLoginRequest(BaseModel):
    """Payload for offline or developer sign-in."""

    username: str = "developer"
    org_id: str = "default_org"
    roles: list[str] = ["admin"]


class AuthProvidersResponse(BaseModel):
    """Configured authentication providers for the frontend cockpit."""

    google: bool
    github: bool
    oidc: bool
    devLogin: bool
    local: bool = False


class LocalLoginRequest(BaseModel):
    email: str = Field(..., max_length=255)
    password: str = Field(..., max_length=MAX_PASSWORD_LENGTH)
    invitation: str = Field(
        default="",
        max_length=500,
        description="An invitation's token, accepted when the person belongs to no organization",
    )


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., max_length=MAX_PASSWORD_LENGTH)
    new_password: str = Field(..., max_length=MAX_PASSWORD_LENGTH)


class UserProfileResponse(BaseModel):
    """Authenticated user profile returned by /api/auth/me."""

    id: str
    user_id: str
    email: str
    name: str | None
    org_id: str
    roles: list[str]
    groups: list[str] = []
    must_change_password: bool = Field(
        default=False, description="Signed in with a temporary password: change it to go on"
    )


async def _sso_allowed(db_mgr: DatabaseSessionManager | None, org_id: str, email: str) -> bool:
    """Apply the deployment and per-organization sign-in domain policy."""
    org_general, _ = await load_org_config(db_mgr, org_id, "general")
    return domain_permitted(email, org_general)


async def _admit_account(
    flow: "_CallbackFlow",
    *,
    user_id: str,
    email: str,
    idp: IdpIdentity,
    company: bool = False,
    org_claim: str | None = None,
) -> Admission | None:
    """The organization a provider's account enters, when somebody here knows it. ``company``:
    the company's own provider, which vouches for its people."""
    org_id = map_org(email, org_claim)
    org_general, _ = await load_org_config(flow.db_mgr, org_id, "general")
    admission = await admit(
        flow.db_mgr,
        org_id=org_id,
        org_general=org_general,
        user_id=user_id,
        email=email,
        idp=idp,
        return_to=flow.target_redirect,
        company=company,
        assigned=bool(org_claim) or org_id != default_org_id(),
    )
    # The domain rule of the organization they enter: an invitation may lead to another.
    if admission is None or not await _sso_allowed(flow.db_mgr, admission.org_id, email):
        return None
    return admission


async def _enter(
    flow: "_CallbackFlow",
    admission: Admission,
    user_id: str,
    email: str,
    name: str,
    idp: IdpIdentity,
) -> tuple[str, list[str]]:
    """Open the organization to an admitted account; ``(user_id, roles)``."""
    if admission.claims is not None:
        await claim_account(flow.db_mgr, admission, idp)
    return await _ensure_db_user_and_org(
        flow.db_mgr,
        user_id,
        admission.org_id,
        email,
        name,
        admission.role,
        idp,
        invited=admission.invited,
    )


def dev_login_enabled() -> bool:
    """Developer login: explicit local opt-in only, never in production."""
    if is_production():
        return False
    return dev_identity_enabled() or os.getenv("MAJORDOME_DEV_LOGIN", "").strip().lower() in (
        "true",
        "1",
        "yes",
    )


def _get_origin(request: Request) -> str:
    """Determine canonical public origin (scheme + host)."""
    return public_origin(request)


def _with_query(path: str, key: str, value: str) -> str:
    """Append a query parameter to a relative redirect path, preserving existing params."""
    separator = "&" if "?" in path else "?"
    return f"{path}{separator}{urllib.parse.urlencode({key: value})}"


class SignInUnavailable(ValueError):
    """The database could not say who signs in."""

    def __init__(self) -> None:
        super().__init__("Your account could not be opened. Try again.")


async def _ensure_db_user_and_org(
    db_mgr: DatabaseSessionManager | None,
    user_id: str,
    org_id: str,
    email: str,
    name: str,
    role: str | None = None,
    idp: IdpIdentity | None = None,
    invited: bool = False,
) -> tuple[str, list[str]]:
    """Ensure the person, the organization and their membership exist; ``(user_id, roles)``.

    The role is the person's role *in this organization* (``memberships``):
    1. Direct admin configuration via INITIAL_ADMIN_EMAIL or ADMIN_EMAILS env vars.
    2. Bootstrap rule: the organization's first member is granted the admin role.
    3. The membership's stored role.
    4. Default role provided (or ``member``).

    A person who belongs to another organization and signs in to this one (SSO maps them
    here) becomes a member here too; their role elsewhere never applies here. When the
    identity provider names the person (``idp``), that key finds them even after their
    e-mail address, from which ``user_id`` is derived, changed; and when that id is somebody
    else's, the new person gets another. Someone an administrator removed from the
    organization (``AccessEnded``) comes back only ``invited``.
    """
    matches_admin_email = is_admin_email(email)

    if not db_mgr or not db_mgr.session_factory:
        if matches_admin_email:
            return user_id, roles_for(ADMIN)
        return user_id, roles_for(role or MEMBER)

    try:
        try:
            entered = await _provision_member(
                db_mgr, user_id, org_id, email, name, role, idp, invited=invited
            )
        except IntegrityError:
            # A concurrent first sign-in inserted the row between our read and our insert.
            entered = await _provision_member(
                db_mgr, user_id, org_id, email, name, role, idp, invited=invited
            )
        await announce(db_mgr, org_id, entered.changes, entered.user_id)
        return entered.user_id, roles_for(entered.role)
    except AccessEnded:
        raise
    except Exception as err:
        logger.warning("Failed ensuring user/org in database: %s", err)
        # Neither whose account ``user_id`` is nor their role was established: no session.
        raise SignInUnavailable from err


async def _person(
    session: Any, user_id: str, org_id: str, email: str, name: str, idp: IdpIdentity | None
) -> tuple[UserModel, bool]:
    """The person signing in, found (``find_person``), else created; and
    whether they were created now."""
    user = await find_person(session, user_id, email, idp)
    created = user is None
    if user is None:
        # A new person's home organization is the first one they sign in to.
        user_id = await free_user_id(session, user_id)
        user = UserModel(id=user_id, org_id=org_id, email=email, name=name, role=MEMBER)
        session.add(user)
    if idp is not None and user.idp_subject is None:
        user.idp_issuer, user.idp_subject = idp.issuer, idp.subject
    await session.flush()
    return user, created


@dataclass(frozen=True)
class _Entered:
    user_id: str
    role: str
    # What following their groups changed.
    changes: list[GroupChange]


async def _membership_held(
    session: Any, user: UserModel, org_id: str, address: str, *, created: bool, invited: bool
) -> MembershipModel | None:
    """Their membership, given back when an invitation or the identity provider lets them in
    again; ``None`` for somebody new here. ``address`` is one the sign-in proved, if any."""
    membership = await membership_row(session, user.id, org_id)
    if membership is not None:
        return membership
    former = await was_removed(session, user.id, org_id)
    if invited and former:
        await let_back_in(session, user.id, org_id)
        await set_by_hand(session, user.id, org_id)
        return None
    provisioned = None if invited else await record_of(session, org_id, user.id, address)
    if provisioned is not None and not provisioned.active:
        raise AccessEnded
    if former:
        if provisioned is None or await removed_by_hand(session, org_id, user.id):
            raise AccessEnded
        return await restore_member(session, org_id, user.id)
    if not created and user.org_id == org_id and user.role:
        # A member from before memberships: their home organization's stored role. (A person
        # created now carries the default role, which must not stand in for the bootstrap.)
        return await ensure_membership(session, user.id, org_id, user.role)
    return None


async def _meet_provider(
    session: Any, user: UserModel, org_id: str, idp: IdpIdentity, email: str, *, new: bool
) -> list[GroupChange]:
    """Tie the sign-in to what the identity provider provisioned, and apply its groups. ``new``:
    a member as of now, with the default role, whom nobody put there by hand."""
    provisioned = await record_of(session, org_id, user.id, email)
    if provisioned is not None and provisioned.user_id is None:
        await link_record(session, provisioned, user.id)
    if new and (provisioned is not None or (idp.company and await uses_groups(session, org_id))):
        (await identity_of(session, org_id, user.id)).by_groups = True
    await session.flush()
    return await note_sign_in(session, org_id, user.id, idp, admin=is_admin_email(email))


async def _provision_member(
    db_mgr: DatabaseSessionManager,
    user_id: str,
    org_id: str,
    email: str,
    name: str,
    role: str | None,
    idp: IdpIdentity | None,
    *,
    invited: bool,
) -> _Entered:
    matches_admin_email = is_admin_email(email)
    async with db_mgr.session(tenant_org_id=org_id) as session:
        org = await session.get(OrganizationModel, org_id)
        if not org:
            org = OrganizationModel(
                id=org_id,
                name=org_id.replace("_", " ").title(),
                slug=org_id.replace("_", "-").lower(),
            )
            session.add(org)
            await session.flush()

        managed = await uses_provider(session, org_id)
        if managed:
            # Held to the end: a deactivation sent meanwhile waits, then finds who came in.
            await lock_members(session, org_id)
        user, created = await _person(session, user_id, org_id, email, name, idp)
        membership = await _membership_held(
            session, user, org_id, email if idp else "", created=created, invited=invited
        )
        new = membership is None
        if membership is not None:
            if matches_admin_email and membership.role not in (ADMIN, OWNER):
                membership.role = ADMIN
                await session.flush()
        else:
            is_first_member = await member_count(session, org_id, exclude=("dev_user",)) == 0
            if canonical_role(role or "") in (ADMIN, OWNER):
                assigned_role = canonical_role(role or "")
            elif matches_admin_email or is_first_member:
                assigned_role = ADMIN
            else:
                assigned_role = canonical_role(role or MEMBER)
            membership = await ensure_membership(session, user.id, org_id, assigned_role)
        changes: list[GroupChange] = []
        if managed and idp is not None:
            by_default = new and role is None and not invited and membership.role == MEMBER
            changes = await _meet_provider(session, user, org_id, idp, email, new=by_default)
        return _Entered(user.id, membership.role, changes)


@router.get("/providers", response_model=AuthProvidersResponse)
@router.get("/configured-providers", response_model=AuthProvidersResponse)
async def get_configured_providers(request: Request) -> AuthProvidersResponse:
    """Return available SSO providers configured in environment."""
    has_oidc = bool(
        os.getenv("OIDC_ISSUER") and os.getenv("OIDC_CLIENT_ID") and os.getenv("OIDC_CLIENT_SECRET")
    )

    allow_dev = dev_login_enabled()

    return AuthProvidersResponse(
        google=google_sign_in_enabled(),
        github=github_sign_in_enabled(),
        oidc=has_oidc,
        devLogin=allow_dev,
        local=LocalAccounts(getattr(request.app.state, "db_manager", None)).available,
    )


@router.get("/me", response_model=UserProfileResponse)
async def get_current_user_profile(request: Request) -> UserProfileResponse | JSONResponse:
    """Return identity and tenancy claims of currently authenticated session."""
    ctx = getattr(request.state, "context", None)
    if not isinstance(ctx, RequestContext):
        ctx = extract_session_context(request)
        if ctx:
            ctx = await with_live_roles(
                ctx, getattr(request.app.state, "db_manager", None), changing_password=True
            )
            if not ctx:
                # A sign-in that was ended, or of nobody here (a reinstalled trial): without its
                # cookie, the next page is the sign-in page instead of an application that
                # answers nothing.
                refused = JSONResponse(
                    {"detail": "Unauthorized: Sign in again", "code": "signed_out"}, status_code=401
                )
                clear_session_cookie(refused)
                return refused

    if not ctx:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized: No active user session",
        )

    return UserProfileResponse(
        id=ctx.user_id,
        user_id=ctx.user_id,
        email=ctx.email,
        name=ctx.name or ctx.user_id,
        org_id=ctx.org_id,
        roles=ctx.roles,
        groups=ctx.groups,
        must_change_password=ctx.must_change_password,
    )


@router.post("/dev-login")
async def dev_login(req: DevLoginRequest, response: Response, request: Request) -> dict[str, Any]:
    """Offline development login setting session cookie directly."""
    if not dev_login_enabled():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Developer login is disabled",
        )

    user_id = (
        f"usr_{req.username.lower().replace(' ', '_')}"
        if not req.username.startswith("usr_")
        else req.username
    )
    # Developer login is a local-only convenience (DEV_AUTH_BYPASS / MAJORDOME_DEV_LOGIN, never
    # in production). The org stays the development org unless the explicit bypass lets a
    # developer pick one; roles are always server-assigned unless the bypass is on.
    org_id = (req.org_id or "default_org") if dev_identity_enabled() else "default_org"
    email = f"{req.username}@majordome.internal"
    name = req.username.title()

    db_mgr: DatabaseSessionManager | None = getattr(request.app.state, "db_manager", None)
    initial_role = ADMIN if dev_identity_enabled() and is_admin(expand_roles(req.roles)) else MEMBER
    try:
        user_id, assigned_roles = await _ensure_db_user_and_org(
            db_mgr, user_id, org_id, email, name, role=initial_role
        )
    except (AccessEnded, SignInUnavailable) as err:
        raise _refused_sign_in(err) from err

    token = create_session_token(
        user_id=user_id,
        org_id=org_id,
        email=email,
        name=name,
        roles=(expand_roles(req.roles) if req.roles and dev_identity_enabled() else assigned_roles),
        session_version=await session_version_of(db_mgr, user_id),
        password_sign_in=False,
    )
    set_session_cookie(response, token)

    return {
        "status": "authenticated",
        "user_id": user_id,
        "org_id": org_id,
        "token": token,
    }


def _refused_sign_in(err: Exception) -> HTTPException:
    return HTTPException(status_code=403 if isinstance(err, AccessEnded) else 503, detail=str(err))


_login_throttle = AddressThrottle()


def throttle_password_attempts(request: Request) -> str:
    """Count an attempt to prove or set a password against the caller's address, which it returns."""
    address = client_address(request)
    if not _login_throttle.hit(address):
        raise HTTPException(
            status_code=429,
            detail="Too many sign-in attempts; wait a minute.",
            headers={"Retry-After": "60"},
        )
    return address


def account_locked(locked: AccountLocked) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail="This account is temporarily locked after repeated failed attempts.",
        headers={"Retry-After": str(locked.retry_after_seconds)},
    )


GENERIC_LOGIN_FAILURE = "Incorrect e-mail or password."


@router.post("/local/login")
async def local_login(
    req: LocalLoginRequest, response: Response, request: Request
) -> dict[str, Any]:
    """Sign in with an e-mail and password (self-hosted installs without an identity provider)."""
    db_mgr: DatabaseSessionManager | None = getattr(request.app.state, "db_manager", None)
    accounts = LocalAccounts(db_mgr)
    if not accounts.available:
        raise HTTPException(status_code=403, detail="Password sign-in is not enabled")
    address = throttle_password_attempts(request)

    audit = AuditService(db_mgr)
    try:
        who = await accounts.authenticate(req.email, req.password, address)
    except AccountLocked as locked:
        await audit.record(
            "login",
            org_id=default_org_id(),
            result_summary="refused: account locked",
            metadata={"address": address, "email": req.email.strip().lower()[:255]},
        )
        raise account_locked(locked) from locked
    except LoginFailed as failed:
        await audit.record(
            "login",
            org_id=default_org_id(),
            result_summary="failed",
            metadata={"address": address, "email": req.email.strip().lower()[:255]},
        )
        raise HTTPException(status_code=401, detail=GENERIC_LOGIN_FAILURE) from failed

    try:
        org_id = await organization_to_enter(db_mgr, who.user_id, who.org_id)
        accepted = org_id is None
        if org_id is None:
            joined = await accept_invite(db_mgr, req.invitation, who.user_id, who.email)
            org_id = joined.org_id
        _, roles = await _ensure_db_user_and_org(
            db_mgr, who.user_id, org_id, who.email, who.name, who.role
        )
    except InviteInvalid as err:
        # Without one, what they need to know is that they need one.
        reason = err if req.invitation else AccessEnded()
        raise HTTPException(status_code=403, detail=str(reason)) from err
    except (AccessEnded, SignInUnavailable) as err:
        raise _refused_sign_in(err) from err
    token = create_session_token(
        user_id=who.user_id,
        org_id=org_id,
        email=who.email,
        name=who.name,
        roles=roles,
        session_version=who.session_version,
        password_sign_in=True,
    )
    set_session_cookie(response, token)
    await audit.record(
        "login",
        org_id=org_id,
        actor_user_id=who.user_id,
        result_summary="signed in with a password",
        metadata={"address": address},
    )
    return {
        "status": "authenticated",
        "user_id": who.user_id,
        "org_id": org_id,
        "must_change_password": who.must_change_password,
        "invitation_accepted": accepted,
    }


async def _signed_in_person(
    request: Request, *, changing_password: bool = False
) -> RequestContext | None:
    """Whose session cookie this is, as long as it still opens something (these routes are
    outside the authentication middleware, which would say so)."""
    ctx = extract_session_context(request)
    if ctx is None:
        return None
    db_mgr = getattr(request.app.state, "db_manager", None)
    return await with_live_roles(ctx, db_mgr, changing_password=changing_password)


@router.post("/local/password")
async def change_local_password(
    req: ChangePasswordRequest, request: Request, response: Response
) -> dict[str, str]:
    """Change the signed-in member's password (also clears an administrator-issued one). Every
    other sign-in of theirs ends; this browser stays signed in. Wrong guesses of the current
    password count, and lock the account, as at sign-in."""
    ctx = await _signed_in_person(request, changing_password=True)
    if ctx is None:
        raise HTTPException(status_code=401, detail="Sign in first")
    throttle_password_attempts(request)
    db_mgr: DatabaseSessionManager | None = getattr(request.app.state, "db_manager", None)
    try:
        version = await LocalAccounts(db_mgr).change_password(
            ctx.user_id, req.current_password, req.new_password, client_address(request)
        )
    except AccountLocked as locked:
        raise account_locked(locked) from locked
    except LoginFailed as failed:
        raise HTTPException(
            status_code=400, detail="The current password is incorrect."
        ) from failed
    except WeakPassword as weak:
        raise HTTPException(status_code=422, detail=str(weak)) from weak
    set_session_cookie(
        response,
        create_session_token(
            user_id=ctx.user_id,
            org_id=ctx.org_id,
            email=ctx.email,
            name=ctx.name,
            roles=ctx.roles,
            groups=ctx.groups,
            session_version=version,
            password_sign_in=True,
        ),
    )
    await AuditService(db_mgr).record(
        "credential_change",
        org_id=ctx.org_id,
        actor_user_id=ctx.user_id,
        result_summary="changed their password",
    )
    return {"status": "changed"}


@router.post("/logout-everywhere")
async def logout_everywhere(request: Request, response: Response) -> dict[str, str]:
    """End every sign-in of the caller, on every device, this one included. Other browsers and
    open pages are refused within 15 seconds; API tokens and runners are not sign-ins and stay."""
    ctx = await _signed_in_person(request, changing_password=True)
    if ctx is None:
        raise HTTPException(status_code=401, detail="Sign in first")
    db_mgr = getattr(request.app.state, "db_manager", None)
    await end_sign_ins(db_mgr, ctx.user_id)
    clear_session_cookie(response)
    await AuditService(db_mgr).record(
        "credential_change",
        org_id=ctx.org_id,
        actor_user_id=ctx.user_id,
        result_summary="signed out everywhere",
    )
    return {"status": "logged_out"}


@router.post("/logout")
async def logout(response: Response) -> dict[str, str]:
    """Terminate current user session by clearing the cookie."""
    clear_session_cookie(response)
    return {"status": "logged_out"}


# ============================================================================
# OAUTH PROVIDERS (GOOGLE, GITHUB, OIDC)
# ============================================================================


@router.get("/{provider}/login")
async def oauth_login(
    provider: str,
    request: Request,
    redirect_uri: str | None = Query(default=None),
    link_only: bool = Query(default=False),
) -> Response:
    """Initiate OAuth 2.0 / OIDC authorization code flow."""
    origin = _get_origin(request)
    if provider == "github" and not link_only and not github_sign_in_enabled():
        return RedirectResponse(url=f"{origin}/login?error=GithubSignInDisabled")
    state_payload = {
        "provider": provider,
        "nonce": secrets.token_urlsafe(16),
        "link_only": link_only,
        "return_to": safe_return_path(redirect_uri),
    }

    # If linking account, preserve current user identity in state
    if link_only:
        ctx = await _signed_in_person(request)
        if not ctx:
            return RedirectResponse(url=f"{origin}/login?error=SessionRequired")
        state_payload["user_id"] = ctx.user_id
        state_payload["org_id"] = ctx.org_id

    state_str = oauth_state.sign(state_payload)
    flow_secrets: dict[str, str] = {}

    callback_url = f"{origin}/api/auth/{provider}/callback"

    auth_url = ""
    if provider == "google":
        client_id = os.getenv("GOOGLE_CLIENT_ID")
        if not client_id:
            raise HTTPException(status_code=500, detail="Google OAuth is not configured")
        scope = "openid email profile"
        params = {
            "client_id": client_id,
            "redirect_uri": callback_url,
            "response_type": "code",
            "scope": scope,
            "state": state_str,
            "access_type": "offline",
            "prompt": "select_account",
        }
        allowed_domain = os.getenv("GOOGLE_ALLOWED_DOMAIN")
        if allowed_domain:
            params["hd"] = allowed_domain
        auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{urllib.parse.urlencode(params)}"

    elif provider == "github":
        client_id = os.getenv("GITHUB_CLIENT_ID")
        if not client_id:
            raise HTTPException(status_code=500, detail="GitHub OAuth is not configured")
        scope = "read:user user:email repo"
        params = {
            "client_id": client_id,
            "redirect_uri": callback_url,
            "scope": scope,
            "state": state_str,
        }
        auth_url = f"{github_web_url()}/login/oauth/authorize?{urllib.parse.urlencode(params)}"

    elif provider == "oidc":
        oidc_config = OidcConfig.from_env()
        if oidc_config is None:
            raise HTTPException(status_code=500, detail="OIDC SSO is not configured")
        try:
            authorization = await begin_login(
                oidc_config, redirect_uri=callback_url, state=state_str
            )
        except OidcError as err:
            logger.error("OIDC login could not start: %s", err)
            return RedirectResponse(url=f"{origin}/login?error=OidcUnavailable")
        auth_url = authorization.url
        flow_secrets = {"cv": authorization.code_verifier, "nonce": authorization.nonce}

    else:
        raise HTTPException(status_code=400, detail=f"Unsupported provider: {provider}")

    response = RedirectResponse(url=auth_url, status_code=status.HTTP_302_FOUND)
    is_prod = (
        os.getenv("ENVIRONMENT", "").lower() == "production"
        or os.getenv("NODE_ENV", "") == "production"
    )
    response.set_cookie(
        key=STATE_COOKIE_NAME,
        value=oauth_state.sign({"state": state_str, **flow_secrets}),
        max_age=600,
        httponly=True,
        secure=is_prod,
        samesite="lax",
    )
    return response


@dataclass(frozen=True)
class _CallbackFlow:
    """Everything a provider handler needs about one verified OAuth callback."""

    provider: str
    origin: str
    code: str
    flow: dict[str, Any]
    state_data: dict[str, Any]
    db_mgr: DatabaseSessionManager | None

    @property
    def callback_url(self) -> str:
        return f"{self.origin}/api/auth/{self.provider}/callback"

    @property
    def is_link_only(self) -> bool:
        return bool(self.state_data.get("link_only", False))

    @property
    def target_redirect(self) -> str:
        return safe_return_path(str(self.state_data.get("return_to") or ""))

    def login_error(self, code: str) -> Response:
        return RedirectResponse(f"{self.origin}/login?error={code}")

    async def signed_in(
        self, *, user_id: str, org_id: str, email: str, name: str, roles: list[str]
    ) -> Response:
        """Redirect to the requested page with a fresh session cookie."""
        session_token = create_session_token(
            user_id=user_id,
            org_id=org_id,
            email=email,
            name=name,
            roles=roles,
            session_version=await session_version_of(self.db_mgr, user_id),
            password_sign_in=False,
        )
        response = RedirectResponse(f"{self.origin}{self.target_redirect}", status_code=302)
        set_session_cookie(response, session_token)
        response.delete_cookie(STATE_COOKIE_NAME)
        return response


@router.get("/{provider}/callback")
async def oauth_callback(
    provider: str,
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    installation_id: int | None = Query(default=None),
) -> Response:
    """Handle OAuth 2.0 authorization callback, exchange token, provision user, and set session.

    A GitHub App that asks for user authorization during installation sends the administrator
    here instead of to its Setup URL: that redirect carries our signed install state and the
    installation id, and is handed to the installation mapping.
    """
    origin = _get_origin(request)
    if provider == "github" and installation_id is not None and is_install_state(state):
        return await _installation_redirect(request, origin, installation_id, str(state), code)
    failure_path = "/settings/user/git" if provider == "github" else "/login"

    if error or not code or not state:
        err_msg = error or "MissingAuthorizationCode"
        return RedirectResponse(f"{origin}{failure_path}?error={urllib.parse.quote(err_msg)}")

    try:
        flow_cookie = oauth_state.verify(request.cookies.get(STATE_COOKIE_NAME) or "")
        if flow_cookie.get("state") != state:
            raise ValueError("State does not belong to this browser")
        state_data: dict[str, Any] = oauth_state.verify(state)
    except ValueError:
        logger.warning("OAuth state verification failed")
        return RedirectResponse(f"{origin}{failure_path}?error=InvalidOAuthState")
    if state_data.get("provider") != provider:
        return RedirectResponse(f"{origin}{failure_path}?error=InvalidOAuthState")

    flow = _CallbackFlow(
        provider=provider,
        origin=origin,
        code=code,
        flow=flow_cookie,
        state_data=state_data,
        db_mgr=getattr(request.app.state, "db_manager", None),
    )
    try:
        return await _complete_provider_login(flow)
    except AccessEnded:
        return flow.login_error("AccessEnded")
    except Exception as err:
        logger.error("OAuth callback processing error: %s", err, exc_info=True)
        if flow.is_link_only:
            target_path = safe_return_path(state_data.get("return_to"), "/settings/user/git")
            return RedirectResponse(f"{origin}{_with_query(target_path, 'error', str(err))}")
        return RedirectResponse(f"{origin}/login?error={urllib.parse.quote(str(err))}")


async def _installation_redirect(
    request: Request, origin: str, installation_id: int, state: str, code: str | None
) -> Response:
    try:
        return await map_installation(request, installation_id, state, code)
    except HTTPException as err:
        detail = urllib.parse.quote(str(err.detail))
        return RedirectResponse(f"{origin}/settings/org/git?installation_error={detail}")


async def _complete_provider_login(flow: _CallbackFlow) -> Response:
    if flow.provider == "google":
        async with httpx.AsyncClient(timeout=15.0) as client:
            return await _complete_google(flow, client)
    if flow.provider == "github":
        async with httpx.AsyncClient(timeout=15.0) as client:
            return await _complete_github(flow, client)
    if flow.provider == "oidc":
        return await _complete_oidc(flow)
    return flow.login_error("UnsupportedProvider")


def _subject_in(profile: dict[str, Any]) -> str:
    """The provider's own id for the account, without which nobody can be told from another."""
    subject = str(profile.get("id") or "")
    if not subject:
        raise ValueError("The provider did not say whose account this is")
    return subject


async def _complete_google(flow: _CallbackFlow, client: httpx.AsyncClient) -> Response:
    token_res = await client.post(
        "https://oauth2.googleapis.com/token",
        data={
            "code": flow.code,
            "client_id": os.getenv("GOOGLE_CLIENT_ID"),
            "client_secret": os.getenv("GOOGLE_CLIENT_SECRET"),
            "redirect_uri": flow.callback_url,
            "grant_type": "authorization_code",
        },
    )
    if token_res.status_code != 200:
        raise ValueError(f"Google token exchange failed: {token_res.text}")
    access_token = token_res.json().get("access_token")

    user_res = await client.get(
        "https://www.googleapis.com/oauth2/v2/userinfo",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    if user_res.status_code != 200:
        raise ValueError("Failed fetching Google user profile")
    user_info = user_res.json()

    email = (user_info.get("email") or "").lower()
    if not email or user_info.get("verified_email") is not True:
        # The address decides which account and organization the person enters.
        return flow.login_error("EmailNotVerified")
    name = user_info.get("name") or email.split("@")[0]
    user_id = id_from_address(email)
    idp = IdpIdentity("https://accounts.google.com", _subject_in(user_info))
    admission = await _admit_account(flow, user_id=user_id, email=email, idp=idp)
    if admission is None:
        return flow.login_error("AccessDenied")
    user_id, roles = await _enter(flow, admission, user_id, email, name, idp)
    return await flow.signed_in(
        user_id=user_id, org_id=admission.org_id, email=email, name=name, roles=roles
    )


@dataclass(frozen=True)
class _GithubProfile:
    access_token: str
    token_data: dict[str, Any]
    subject: str
    username: str
    name: str
    avatar_url: str | None
    scopes: list[str]

    @property
    def credential_metadata(self) -> dict[str, Any]:
        return {
            "login": self.username,
            "name": self.name,
            "avatar_url": self.avatar_url,
            "scopes": self.scopes,
            "auth_type": "oauth",
            **expiring_token_metadata(self.token_data),
        }


def _github_headers(access_token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "Majordome",
    }


async def _fetch_github_profile(flow: _CallbackFlow, client: httpx.AsyncClient) -> _GithubProfile:
    token_res = await client.post(
        f"{github_web_url()}/login/oauth/access_token",
        headers={"Accept": "application/json"},
        data={
            "client_id": os.getenv("GITHUB_CLIENT_ID"),
            "client_secret": os.getenv("GITHUB_CLIENT_SECRET"),
            "code": flow.code,
            "redirect_uri": flow.callback_url,
        },
    )
    if token_res.status_code != 200:
        raise ValueError("GitHub token exchange failed")
    token_data = token_res.json()
    access_token = token_data.get("access_token")
    if not access_token:
        raise ValueError(token_data.get("error_description", "No access token"))

    user_res = await client.get(f"{github_api_url()}/user", headers=_github_headers(access_token))
    if user_res.status_code != 200:
        raise ValueError("Failed fetching GitHub user profile")
    gh_user = user_res.json()
    username = gh_user.get("login") or "github-user"
    raw_scopes = user_res.headers.get("x-oauth-scopes", "")
    return _GithubProfile(
        access_token=access_token,
        token_data=token_data,
        subject=_subject_in(gh_user),
        username=username,
        name=gh_user.get("name") or username,
        avatar_url=gh_user.get("avatar_url"),
        scopes=[scope.strip() for scope in raw_scopes.split(",") if scope.strip()],
    )


async def _complete_github(flow: _CallbackFlow, client: httpx.AsyncClient) -> Response:
    profile = await _fetch_github_profile(flow, client)
    if flow.is_link_only:
        return await _link_github_account(flow, profile)
    if not github_sign_in_enabled():
        return flow.login_error("GithubSignInDisabled")

    # Never the profile's address: it is often empty, and nothing there says it was verified.
    verified = (
        await primary_verified_email(
            client, github_api_url(), _github_headers(profile.access_token)
        )
    ).lower()
    web = github_web_url()
    # Account numbers are per instance: github.com's 12 and a company server's are two people.
    prefix = "gh" if web == GITHUB_COM else "ghe"
    subject_id = f"{ID_PREFIX}{prefix}_{profile.subject}"
    user_id = id_from_address(verified) if verified else subject_id
    idp = IdpIdentity(web, profile.subject, subject_id)
    admission = await _admit_account(flow, user_id=user_id, email=verified, idp=idp)
    if admission is None:
        return flow.login_error("AccessDenied" if verified else "EmailNotVerified")

    org_id = admission.org_id
    email = verified or f"{user_id}@majordome.internal"
    user_id, roles = await _enter(flow, admission, user_id, email, profile.name, idp)
    await store_user_credential(
        db_mgr=flow.db_mgr,
        user_id=user_id,
        org_id=org_id,
        provider="github",
        secret=profile.access_token,
        metadata=profile.credential_metadata,
    )
    return await flow.signed_in(
        user_id=user_id, org_id=org_id, email=email, name=profile.name, roles=roles
    )


async def _link_github_account(flow: _CallbackFlow, profile: _GithubProfile) -> Response:
    """An already signed-in member attaches their personal GitHub account."""
    link_user_id = flow.state_data.get("user_id")
    return_to = flow.target_redirect
    if not link_user_id:
        return RedirectResponse(
            f"{flow.origin}{_with_query(return_to, 'error', 'MissingUserIdentity')}"
        )
    org_id = str(flow.state_data.get("org_id") or "default_org")
    if not await still_belongs(flow.db_mgr, link_user_id, org_id):
        # Removed while they were at the provider: their credentials here were deleted for good.
        return flow.login_error("AccessEnded")
    await store_user_credential(
        db_mgr=flow.db_mgr,
        user_id=link_user_id,
        org_id=org_id,
        provider="github",
        secret=profile.access_token,
        metadata=profile.credential_metadata,
    )
    response = RedirectResponse(
        f"{flow.origin}{_with_query(return_to, 'status', 'linked')}", status_code=302
    )
    response.delete_cookie(STATE_COOKIE_NAME)
    return response


async def _complete_oidc(flow: _CallbackFlow) -> Response:
    oidc_config = OidcConfig.from_env()
    if oidc_config is None:
        raise ValueError("OIDC SSO is not configured")
    try:
        identity = await complete_login(
            oidc_config,
            code=flow.code,
            redirect_uri=flow.callback_url,
            code_verifier=str(flow.flow.get("cv", "")),
            nonce=str(flow.flow.get("nonce", "")),
        )
    except OidcError as err:
        logger.warning("OIDC login rejected: %s", err)
        return flow.login_error("OidcLoginFailed")
    vouched = identity.email_verified
    if vouched is None:
        vouched = email_verification_assumed()
    if not identity.email or not vouched:
        # An unverified address is not proof of mailbox ownership, and the email decides the
        # organization, an invitation and who is an administrator.
        logger.warning("OIDC login refused: the provider does not say the address is verified")
        return flow.login_error("EmailNotVerified")
    user_id, email = identity.subject, identity.email
    idp = IdpIdentity(
        oidc_config.issuer,
        user_id,
        named_after(user_id),
        company=True,
        groups=groups_in(identity.claims),
    )
    admission = await _admit_account(
        flow,
        user_id=user_id,
        email=email,
        idp=idp,
        company=True,
        org_claim=identity.claims.get("org_id"),
    )
    if admission is None:
        return flow.login_error("AccessDenied")
    user_id, roles = await _enter(flow, admission, user_id, email, identity.name, idp)
    return await flow.signed_in(
        user_id=user_id, org_id=admission.org_id, email=email, name=identity.name, roles=roles
    )
