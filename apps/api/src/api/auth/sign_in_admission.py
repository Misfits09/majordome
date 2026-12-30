"""Whether a person whom Google or GitHub identified may enter, and as what.

Anyone on earth has an account there, so the identity alone is no reason to let a person in: a
domain this installation allows, a membership, an invitation or the administrators' list is.
An OpenID Connect provider is the company's own and has already decided who its people are.
"""

from __future__ import annotations

import os
import urllib.parse
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.api_tokens import GUEST_ID_PREFIX
from api.auth.sso_policy import domain_vouches, open_sign_in
from api.auth.user_ids import ID_PREFIX, SERVICE_MEMBER_PREFIX
from api.db.models import UserModel
from api.services.memberships import (
    AccessEnded,
    address_was_removed,
    memberships_of,
    open_invite,
    role_in,
    was_removed,
)
from api.services.provisioned_people import record_of, removed_by_hand


@dataclass(frozen=True)
class IdpIdentity:
    """The identity provider's stable key for a person: issuer and subject.

    ``subject_id`` is the id of an account named after the subject alone, not after an address:
    every OpenID Connect account, and a GitHub one that showed no address.
    """

    issuer: str
    subject: str
    subject_id: str = ""
    # The company's own provider, whose groups may say what its people get here. ``groups`` is
    # ``None`` when this sign-in does not name them.
    company: bool = False
    groups: tuple[str, ...] | None = None


def named_after(subject: str) -> str:
    """The id of an OpenID Connect account: its subject, unless that reads like an id the
    platform makes for somebody else (some providers let people choose their subject)."""
    platform_made = (ID_PREFIX, GUEST_ID_PREFIX, SERVICE_MEMBER_PREFIX)
    return "" if subject.startswith(platform_made) else subject


@dataclass(frozen=True)
class Admission:
    """The organization to enter, the role a new member gets (``None``: the default), and the
    account an administrator made for them there, for ``claim_account``."""

    org_id: str
    role: str | None = None
    claims: str | None = None
    # By an invitation, which also lets back in someone an administrator had removed.
    invited: bool = False


def is_admin_email(email: str) -> bool:
    """Check if an email is designated as an administrator via environment variables."""
    if not email:
        return False
    norm_email = email.strip().lower()
    initial_admin = os.getenv("INITIAL_ADMIN_EMAIL", "").strip().lower()
    if initial_admin and norm_email == initial_admin:
        return True
    admin_emails = [
        e.strip().lower() for e in os.getenv("ADMIN_EMAILS", "").split(",") if e.strip()
    ]
    return norm_email in admin_emails


def _is_account_of(account: UserModel, email: str, idp: IdpIdentity) -> bool:
    """Whether an account found by its id is this person's: the id alone does not say so.

    One named after the subject is, even after the operator moved the provider to another issuer.
    One named after an address may be somebody else's (see ``user_ids``), so it must hold that
    very address and belong to no provider account yet.
    """
    if account.id == idp.subject_id:
        return account.idp_subject in (None, idp.subject)
    return account.idp_subject is None and account.email.lower() == email.lower()


async def find_person(
    session: AsyncSession, user_id: str, email: str, idp: IdpIdentity | None
) -> UserModel | None:
    """The person, by identity-provider key, else by an id that is provably theirs.

    Without ``idp`` the caller authenticated the account itself, so its id is enough.
    """
    account: UserModel | None
    if idp is None:
        account = await session.get(UserModel, user_id)
        return account
    account = (
        await session.execute(
            select(UserModel).where(
                UserModel.idp_issuer == idp.issuer, UserModel.idp_subject == idp.subject
            )
        )
    ).scalar_one_or_none()
    if account is not None:
        return account
    for known_id in filter(None, (idp.subject_id, user_id)):
        account = await session.get(UserModel, known_id)
        if account is not None and _is_account_of(account, email, idp):
            return account
    return None


