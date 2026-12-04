"""Which credential pays for a harness turn, and the rules that keep a subscription personal.

* A subscription (``provider_credentials.kind = "subscription"``) is a member's own sign-in:
  only its owner's turns use it, never another member's, an agent binding or the default key
  chain. It needs the organization's ``harness.allow_subscriptions`` and the current
  responsibility notice accepted (``terms_ack``).
* An API key comes from the usual chain (the agent's binding, the member's key, then the team's
  or the organization's), but organization and team keys pay for harness turns only under
  ``harness.org_keys``.
* ``subscription_then_api_key`` falls back to the member's own key when the subscription's limit
  is reached, and only when the member switched ``harness.api_key_fallback`` on.
"""

from __future__ import annotations

import os
import time
from collections.abc import Mapping
from typing import Any

from api.auth.capabilities import Capability, member_has
from api.services.harness.catalogue import governed_id
from api.services.harness.runners import merge_quota
from api.services.model_credentials import (
    CredentialResolver,
    ModelCredentialStore,
    StoredCredential,
)
from api.services.settings import effective_settings
from specifications.interfaces.harness import (
    HARNESS_PROVIDERS,
    HARNESS_TERMS_VERSION,
    HarnessCredential,
    HarnessQuota,
    HarnessSpec,
    HarnessUnavailableError,
)
from specifications.interfaces.llm import CredentialBinding, CredentialRefusedError, ModelScope

SUBSCRIPTION_KIND = "subscription"
# The platform's own key, when an operator configured one, is an organization key here.
_PLATFORM_KEY_ENV = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}


def provider_for(kind: str) -> str:
    return HARNESS_PROVIDERS.get(kind, "")


async def member_subscription(
    store: ModelCredentialStore, org_id: str, user_id: str, kind: str
) -> StoredCredential | None:
    """The member's own subscription for ``kind``'s provider (their newest)."""
    provider = provider_for(kind)
    found = [
        c
        for c in await store.list(org_id, owner_user_id=user_id, owner_kind="member")
        if c.kind == SUBSCRIPTION_KIND and c.provider == provider
    ]
    return max(found, key=lambda c: c.created_at) if found else None


def terms_accepted(credential: StoredCredential) -> bool:
    ack = credential.terms_ack or {}
    return str(ack.get("version") or "") == HARNESS_TERMS_VERSION


def is_refused(credential: StoredCredential | None) -> bool:
    """Whether the provider refused the credential on its latest turn."""
    return credential is not None and (credential.health or {}).get("status") == "rejected"


def limit_reached(quota: Mapping[str, Any] | None, now: float | None = None) -> int | None:
    """When a window the CLI reported as refused resets, if one still is; else ``None``."""
    moment = now if now is not None else time.time()
    windows = (quota or {}).get("windows") or {}
    resets = [
        int(window.get("resets_at") or 0)
        for window in windows.values()
        if isinstance(window, dict)
        and str(window.get("status") or "") == "rejected"
        and int(window.get("resets_at") or 0) > moment
    ]
    return max(resets) if resets else None


