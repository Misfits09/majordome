"""Who may sign in through SSO, and which organization they land in.

Organization assignment is explicit configuration, never inferred from a public mail
domain: ``MAJORDOME_SSO_ORG_MODE=single`` (default) places every user in one organization
(``MAJORDOME_DEFAULT_ORG_ID``), ``domain`` derives it from a *corporate* e-mail domain.
"""

from __future__ import annotations

import os
import re

PUBLIC_MAIL_DOMAINS = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "yahoo.com",
        "icloud.com",
        "me.com",
        "proton.me",
        "protonmail.com",
        "aol.com",
        "gmx.com",
        "gmx.net",
        "yandex.com",
        "mail.com",
        "qq.com",
        "fastmail.com",
        "hey.com",
    }
)


def default_org_id() -> str:
    return os.getenv("MAJORDOME_DEFAULT_ORG_ID", "default_org")


def email_domain(email: str) -> str:
    return email.rsplit("@", 1)[-1].strip().lower() if "@" in email else ""


def _parse_domains(raw: str | list[str] | None) -> set[str]:
    if not raw:
        return set()
    items = raw.split(",") if isinstance(raw, str) else raw
    return {str(item).strip().lower() for item in items if str(item).strip()}


def map_org(email: str, claimed_org: str | None = None) -> str:
    """Organization for a freshly authenticated user."""
    if claimed_org:
        # Asserted by the identity provider itself, so it is as trustworthy as the login.
        return claimed_org
    if os.getenv("MAJORDOME_SSO_ORG_MODE", "single").strip().lower() == "domain":
        domain = email_domain(email)
        if domain and domain not in PUBLIC_MAIL_DOMAINS:
            return re.sub(r"[^a-z0-9]+", "_", domain).strip("_")
    return default_org_id()


def _flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("true", "1", "yes")


def open_sign_in() -> bool:
    """Whether anyone with a Google or GitHub account may become a member (off unless asked)."""
    return _flag("SSO_OPEN_SIGN_IN")


def github_sign_in_enabled() -> bool:
    """GitHub sign-in is asked for by name: its client alone only links members' accounts."""
    return _flag("GITHUB_SIGN_IN_ENABLED") and bool(
        os.getenv("GITHUB_CLIENT_ID") and os.getenv("GITHUB_CLIENT_SECRET")
    )


def google_sign_in_enabled() -> bool:
    return bool(os.getenv("GOOGLE_CLIENT_ID") and os.getenv("GOOGLE_CLIENT_SECRET"))


def _deployment_domains() -> set[str]:
    return _parse_domains(os.getenv("SSO_ALLOWED_DOMAINS")) | _parse_domains(
        os.getenv("GOOGLE_ALLOWED_DOMAIN")
    )


def _organization_domains(settings: dict[str, object]) -> set[str]:
    return _parse_domains(settings.get("sso_allowed_domains"))  # type: ignore[arg-type]


def domain_vouches(email: str, org_general_settings: dict[str, object]) -> bool:
    """Whether the address is in a domain the deployment or the organization lists."""
    listed = _deployment_domains() | _organization_domains(org_general_settings)
    return email_domain(email) in listed


def domain_permitted(email: str, org_general_settings: dict[str, object] | None = None) -> bool:
    """Whether ``email`` may sign in, per the deployment and the organization's policy.

    The deployment-level ``SSO_ALLOWED_DOMAINS`` / ``GOOGLE_ALLOWED_DOMAIN`` always
    restrict; the organization's ``general.sso_allowed_domains`` restricts when
    ``general.sso_enforce_domain_match`` is on.
    """
    domain = email_domain(email)
    settings = org_general_settings or {}

    deployment = _deployment_domains()
    if deployment and domain not in deployment:
        return False

    org_domains = _organization_domains(settings)
    return not (
        settings.get("sso_enforce_domain_match") and org_domains and domain not in org_domains
    )
