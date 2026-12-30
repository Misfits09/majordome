"""Local (email + password) accounts for self-hosted installs without an identity provider.

Disabled unless ``LOCAL_AUTH_ENABLED`` is set. Passwords are stored as argon2id hashes only.
Online guessing is bounded two ways: an account locks for a while for the address that failed
repeatedly on it, and for every address after many failures from many of them (the counts live
in the database, so every replica agrees); a per-address throttle slows a single source spraying
many accounts. Failures never reveal whether the account
exists: an unknown e-mail still pays for a hash verification.
"""

from __future__ import annotations

import logging
import os
import secrets
import time
from collections import defaultdict, deque
from collections.abc import Sequence
from dataclasses import dataclass, replace

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.roles import invalidate_role
from api.auth.user_ids import free_user_id, id_from_address, random_user_id
from api.db.models import UserModel
from api.db.session import DatabaseSessionManager
from api.services.memberships import (
    ensure_membership,
    held_invite,
    join_by_invite,
    memberships_of,
    organization_to_enter,
    role_in,
)

logger = logging.getLogger(__name__)

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 128
# What one address may fail on one account, and what all of them may together: the second is high
# enough that knowing somebody's e-mail does not let one person keep them locked out.
MAX_FAILED_ATTEMPTS = 5
MAX_ACCOUNT_FAILED_ATTEMPTS = 50
LOCKOUT_SECONDS = 15 * 60
IP_ATTEMPTS_PER_MINUTE = 20

_hasher = PasswordHasher()
# Verified when the e-mail is unknown, so "no such user" costs the same as "wrong password".
_DUMMY_HASH = _hasher.hash("majordome-timing-equalizer")
_TRUTHY = ("true", "1", "yes")


def local_auth_enabled() -> bool:
    return os.getenv("LOCAL_AUTH_ENABLED", "").strip().lower() in _TRUTHY


def reset_across_organizations() -> bool:
    """For an installation whose organizations all have the same administrators."""
    return os.getenv("LOCAL_AUTH_RESET_ACROSS_ORGS", "").strip().lower() in _TRUTHY


class SeveralOrganizations(Exception):
    """The person's password also opens organizations this administrator has no say in."""


class LoginFailed(Exception):
    """Wrong e-mail or password (deliberately indistinguishable)."""


class AccountLocked(Exception):
    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__("Too many failed attempts")
        self.retry_after_seconds = retry_after_seconds


class WeakPassword(ValueError):
    """The password does not meet the policy; the message says why."""


class AddressInUse(ValueError):
    """An invitation's address already has an account, which only its own sign-in opens."""

    def __init__(self) -> None:
        super().__init__("This address already has an account. Sign in with it to accept.")


@dataclass(frozen=True)
class LocalIdentity:
    user_id: str
    org_id: str
    email: str
    name: str
    role: str
    must_change_password: bool
    session_version: int


def check_password_policy(password: str, email: str = "") -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise WeakPassword(f"Use at least {MIN_PASSWORD_LENGTH} characters.")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise WeakPassword(f"Use at most {MAX_PASSWORD_LENGTH} characters.")
    local_part = email.split("@", 1)[0].lower()
    if password.lower() in {email.lower(), local_part} or (
        len(local_part) >= 4 and local_part in password.lower()
    ):
        raise WeakPassword("The password must not contain your e-mail address.")
    if len(set(password)) < 5:
        raise WeakPassword("The password is too repetitive.")


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(stored_hash: str | None, password: str) -> bool:
    try:
        return _hasher.verify(stored_hash or _DUMMY_HASH, password) and stored_hash is not None
    except (VerificationError, InvalidHashError):
        return False


def generate_temporary_password() -> str:
    """A random password for an administrator to hand over; the member must change it."""
    return secrets.token_urlsafe(18)


class AddressThrottle:
    """Sliding-window attempt limiter per source address (per replica)."""

    def __init__(self, limit: int = IP_ATTEMPTS_PER_MINUTE, window_seconds: float = 60.0) -> None:
        self._limit = limit
        self._window = window_seconds
        self._attempts: dict[str, deque[float]] = defaultdict(deque)

    def hit(self, address: str, now: float | None = None) -> bool:
        """Count an attempt; ``False`` if the address is over its limit."""
        moment = now if now is not None else time.monotonic()
        attempts = self._attempts[address]
        while attempts and moment - attempts[0] > self._window:
            attempts.popleft()
        if len(attempts) >= self._limit:
            return False
        attempts.append(moment)
        if len(self._attempts) > 10_000:  # bound memory under a distributed spray
            self._attempts = defaultdict(deque, {address: attempts})
        return True


def _refusal(user: UserModel | None, password: str, address: str) -> Exception | None:
    """Why ``password`` does not open the account from ``address``, counted towards its lock-out;
    ``None``: it does."""
    now = int(time.time())
    if user is not None and (until := _locked_until(user, address)) > now:
        # Still pay for a verification so a lock is not a timing oracle.
        verify_password(user.password_hash, password)
        return AccountLocked(until - now)
    if not verify_password(user.password_hash if user else None, password) or user is None:
        if user is not None:
            _count_failure(user, address, now)
        return LoginFailed()
    _forget_failures(user, address)
    if _hasher.check_needs_rehash(user.password_hash or ""):
        user.password_hash = hash_password(password)
    return None