class HarnessCredentials:
    """Resolves and records the credentials of harness turns for one organization."""

    def __init__(self, db_mgr: Any, store: ModelCredentialStore) -> None:
        self._db = db_mgr
        self._store = store

    async def subscription_problem(
        self, org_id: str, requester: str, spec: HarnessSpec
    ) -> tuple[StoredCredential | None, str | None]:
        """The requester's usable subscription, or why there is none."""
        settings = await effective_settings(self._db, org_id, "harness")
        if not settings.get("allow_subscriptions"):
            return None, "This organization does not allow members' subscriptions for harnesses."
        found = await member_subscription(self._store, org_id, requester, spec.kind)
        if found is None:
            return None, ("Connect your subscription first (Settings > Subscriptions & runners).")
        if not terms_accepted(found):
            return None, (
                "Accept the updated notice on your subscription (Settings > Subscriptions & "
                "runners) before it is used again."
            )
        return found, None

    async def resolve(
        self,
        *,
        org_id: str,
        owner_user_id: str,
        requester: str,
        spec: HarnessSpec,
        model: str,
        agent_id: str | None,
        team_id: str | None,
        bindings: tuple[CredentialBinding, ...] = (),
        strict_binding: bool = False,
    ) -> HarnessCredential:
        """The credential this turn runs on; ``HarnessUnavailableError`` when none may."""
        if spec.auth in ("subscription", "subscription_then_api_key"):
            subscription, problem = await self.subscription_problem(org_id, requester, spec)
            resets_at = limit_reached(subscription.quota) if subscription else None
            # A subscription its provider refused is still tried when nothing else may pay (the
            # refusal may have passed); with a key to fall back on, the key pays instead.
            refused = spec.auth == "subscription_then_api_key" and is_refused(subscription)
            if subscription is not None and resets_at is None and not refused:
                return await self._subscription(org_id, subscription)
            fallback = spec.auth == "subscription_then_api_key" and await self._member_fallback(
                org_id, requester
            )
            if not fallback:
                if refused and resets_at is None and subscription is not None:
                    return await self._subscription(org_id, subscription)
                if subscription is not None and resets_at is not None:
                    raise HarnessUnavailableError(
                        "harness_limit",
                        "Your subscription's usage limit is reached.",
                        resets_at=resets_at,
                    )
                raise HarnessUnavailableError("harness_auth", problem or "No subscription.")
            return await self._api_key(
                org_id,
                owner_user_id,
                requester,
                spec,
                model,
                agent_id,
                team_id,
                (),
                False,
                own_only=True,
            )
        return await self._api_key(
            org_id,
            owner_user_id,
            requester,
            spec,
            model,
            agent_id,
            team_id,
            bindings,
            strict_binding,
        )

    async def _subscription(self, org_id: str, stored: StoredCredential) -> HarnessCredential:
        secret = await self._store.secret(org_id, stored.id)
        if secret is None:
            raise HarnessUnavailableError("harness_auth", "Your subscription could not be read.")
        return HarnessCredential(
            kind="subscription",
            provider=stored.provider,
            secret=secret.api_key,
            fingerprint=stored.fingerprint,
            credential_id=stored.id,
            key_source="user",
        )

    async def _member_fallback(self, org_id: str, requester: str) -> bool:
        settings = await effective_settings(self._db, org_id, "harness", requester)
        return bool(settings.get("api_key_fallback"))

    async def _api_key(
        self,
        org_id: str,
        owner_user_id: str,
        requester: str,
        spec: HarnessSpec,
        model: str,
        agent_id: str | None,
        team_id: str | None,
        bindings: tuple[CredentialBinding, ...],
        strict_binding: bool,
        *,
        own_only: bool = False,
    ) -> HarnessCredential:
        provider = provider_for(spec.kind)
        resolver = CredentialResolver(
            self._db,
            self._store,
            member_may_use_keys=lambda org, user: member_has(
                self._db, org, user, Capability.BRING_OWN_KEYS
            ),
        )
        scope = ModelScope(
            org_id=org_id,
            user_id=owner_user_id,
            requester_user_id=requester,
            agent_id=agent_id,
            credential_bindings=bindings,
            strict_binding=strict_binding,
            team_id=team_id,
            call_role="harness",
        )
        try:
            resolved = await resolver.resolve(scope, governed_id(spec.kind, model))
        except CredentialRefusedError as err:
            raise HarnessUnavailableError("harness_auth", str(err)) from err
        settings = await effective_settings(self._db, org_id, "harness")
        shared_allowed = bool(settings.get("org_keys"))
        if resolved is not None:
            if resolved.key_source in ("org", "team") and (own_only or not shared_allowed):
                resolved = None
            else:
                return HarnessCredential(
                    kind="api_key",
                    provider=provider,
                    secret=resolved.credentials.api_key,
                    fingerprint="",
                    credential_id=resolved.credential_id,
                    key_source=resolved.key_source,
                )
        platform_key = os.getenv(_PLATFORM_KEY_ENV.get(provider, ""), "")
        if platform_key and shared_allowed and not own_only:
            return HarnessCredential(
                kind="api_key", provider=provider, secret=platform_key, key_source="platform"
            )
        raise HarnessUnavailableError(
            "harness_auth",
            f"No {provider} API key may pay for this harness turn: add your own key (Settings > "
            "Personal > Keys & subscriptions) or ask an administrator to let organization keys "
            "pay for harness turns.",
        )

    async def record_quota(self, org_id: str, credential_id: str, quota: HarnessQuota) -> None:
        """Merge what the CLI reported into the credential's stored quota."""
        stored = await self._store.get(org_id, credential_id)
        if stored is None:
            return
        merged = merge_quota(stored.quota, quota)
        await self._store.set_harness_fields(org_id, credential_id, quota=merged)

    async def record_health(self, org_id: str, credential_id: str, refusal: str | None) -> None:
        """Record the provider's refusal of a credential (its first one kept, with when), or
        forget an earlier refusal once a turn on it worked."""
        stored = await self._store.get(org_id, credential_id)
        if stored is None:
            return
        refused = (stored.health or {}).get("status") == "rejected"
        if refusal is None:
            if refused:
                await self._store.set_harness_fields(org_id, credential_id, clear_health=True)
            return
        if not refused:
            health = {"status": "rejected", "error": refusal[:500], "at": int(time.time())}
            await self._store.set_harness_fields(org_id, credential_id, health=health)

    async def accept_terms(self, org_id: str, credential_id: str) -> StoredCredential | None:
        return await self._store.set_harness_fields(
            org_id,
            credential_id,
            terms_ack={"version": HARNESS_TERMS_VERSION, "at": int(time.time())},
        )
