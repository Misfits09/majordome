"""Service resolving and injecting Git credentials into running sandbox environments."""

import asyncio
import hashlib
import json
import logging
import os
import shlex
import time
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

import httpx
from git_engine.engine import GitEngine, pick_installation
from sqlalchemy.exc import SQLAlchemyError

from api.db.session import DatabaseSessionManager
from api.services.credentials import (
    UserCredentialData,
    decrypt_secret,
    encrypt_secret,
    get_user_credential,
    store_user_credential,
    stored_credentials,
)
from api.services.git_gateway_config import INCLUDE_SETUP, write_gateway_config
from api.services.git_signing import MemberSigning
from api.services.github_identity import (
    CommitIdentity,
    commit_identity,
    with_github_identity,
)
from api.services.github_installations import installations_for_org
from api.services.settings import effective_settings
from specifications.interfaces.git_host import (
    FORGE_KINDS,
    FORGE_LABELS,
    ForgeApiProtocol,
    github_api_url,
    github_web_url,
)
from specifications.interfaces.sandbox import SandboxDriverProtocol

logger = logging.getLogger(__name__)


@dataclass
class GitCredentialBundle:
    """Resolved Git credential bundle ready for machine injection."""

    token: str | None
    # How the platform reads GitHub for this member: "app" (the GitHub App's read-only
    # installation token), "member" (their own linked token) or "public" (no credential).
    mode: str
    author_name: str
    author_email: str
    source_details: dict[str, Any] = field(default_factory=dict)
    identity: CommitIdentity | None = None
    # The member's own write token, kept on the platform: only ``git_push`` and pull request
    # creation use it. ``token`` is the read credential the git gateway and the GitHub read tools
    # use on the platform's side; the sandbox receives neither (see ``services/git_gateway.py``).
    user_token: str | None = field(default=None, repr=False)
    # The member's GPG signing key, present when they chose to commit as themselves signed.
    signing: MemberSigning | None = None
    # Something the member should know about their git access, e.g. an expired link.
    warning: str | None = None
    # Forge kind -> the credential used on it, for the forges besides GitHub (``_forge_tokens``):
    # kept on the platform like ``user_token``.
    forge_tokens: dict[str, str] = field(default_factory=dict, repr=False)
    # Forge kind -> who that credential acts as.
    forge_actors: dict[str, str] = field(default_factory=dict)


TOKEN_CHECK_TTL_SECONDS = 300
TOKEN_CHECK_TIMEOUT_SECONDS = 5.0
EXPIRED_LINK_WARNING = (
    "Your linked GitHub token is no longer valid (it expired or was revoked), so it was not "
    "given to this sandbox. Reconnect GitHub in Settings > Git & version control."
)
# token digest -> (checked_at, verdict). Never keyed by the token itself.
_token_verdicts: dict[str, tuple[float, bool]] = {}