def _set_password(user: UserModel, password: str, *, must_change: bool) -> None:
    """A new password, which ends the sign-ins the old one opened and lifts a lock-out."""
    user.password_hash = hash_password(password)
    user.password_updated_at = int(time.time())
    user.must_change_password = must_change
    user.failed_login_count = 0
    user.locked_until = None
    user.login_failures = {}
    user.session_version += 1


async def _accounts_of(session: AsyncSession, email: str) -> list[UserModel]:
    """The accounts with this address (lower case), whose creation waits for this transaction: two
    accounts made at once for one address would leave neither able to sign in."""
    key = func.hashtextextended(f"account:{email}", 0)
    await session.execute(select(func.pg_advisory_xact_lock(key)))
    found = select(UserModel).where(func.lower(UserModel.email) == email).limit(2)
    return list((await session.scalars(found)).all())


def _new_account(
    user_id: str, org_id: str, email: str, name: str, role: str, password: str, must_change: bool
) -> UserModel:
    return UserModel(
        id=user_id,
        org_id=org_id,
        email=email,
        name=name,
        role=role,
        password_hash=hash_password(password),
        password_updated_at=int(time.time()),
        must_change_password=must_change,
        session_version=0,
    )


def _identity(user: UserModel) -> LocalIdentity:
    return LocalIdentity(
        user_id=user.id,
        org_id=user.org_id,
        email=user.email,
        name=user.name,
        role=user.role,
        must_change_password=user.must_change_password,
        session_version=user.session_version,
    )


def _locked_until(user: UserModel, address: str) -> int:
    """Until when this address may not try this account (0 or past: it may)."""
    mine = (user.login_failures or {}).get(address) or {}
    return max(user.locked_until or 0, int(mine.get("until") or 0))


def _count_failure(user: UserModel, address: str, now: int) -> None:
    # Old entries go with each write, so the column holds only the last quarter of an hour.
    kept = {
        known: entry
        for known, entry in (user.login_failures or {}).items()
        if max(int(entry.get("at") or 0), int(entry.get("until") or 0)) + LOCKOUT_SECONDS > now
    }
    failures = int((kept.get(address) or {}).get("failures") or 0) + 1
    locked = failures >= MAX_FAILED_ATTEMPTS
    kept[address] = {
        "failures": 0 if locked else failures,
        "at": now,
        "until": now + LOCKOUT_SECONDS if locked else 0,
    }
    user.failed_login_count += 1
    if user.failed_login_count >= MAX_ACCOUNT_FAILED_ATTEMPTS:
        user.locked_until = now + LOCKOUT_SECONDS
        user.failed_login_count = 0
        kept = {}
    user.login_failures = kept


def _forget_failures(user: UserModel, address: str) -> None:
    """A success: this address starts again, and so does the account's count."""
    user.failed_login_count = 0
    user.locked_until = None
    user.login_failures = {
        known: entry for known, entry in (user.login_failures or {}).items() if known != address
    }