async def _account_made_for(session: AsyncSession, email: str) -> UserModel | None:
    """The password account an administrator made for this address, not yet used with a provider.

    Its id is random, so only the address, which Google or GitHub verified, leads to it. One that
    a provider already claimed is somebody's: an address given to a new colleague must not open it.
    """
    matching = (
        select(UserModel)
        .where(
            func.lower(UserModel.email) == email.lower(),
            UserModel.password_hash.is_not(None),
            UserModel.idp_subject.is_(None),
        )
        .limit(2)
    )
    accounts = list((await session.execute(matching)).scalars())
    return accounts[0] if len(accounts) == 1 else None


async def claim_account(db_mgr: Any, admission: Admission, idp: IdpIdentity) -> None:
    """Tie the account an administrator made to the person who proved its address.

    Its password goes: whoever made the account may know it, and would enter as the person, in
    every organization they join later.
    """
    async with db_mgr.session(tenant_org_id=admission.org_id) as session:
        account = await session.get(UserModel, admission.claims)
        if account is not None and account.idp_subject is None:
            account.idp_issuer, account.idp_subject = idp.issuer, idp.subject
            account.password_hash, account.must_change_password = None, False


def _invite_token_in(return_to: str) -> str:
    """The invitation a person was opening when they were sent to sign in, if any."""
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(return_to).query)
    return (query.get("token") or [""])[0]


async def admit(
    db_mgr: Any,
    *,
    org_id: str,
    org_general: dict[str, object],
    user_id: str,
    email: str,
    idp: IdpIdentity,
    return_to: str,
    company: bool = False,
    assigned: bool = False,
) -> Admission | None:
    """How this person enters, or ``None``: nobody here knows them.

    ``company``: the company's own provider vouches for them. ``assigned``: the provider or their
    mail domain names ``org_id``, which is otherwise only where people without another place go:
    someone invited to one organization does not become a member of that one too. Whoever was
    removed from ``org_id`` enters it only by an invitation, whatever vouches for them: another
    organization they belong to opens instead, else ``AccessEnded``. What the identity provider
    provisioned there (SCIM) decides for the address: active, they enter; deactivated, they were
    removed, even if they never came.
    """
    named = is_admin_email(email)
    vouched = company or named or open_sign_in() or domain_vouches(email, org_general)
    if db_mgr is None or getattr(db_mgr, "session_factory", None) is None:
        return Admission(org_id) if vouched else None
    async with db_mgr.session(tenant_org_id=org_id) as session:
        person = await find_person(session, user_id, email, idp)
        made = await _account_made_for(session, email) if person is None and not company else None
        known = person or made
        claims = made.id if made else None
        if known is not None and await role_in(session, known.id, org_id) is not None:
            return Admission(org_id, claims=claims)
        removed = await address_was_removed(session, email, org_id) or (
            known is not None and await was_removed(session, known.id, org_id)
        )
        known_id = known.id if known is not None else None
        provisioned = await record_of(session, org_id, known_id, email)
        expected = False
        if provisioned is not None:
            by_hand = await removed_by_hand(session, org_id, known_id, email)
            expected = provisioned.active and not by_hand
            removed = not expected
    elsewhere = await memberships_of(db_mgr, known.id) if known is not None else []
    invite = await open_invite(db_mgr, org_id, email, _invite_token_in(return_to))
    invited_here = invite is not None and invite.org_id == org_id
    if invite is not None and (
        invited_here if expected else not elsewhere or (removed and invited_here)
    ):
        return Admission(invite.org_id, invite.role, claims, invited=True)
    if expected:
        return Admission(org_id, claims=claims)
    if removed and not elsewhere:
        raise AccessEnded
    if vouched and (named or assigned) and not removed:
        return Admission(org_id, claims=claims)
    if elsewhere:
        return Admission(elsewhere[0].org_id, claims=claims)
    return Admission(org_id, claims=claims) if vouched else None