async def github_token_is_valid(token: str, api_url: str | None = None) -> bool:
    """Whether GitHub still accepts ``token``.

    GitHub App user tokens expire after eight hours and a personal token can be revoked, so a
    token that was fine when it was linked can be dead days later. Only a 401 from ``/user``
    counts as invalid: GitHub also answers 403 for rate limits and single sign-on, and neither
    that nor a network failure may disable a good link.
    The verdict is cached for a few minutes so a burst of turns makes one call.
    """
    digest = hashlib.sha256(token.encode()).hexdigest()
    cached = _token_verdicts.get(digest)
    now = time.monotonic()
    if cached and now - cached[0] < TOKEN_CHECK_TTL_SECONDS:
        return cached[1]
    try:
        async with httpx.AsyncClient(timeout=TOKEN_CHECK_TIMEOUT_SECONDS) as client:
            response = await client.get(
                f"{(api_url or github_api_url()).rstrip('/')}/user",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
    except httpx.HTTPError as err:
        logger.debug("Could not check the GitHub token (%s); assuming it is valid", err)
        return True
    valid = response.status_code != 401
    if len(_token_verdicts) > 256:
        _token_verdicts.clear()
    _token_verdicts[digest] = (now, valid)
    return valid


REFRESH_MARGIN_SECONDS = 120
_refresh_locks: dict[str, asyncio.Lock] = {}


def expiring_token_metadata(token_response: Mapping[str, Any]) -> dict[str, Any]:
    """What to remember about a GitHub App user token so it can be renewed.

    Such tokens live eight hours and come with a single-use refresh token. The refresh token
    is a secret, so it is stored encrypted like the access token itself.
    """
    extra: dict[str, Any] = {}
    expires_in = token_response.get("expires_in")
    if isinstance(expires_in, int | float) and expires_in > 0:
        extra["expires_at"] = int(time.time() + expires_in)
    refresh_token = token_response.get("refresh_token")
    if isinstance(refresh_token, str) and refresh_token:
        extra["refresh_token_enc"] = encrypt_secret(refresh_token)
    return extra


async def refresh_github_user_token(
    db_mgr: DatabaseSessionManager | None,
    credential: UserCredentialData,
    web_url: str | None = None,
) -> UserCredentialData:
    """Renew a linked GitHub App user token that is about to expire (or has).

    Refresh tokens are single use, so renewals for one member are serialised and the stored
    credential is re-read inside the lock: a concurrent turn that already renewed it wins.
    Returns the credential unchanged when it has nothing to renew or GitHub refuses; the
    validity check then reports the link as expired.
    """
    meta = credential.metadata
    expires_at = meta.get("expires_at")
    refresh_enc = meta.get("refresh_token_enc")
    if not refresh_enc or not isinstance(expires_at, int | float):
        return credential
    if time.time() < expires_at - REFRESH_MARGIN_SECONDS:
        return credential

    lock = _refresh_locks.setdefault(credential.user_id, asyncio.Lock())
    async with lock:
        latest = await get_user_credential(
            db_mgr, credential.user_id, "github", org_id=credential.org_id
        )
        if latest and latest.secret != credential.secret:
            return latest
        client_id, client_secret = os.getenv("GITHUB_CLIENT_ID"), os.getenv("GITHUB_CLIENT_SECRET")
        if not (client_id and client_secret):
            return credential
        try:
            async with httpx.AsyncClient(timeout=TOKEN_CHECK_TIMEOUT_SECONDS) as client:
                response = await client.post(
                    f"{(web_url or github_web_url()).rstrip('/')}/login/oauth/access_token",
                    headers={"Accept": "application/json"},
                    data={
                        "client_id": client_id,
                        "client_secret": client_secret,
                        "grant_type": "refresh_token",
                        "refresh_token": decrypt_secret(str(refresh_enc)),
                    },
                )
            payload = response.json()
        except (httpx.HTTPError, ValueError) as err:
            logger.warning("Could not renew the GitHub token of %s: %s", credential.user_id, err)
            return credential
        new_token = payload.get("access_token")
        if not isinstance(new_token, str) or not new_token:
            logger.warning(
                "GitHub refused to renew the token of %s: %s",
                credential.user_id,
                payload.get("error", "no access_token"),
            )
            return credential
        renewed_meta = {
            key: value
            for key, value in meta.items()
            if key not in ("expires_at", "refresh_token_enc")
        }
        renewed_meta.update(expiring_token_metadata(payload))
        try:
            return await store_user_credential(
                db_mgr,
                credential.user_id,
                credential.org_id,
                "github",
                new_token,
                renewed_meta,
            )
        except SQLAlchemyError as err:
            # GitHub has already retired the old token: this one still serves what is running.
            logger.error("The renewed token of %s was not saved: %s", credential.user_id, err)
            return replace(credential, secret=new_token, metadata=renewed_meta)


async def linked_github_token(
    db_mgr: DatabaseSessionManager | None, user_id: str, org_id: str
) -> str | None:
    """The member's linked GitHub token, renewed if it is about to expire."""
    credential = await get_user_credential(db_mgr, user_id, "github", org_id=org_id)
    if not (credential and credential.secret):
        return None
    return (await refresh_github_user_token(db_mgr, credential)).secret


async def exchange_github_code(code: str) -> str | None:
    """The user token for the authorization ``code`` GitHub sent back, or ``None``."""
    client_id, client_secret = os.getenv("GITHUB_CLIENT_ID"), os.getenv("GITHUB_CLIENT_SECRET")
    if not (client_id and client_secret):
        return None
    try:
        async with httpx.AsyncClient(timeout=TOKEN_CHECK_TIMEOUT_SECONDS) as client:
            response = await client.post(
                f"{github_web_url()}/login/oauth/access_token",
                headers={"Accept": "application/json"},
                data={"client_id": client_id, "client_secret": client_secret, "code": code},
            )
        token = response.json().get("access_token")
    except (httpx.HTTPError, ValueError) as err:
        logger.warning("Could not exchange the GitHub authorization code: %s", err)
        return None
    return token if isinstance(token, str) and token else None


def _allowed_repositories(raw: object) -> list[str] | None:
    """The organization's allowlist as lower-case ``owner/name`` (or legacy bare ``name``)
    entries; ``None`` means every installed repository."""
    text = str(raw or "all").strip()
    if text.lower() in ("", "all", "*"):
        return None
    return [part.strip().lower() for part in text.split(",") if part.strip()]


_warned_bare_entries: set[str] = set()


def _allows(entry: str, repository: str) -> bool:
    if "/" in entry:
        return entry == repository.lower()
    # Deprecated: a bare name matches that repository under every owner the App is installed on.
    if entry not in _warned_bare_entries:
        _warned_bare_entries.add(entry)
        logger.warning(
            "github.app_token_target_repositories entry %r has no owner and matches it under "
            "every owner; write it as owner/%s",
            entry,
            entry,
        )
    return entry == repository.rsplit("/", 1)[-1].lower()


def _target_repositories(raw: object, account_login: str | None = None) -> list[str] | None:
    """The repository names an App token of the installation on ``account_login`` is limited to.

    GitHub scopes an installation token by bare names, so the allowlist is narrowed to the
    installation's owner first: ``acme/api`` must not admit ``evil/api``. ``None`` means every
    installed repository; an empty list means none of this installation's.
    """
    allowed = _allowed_repositories(raw)
    if allowed is None:
        return None
    owner = (account_login or "").lower()
    return [
        entry.rsplit("/", 1)[-1]
        for entry in allowed
        if "/" not in entry or not owner or entry.split("/", 1)[0] == owner
    ]


def app_may_act_on(org_github: Mapping[str, Any], repository: str) -> bool:
    """Whether the organization lets its GitHub App's tokens reach ``owner/name``."""
    allowed = _allowed_repositories(org_github.get("app_token_target_repositories"))
    return allowed is None or any(_allows(entry, repository) for entry in allowed)


async def _linked_user_credential(
    db_mgr: DatabaseSessionManager | None,
    user_id: str,
    org_id: str,
    git_engine: GitEngine | None,
) -> tuple[UserCredentialData | None, str | None]:
    """The member's linked GitHub credential if GitHub still accepts it, else ``None`` and why."""
    user_cred = await get_user_credential(db_mgr, user_id, "github", org_id=org_id)
    if not (user_cred and user_cred.secret):
        return None, None
    api_url = git_engine.settings.github_api_url if git_engine else github_api_url()
    user_cred = await refresh_github_user_token(db_mgr, user_cred)
    if not await github_token_is_valid(user_cred.secret, api_url):
        # A dead token must not win over the App fallback, nor reach the sandbox.
        logger.warning("The linked GitHub token of %s is no longer valid", user_id)
        return None, EXPIRED_LINK_WARNING
    return await with_github_identity(db_mgr, user_cred, api_url), None


def read_only_permissions(requested: Mapping[str, Any]) -> dict[str, str]:
    """Every permission asked for, lowered to ``read``.

    This token goes into the sandbox, so it must not be able to write whatever the
    organization's ``app_token_permissions`` says: an administrator may add reads (``actions``,
    ``checks``, ``statuses``) for the agent to follow CI, but a ``write`` or ``admin`` there
    would silently remove the guarantee that nothing in the sandbox can push. Writing is done
    by ``git_push`` with a token minted outside the sandbox.
    """
    return {str(name): "read" for name in requested}


async def _app_read_token(
    db_mgr: DatabaseSessionManager | None,
    org_id: str,
    git_engine: GitEngine | None,
    org_github: Mapping[str, Any],
    repo: str | None,
) -> tuple[str, dict[str, Any]] | None:
    """A read-only GitHub App token that can see ``repo``, with the permissions it carries."""
    if not git_engine:
        return None
    try:
        permissions = read_only_permissions(
            org_github.get("app_token_permissions")
            or {
                "contents": "read",
                "pull_requests": "read",
                "checks": "read",
                "actions": "read",
                "statuses": "read",
                "issues": "read",
            }
        )
        installations = [
            (i.installation_id, i.account_login)
            for i in await installations_for_org(db_mgr, org_id)
        ]
        installation_id = pick_installation(installations, repo)
        account = next((login for iid, login in installations if iid == installation_id), None)
        repositories = _target_repositories(
            org_github.get("app_token_target_repositories"), account
        )
        if repositories == [] or (repo is not None and not app_may_act_on(org_github, repo)):
            return None
        token = await git_engine.get_github_access_token(
            repo=repo,
            permissions={str(k): str(v) for k, v in permissions.items()},
            repositories=repositories,
            installation_id=installation_id,
        )
        if token and (
            repo is None or await _token_reads_repo(token, repo, git_engine.settings.github_api_url)
        ):
            return token, permissions
    except Exception as ex:
        logger.debug("Failed minting GitHub App read token: %s", ex)
    return None


async def _token_reads_repo(token: str, repo: str, api_url: str) -> bool:
    """Whether the token can read ``repo``: an App installed elsewhere must not shadow the member."""
    try:
        async with httpx.AsyncClient(timeout=TOKEN_CHECK_TIMEOUT_SECONDS) as client:
            response = await client.get(
                f"{api_url.rstrip('/')}/repos/{repo}",
                headers={"Authorization": f"Bearer {token}", "User-Agent": "Majordome"},
            )
    except httpx.HTTPError:
        return True  # unknown is not a reason to drop the App token
    return response.status_code != 404


async def credentials_version(
    db_mgr: DatabaseSessionManager | None, user_id: str, org_id: str
) -> str:
    """Changes with anything ``resolve_session_git_credentials`` answers from that is stored
    here: the member's linked accounts, the organization's git settings, its App installations."""
    sources = [
        await stored_credentials(db_mgr, user_id, org_id),
        await effective_settings(db_mgr, org_id, "github"),
        sorted(
            (i.installation_id, i.account_login)
            for i in await installations_for_org(db_mgr, org_id)
        ),
    ]
    return hashlib.sha256(json.dumps(sources, default=str, sort_keys=True).encode()).hexdigest()


async def resolve_session_git_credentials(
    user_id: str,
    org_id: str,
    git_engine: GitEngine | None,
    db_mgr: DatabaseSessionManager | None = None,
    user_overrides: dict[str, Any] | None = None,
    repo: str | None = None,
) -> GitCredentialBundle:
    """The member's git credentials: GitHub (below), and one for each other forge."""
    bundle = await _github_credentials(user_id, org_id, git_engine, db_mgr, user_overrides, repo)
    tokens: dict[str, str] = {}
    actors: dict[str, str] = {}
    for kind in FORGE_KINDS:
        forge = git_engine.forges.get(kind) if git_engine is not None else None
        token, actor = await forge_access(db_mgr, forge, kind, user_id, org_id)
        if token:
            tokens[kind], actors[kind] = token, actor
    return replace(bundle, forge_tokens=tokens, forge_actors=actors)


async def forge_access(
    db_mgr: DatabaseSessionManager | None,
    forge: ForgeApiProtocol | None,
    kind: str,
    user_id: str,
    org_id: str,
) -> tuple[str, str]:
    """The token ``user_id`` acts with on a forge besides GitHub, and whose it is: their own,
    else the deployment's; ``("", "")`` without one."""
    own = await get_user_credential(db_mgr, user_id, kind, org_id=org_id)
    if own is not None and own.secret:
        return own.secret, f"@{own.metadata.get('username') or user_id}"
    if shared := deployment_forge_token(forge, org_id):
        return shared, f"the deployment's {FORGE_LABELS[kind]} token"
    return "", ""


async def author_may_develop(
    db_mgr: DatabaseSessionManager | None,
    git_engine: GitEngine | None,
    author_id: str,
    repository: str,
    kind: str,
    user_id: str,
    org_id: str,
) -> bool:
    """Whether the forge confirms that ``author_id`` may write to ``repository``,
    asked with the token a run of ``user_id`` would act with."""
    forge = git_engine.forges.get(kind) if git_engine is not None else None
    if forge is None:
        return False
    token, _ = await forge_access(db_mgr, forge, kind, user_id, org_id)
    return await forge.may_develop(repository, author_id, token)


def deployment_forge_token(forge: ForgeApiProtocol | None, org_id: str) -> str:
    """The deployment's token on ``forge`` when ``org_id`` may use it, else "".

    One token reaches every repository it was given, whichever organization asks: an instance
    with several organizations names the one it belongs to (``FORGE_TOKENS_ORG_ID``).
    """
    owner = os.getenv("FORGE_TOKENS_ORG_ID", "").strip()
    if forge is None or (owner and owner != org_id):
        return ""
    return forge.deployment_token


async def _github_credentials(
    user_id: str,
    org_id: str,
    git_engine: GitEngine | None,
    db_mgr: DatabaseSessionManager | None = None,
    user_overrides: dict[str, Any] | None = None,
    repo: str | None = None,
) -> GitCredentialBundle:
    """How the platform reads GitHub for this member, and the member's commit identity.

    Every credential here is used on the platform's side only (the git gateway, the GitHub read
    tools, publishing); the sandbox receives none.

    1. ``app``: the organization's GitHub App, read-only, when it can see the repository.
    2. ``member``: the member's linked GitHub account (OAuth token or PAT).
    3. ``public``: no credential.
    """
    overrides = user_overrides or {}
    org_github = await effective_settings(db_mgr, org_id, "github")
    user_cred, warning = await _linked_user_credential(db_mgr, user_id, org_id, git_engine)
    github_meta = user_cred.metadata if user_cred else None
    identity = commit_identity(overrides, github_meta, user_id)
    member_token = user_cred.secret if user_cred else None
    member_details = {
        "username": (github_meta or {}).get("login"),
        "auth_type": (github_meta or {}).get("auth_type", "oauth"),
        "scopes": (github_meta or {}).get("scopes", []),
    }

    app = await _app_read_token(db_mgr, org_id, git_engine, org_github, repo)
    if app is not None and git_engine is not None:
        token, permissions = app
        commits_as_bot = user_cred is None
        return GitCredentialBundle(
            token=token,
            mode="app",
            # The bot identity is the organization's setting (the deployment's GIT_BOT_NAME /
            # GIT_BOT_EMAIL are its instance default), the same one the turn's git policy uses.
            author_name=str(org_github["bot_author_name"]) if commits_as_bot else identity.name,
            author_email=str(org_github["bot_author_email"]) if commits_as_bot else identity.email,
            source_details={"auth_type": "github_app", "permissions": permissions},
            identity=None if commits_as_bot else identity,
            user_token=member_token,
            warning=warning,
        )
    if user_cred and member_token:
        return GitCredentialBundle(
            token=member_token,
            mode="member",
            author_name=identity.name,
            author_email=identity.email,
            source_details=member_details,
            identity=identity,
            user_token=member_token,
        )
    return GitCredentialBundle(
        token=None,
        mode="public",
        author_name=identity.name,
        author_email=identity.email,
        identity=identity,
        source_details={"auth_type": "none"},
        warning=warning,
    )


# Remove what earlier versions persisted on long-lived workspace volumes.
_LEGACY_CLEANUP = (
    'rm -f "$HOME/.git-credentials" /root/.git-credentials 2>/dev/null; '
    "sed -i '/^export GITHUB_TOKEN=/d;/^export GH_TOKEN=/d' \"$HOME/.bashrc\" 2>/dev/null; "
    "sed -i '/^GITHUB_TOKEN=/d;/^GH_TOKEN=/d' /etc/environment 2>/dev/null; "
    "git config --global --unset-all url.https://github.com/.insteadof 2>/dev/null; "
    # Earlier versions installed a helper reading GITHUB_TOKEN; the sandbox holds no token now.
    "git config --global --unset-all credential.helper 2>/dev/null; true"
)


# Earlier versions refused a raw ``git push`` with a global ``core.hooksPath``. Git then ignored
# every hook of a repository, and ``pre-commit install`` refuses to run while it is set. The git
# gateway refuses the push itself, and says what to do. Only the platform's own value is removed.
_LEGACY_PUSH_GUARD_CLEANUP = (
    "git config --global --unset-all core.hooksPath '/[.]majordome/hooks$'; "
    'rm -rf "$HOME/.majordome/hooks"; true'
)


# Earlier versions put the member's signing key in a memory-backed keyring in the sandbox for
# the length of a turn. Signing now happens on the platform at publication; this removes what a
# sandbox started by such a version may still hold.
_LEGACY_SIGNING_HOME = "/dev/shm/majordome-gnupg"
_LEGACY_SIGNING_CLEANUP = (
    f"rm -rf {_LEGACY_SIGNING_HOME}; git config --global --unset-all user.signingkey; "
    "git config --global --unset-all commit.gpgsign; "
    "git config --global --unset-all gpg.program; true"
)


async def inject_git_credentials_into_sandbox(
    driver: SandboxDriverProtocol | None,
    session_id: str,
    bundle: GitCredentialBundle,
    *,
    org_id: str,
    user_id: str,
    api_url: str,
) -> None:
    """Configure git in ``session_id``'s sandbox: the committer identity and the git gateway.

    The sandbox receives no GitHub credential. Its git reaches GitHub through the gateway, which
    adds the credential on the platform; the sandbox only holds a session-scoped, read-only
    gateway capability, in a configuration file of its home (``services/git_gateway_config.py``)
    that the platform renews before the capability's hour is out. Called at every turn start.
    """
    if not driver:
        return

    try:
        driver.set_session_env(session_id, {"GIT_TERMINAL_PROMPT": "0"})
        setup = " && ".join(
            [
                f"git config --global user.name {shlex.quote(bundle.author_name)}",
                f"git config --global user.email {shlex.quote(bundle.author_email)}",
                "git config --global init.defaultBranch main",
                INCLUDE_SETUP,
            ]
        )
        result = await driver.exec_command(
            session_id,
            f"{setup}; {_LEGACY_CLEANUP}; {_LEGACY_SIGNING_CLEANUP}; {_LEGACY_PUSH_GUARD_CLEANUP}",
        )
        if result.exit_code != 0:
            logger.warning(
                "Git sandbox setup failed (exit %d): %s", result.exit_code, result.stderr
            )
        else:
            logger.info("Configured git for session %s (mode=%s)", session_id, bundle.mode)
        await write_gateway_config(
            driver, session_id, org_id=org_id, user_id=user_id, api_url=api_url
        )
    except Exception as err:
        logger.warning("Exception configuring git for session %s: %s", session_id, err)