class LocalAccounts:
    """Password login, change and administrator-issued resets."""

    def __init__(self, db_mgr: DatabaseSessionManager | None) -> None:
        self._db = db_mgr if db_mgr is not None and db_mgr.session_factory else None

    @property
    def available(self) -> bool:
        return self._db is not None and local_auth_enabled()

    async def authenticate(self, email: str, password: str, address: str) -> LocalIdentity:
        """Verify credentials, applying lock-out; raises ``LoginFailed`` / ``AccountLocked``."""
        if self._db is None:
            raise LoginFailed
        normalized = email.strip().lower()
        async with self._db.session() as session:
            found = select(UserModel).where(
                UserModel.email == normalized, UserModel.password_hash.is_not(None)
            )
            # Locked: guesses sent together would each read, and store, the same count.
            candidates = (await session.execute(found.with_for_update())).scalars().all()
            user = candidates[0] if len(candidates) == 1 else None
            refusal = _refusal(user, password, address)
            identity = _identity(user) if user is not None else None
        # Raised once the count is committed: inside, it would be rolled back with the lock-out.
        if refusal is not None or identity is None:
            raise refusal or LoginFailed
        return identity

    async def change_password(self, user_id: str, current: str, new: str, address: str) -> int:
        """Replace the member's password after proving the current one, under sign-in's lock-out.

        Ends every sign-in made before; returns the version for the one that changed it."""
        if self._db is None:
            raise LoginFailed
        version = 0
        async with self._db.session() as session:
            user = await session.get(UserModel, user_id, with_for_update=True)
            refusal = _refusal(user, current, address)
            if user is not None and refusal is None:
                check_password_policy(new, user.email)
                if verify_password(user.password_hash, new):
                    raise WeakPassword("Choose a password different from the current one.")
                _set_password(user, new, must_change=False)
                version = user.session_version
        if refusal is not None:
            raise refusal
        invalidate_role(user_id)
        return version

    async def create_user(
        self,
        *,
        user_id: str,
        org_id: str,
        email: str,
        name: str,
        role: str,
        password: str,
        must_change: bool,
    ) -> None:
        """Create a local member (administrators); the e-mail must be unused."""
        if self._db is None:
            raise RuntimeError("Local accounts need the PostgreSQL store")
        normalized = email.strip().lower()
        check_password_policy(password, normalized)
        async with self._db.session(tenant_org_id=org_id) as session:
            if await _accounts_of(session, normalized):
                raise ValueError("That e-mail address is already registered.")
            user_id = await free_user_id(session, user_id)
            session.add(
                _new_account(user_id, org_id, normalized, name, role, password, must_change)
            )
            await session.flush()
            await ensure_membership(session, user_id, org_id, role)

    async def has_account(self, email: str, org_id: str) -> bool:
        """Whether an invitation of ``org_id`` to this address is accepted by signing in."""
        if self._db is None:
            return False
        async with self._db.session() as session:
            held = await _accounts_of(session, email)
        return bool(held) and not await self._may_be_reopened(held, org_id)

    async def _may_be_reopened(self, held: Sequence[UserModel], org_id: str) -> bool:
        """A password account of ``org_id`` whose person belongs to no organization any more:
        nobody could reset it, so an invitation of ``org_id`` to its address does."""
        if len(held) != 1 or held[0].idp_subject is not None or held[0].password_hash is None:
            return False
        if held[0].org_id != org_id:
            return False
        return await organization_to_enter(self._db, held[0].id, org_id) is None

    async def join(self, token: str, name: str, password: str) -> LocalIdentity:
        """Make the account of the address an invitation names, and its member, with the name and
        password they chose. Raises ``InviteInvalid``, ``WeakPassword`` or ``AddressInUse``.

        Holding the link says nothing about an account that exists: its own sign-in accepts."""
        if self._db is None:
            raise RuntimeError("Local accounts need the PostgreSQL store")
        async with held_invite(self._db, token) as (session, invite):
            check_password_policy(password, invite.email)
            held = await _accounts_of(session, invite.email)
            if not held:
                user = _new_account(
                    random_user_id(),
                    invite.org_id,
                    invite.email,
                    name,
                    invite.role,
                    password,
                    False,
                )
                session.add(user)
            elif await self._may_be_reopened(held, invite.org_id):
                user = held[0]
                user.name = name
                _set_password(user, password, must_change=False)
            else:
                raise AddressInUse
            await session.flush()
            role = await join_by_invite(session, invite, user.id)
            joined = replace(_identity(user), org_id=invite.org_id, role=role)
        invalidate_role(joined.user_id)
        return joined

    async def reset_password(self, org_id: str, user_id: str, password: str) -> bool:
        """Set a temporary password the member must change at next login (administrators).

        A password belongs to the person, not to one membership: whoever sets it can enter every
        organization they are in, so an administrator of one may not.
        """
        if self._db is None:
            return False
        elsewhere = any(m.org_id != org_id for m in await memberships_of(self._db, user_id))
        if elsewhere and not reset_across_organizations():
            raise SeveralOrganizations(
                "This person also belongs to another organization, so an administrator cannot "
                "reset their password. They can change it themselves while signed in."
            )
        async with self._db.session(tenant_org_id=org_id) as session:
            user = await session.get(UserModel, user_id, with_for_update=True)
            if user is None or await role_in(session, user_id, org_id) is None:
                return False
            check_password_policy(password, user.email)
            _set_password(user, password, must_change=True)
        invalidate_role(user_id)
        return True


async def bootstrap_initial_admin(db_mgr: DatabaseSessionManager | None) -> bool:
    """Create the first administrator from ``INITIAL_ADMIN_EMAIL`` / ``INITIAL_ADMIN_PASSWORD``.

    Runs at startup when local accounts are enabled. It only ever *creates*: an existing
    account is never modified, so leaving the password in the environment cannot reset a
    changed one. Returns whether an account was created.
    """
    email = os.getenv("INITIAL_ADMIN_EMAIL", "").strip().lower()
    password = os.getenv("INITIAL_ADMIN_PASSWORD", "")
    accounts = LocalAccounts(db_mgr)
    if not (accounts.available and email and password):
        return False
    from api.auth.sso_policy import map_org

    org_id = map_org(email)
    try:
        await accounts.create_user(
            user_id=id_from_address(email),
            org_id=org_id,
            email=email,
            name=email.split("@", 1)[0].title(),
            role="admin",
            password=password,
            must_change=False,
        )
    except ValueError:
        return False  # already registered
    except WeakPassword as err:
        logger.error("INITIAL_ADMIN_PASSWORD rejected: %s", err)
        return False
    logger.info("Created the initial administrator %s", email)
    return True
