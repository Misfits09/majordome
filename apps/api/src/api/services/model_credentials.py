"""Model provider credentials with an identity, and the rule that picks one for a call.

Each credential belongs to the organization, to one of its teams or to one member, has a
label, and may be the default for its provider. An organization may hold several for one provider: a *restricted*
credential is skipped by the default chain and used only by the agents bound to it, so an
expensive key backs one task-specific agent and nothing else.

Resolution for one call (``CredentialResolver.resolve``):

1. The agent's binding for the model's provider wins (``key_source="agent"``). A binding to a
   credential that is gone, or that its owner no longer shares, fails the call ("credential
   withdrawn") instead of quietly billing another key.
2. With ``strict_binding``, a call on a provider the agent has no binding for is refused.
3. Otherwise the default chain, skipping restricted credentials, ordered by the
   organization's ``models.member_keys``: ``preferred`` (the member's, then the
   organization's), ``fallback`` (the organization's, then the member's) or ``off``. A member
   key is used only while the member's role holds ``bring_own_keys``. In a team's context (the
   turn's agent belongs to a team) the team's key stands just before the organization's: the
   team pays before the organization does.
4. Nothing found: the platform's key from the environment (``None``).

Secrets are sealed at rest; only a fingerprint is ever shown or logged.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Literal

import litellm
from config_engine.crypto import CredentialCipher
from sqlalchemy import select

from api.db.models import ProviderCredentialModel
from api.services.settings import effective_settings
from api.services.teams import note_memory_owned
from specifications.interfaces.llm import (
    BYOKCredentials,
    CredentialRefusedError,
    ModelScope,
    ResolvedCredentials,
)

KEY_CACHE_TTL_SECONDS = 10.0

OwnerKind = Literal["org", "team", "member"]
# Credentials only an external harness CLI may use (a member's subscription sign-in): never an
# API key for the gateway, never in the default chain, never bound to an agent.
HARNESS_ONLY_KINDS = frozenset({"subscription"})
MEMBER_KEY_MODES = ("off", "fallback", "preferred")


def provider_of(model: str) -> str:
    """The LiteLLM provider a model id routes to (``openrouter/anthropic/x`` -> ``openrouter``)."""
    try:
        return str(litellm.get_llm_provider(model)[1])
    except Exception:
        return model.split("/", 1)[0] if "/" in model else "openai"


@dataclass(frozen=True)
class StoredCredential:
    """A credential as anyone but the gateway sees it: no secret, a fingerprint."""

    id: str
    org_id: str
    label: str
    owner_kind: OwnerKind
    owner_user_id: str | None
    provider: str
    kind: str
    fingerprint: str
    api_base: str | None
    default_for_provider: bool
    restricted_to_agents: bool
    shared_with_org_agents: tuple[str, ...]
    created_at: int
    updated_at: int
    team_id: str | None = None
    # A subscription's accepted responsibility notice ({"version", "at"}) and what it had left
    # when its CLI last reported it (``HarnessQuota``); ``None`` for an API key.
    terms_ack: Mapping[str, Any] | None = None
    quota: Mapping[str, Any] | None = None
    # ``{"status": "rejected", "error", "at", "alerted_at"}`` once the provider refused it.
    health: Mapping[str, Any] | None = None

    @property
    def owner(self) -> Literal["org", "team", "user"]:
        """``org``, ``team`` or ``user`` (the name the cockpit has always shown)."""
        return "user" if self.owner_kind == "member" else self.owner_kind


@dataclass
class _Row:
    """The in-memory twin of a ``provider_credentials`` row (deployments without a database)."""

    stored: StoredCredential
    encrypted: str
    api_base_set_by: str | None = None


EndpointAuthor = Literal["admin", "member"]


class EndpointChangeNeedsKeyError(ValueError):
    """The endpoint would change while the stored key stayed."""


def _endpoint(api_base: str | None) -> str:
    return (api_base or "").strip().rstrip("/")


def _trusted_endpoint(owner_kind: str, set_by: str | None) -> bool:
    """Only an organization administrator may name an internal endpoint. Keys stored before
    the author was recorded are trusted when they are the organization's."""
    return set_by == "admin" or (set_by is None and owner_kind == "org")


@dataclass(frozen=True)
class CredentialChanges:
    """Fields an update may change; ``None`` leaves a field as it is."""

    label: str | None = None
    api_base: str | None = None
    default_for_provider: bool | None = None
    restricted_to_agents: bool | None = None
    shared_with_org_agents: tuple[str, ...] | None = None
    clear_api_base: bool = False
    # A change of endpoint needs the key entered again; it replaces the stored one.
    api_key: str | None = None
    # Who names a new ``api_base``: an organization administrator, or a member or team.
    api_base_set_by: EndpointAuthor | None = None


@dataclass(frozen=True)
class NewCredential:
    owner_kind: OwnerKind
    owner_user_id: str | None
    provider: str
    api_key: str
    label: str = ""
    api_base: str | None = None
    default_for_provider: bool = True
    restricted_to_agents: bool = False
    kind: str = "api_key"
    shared_with_org_agents: tuple[str, ...] = field(default_factory=tuple)
    team_id: str | None = None
    api_base_set_by: EndpointAuthor | None = None


def _owner_kind(value: str) -> OwnerKind:
    if value == "member":
        return "member"
    return "team" if value == "team" else "org"


def _stored(row: ProviderCredentialModel) -> StoredCredential:
    return StoredCredential(
        id=row.id,
        org_id=row.org_id,
        label=row.label or "",
        owner_kind=_owner_kind(row.owner_kind),
        owner_user_id=row.owner_user_id,
        team_id=row.team_id,
        provider=row.provider,
        kind=row.kind or "api_key",
        fingerprint=row.key_fingerprint,
        api_base=row.api_base,
        default_for_provider=bool(row.default_for_provider),
        restricted_to_agents=bool(row.restricted_to_agents),
        shared_with_org_agents=tuple(row.shared_with_org_agents or ()),
        created_at=row.created_at,
        updated_at=row.updated_at or row.created_at,
        terms_ack=dict(row.terms_ack) if isinstance(row.terms_ack, dict) else None,
        quota=dict(row.quota) if isinstance(row.quota, dict) else None,
        health=dict(row.health) if isinstance(row.health, dict) else None,
    )


def _apply(stored: StoredCredential, changes: CredentialChanges, now: int) -> StoredCredential:
    return replace(
        stored,
        label=changes.label if changes.label is not None else stored.label,
        api_base=None
        if changes.clear_api_base
        else (changes.api_base if changes.api_base is not None else stored.api_base),
        default_for_provider=stored.default_for_provider
        if changes.default_for_provider is None
        else changes.default_for_provider,
        restricted_to_agents=stored.restricted_to_agents
        if changes.restricted_to_agents is None
        else changes.restricted_to_agents,
        shared_with_org_agents=stored.shared_with_org_agents
        if changes.shared_with_org_agents is None
        else changes.shared_with_org_agents,
        updated_at=now,
    )


def _require_key_for_new_endpoint(
    before: StoredCredential, after: StoredCredential, changes: CredentialChanges
) -> None:
    if _endpoint(before.api_base) != _endpoint(after.api_base) and changes.api_key is None:
        raise EndpointChangeNeedsKeyError("Enter the API key again to change the endpoint.")


class ModelCredentialStore:
    """Sealed provider credentials of an organization and its members."""

    def __init__(self, db_mgr: Any, cipher: CredentialCipher | None = None) -> None:
        self._db = (
            db_mgr if db_mgr is not None and getattr(db_mgr, "session_factory", None) else None
        )
        self._cipher = cipher or CredentialCipher()
        self._memory: dict[str, _Row] = {}
        self._cache: dict[tuple[str, str], tuple[float, BYOKCredentials | None]] = {}

    async def create(self, org_id: str, new: NewCredential) -> StoredCredential:
        now = int(time.time())
        stored = StoredCredential(
            id=f"cred_{uuid.uuid4().hex[:16]}",
            org_id=org_id,
            label=new.label.strip() or new.provider,
            owner_kind=new.owner_kind,
            owner_user_id=new.owner_user_id if new.owner_kind == "member" else None,
            team_id=new.team_id if new.owner_kind == "team" else None,
            provider=new.provider,
            kind=new.kind,
            fingerprint=CredentialCipher.fingerprint(new.api_key),
            api_base=new.api_base,
            default_for_provider=new.default_for_provider and not new.restricted_to_agents,
            restricted_to_agents=new.restricted_to_agents,
            shared_with_org_agents=new.shared_with_org_agents,
            created_at=now,
            updated_at=now,
        )
        encrypted = self._cipher.encrypt(new.api_key)
        if stored.default_for_provider:
            await self._clear_default(org_id, stored)
        if self._db is None:
            self._memory[stored.id] = _Row(stored, encrypted, new.api_base_set_by)
            if stored.team_id:
                note_memory_owned(org_id, stored.team_id, "credentials", 1)
            return stored
        async with self._db.session(tenant_org_id=org_id) as session:
            session.add(
                ProviderCredentialModel(
                    id=stored.id,
                    org_id=org_id,
                    label=stored.label,
                    owner_kind=stored.owner_kind,
                    owner_user_id=stored.owner_user_id,
                    team_id=stored.team_id,
                    provider=stored.provider,
                    kind=stored.kind,
                    encrypted_secret=encrypted,
                    key_fingerprint=stored.fingerprint,
                    api_base=stored.api_base,
                    api_base_set_by=new.api_base_set_by,
                    default_for_provider=stored.default_for_provider,
                    restricted_to_agents=stored.restricted_to_agents,
                    shared_with_org_agents=list(stored.shared_with_org_agents),
                    created_at=now,
                    updated_at=now,
                )
            )
        return stored

    async def _clear_default(self, org_id: str, keep: StoredCredential) -> None:
        """One default per owner and provider: a new default replaces the previous one."""
        for other in await self.list(
            org_id,
            owner_user_id=keep.owner_user_id,
            owner_kind=keep.owner_kind,
            team_id=keep.team_id,
        ):
            if (
                other.provider == keep.provider
                and other.default_for_provider
                and other.id != keep.id
            ):
                await self.update(org_id, other.id, CredentialChanges(default_for_provider=False))

    async def get(self, org_id: str, credential_id: str) -> StoredCredential | None:
        if self._db is None:
            row = self._memory.get(credential_id)
            return row.stored if row and row.stored.org_id == org_id else None
        async with self._db.session(tenant_org_id=org_id) as session:
            found = await session.get(ProviderCredentialModel, credential_id)
            return _stored(found) if found is not None and found.org_id == org_id else None

    async def list(
        self,
        org_id: str,
        *,
        owner_user_id: str | None = None,
        owner_kind: OwnerKind | None = None,
        team_id: str | None = None,
    ) -> list[StoredCredential]:
        """Credentials of the organization (``owner_kind="org"``), of a team, of one member,
        or all."""

        def wanted(item: StoredCredential) -> bool:
            if owner_kind is not None and item.owner_kind != owner_kind:
                return False
            if team_id is not None and item.team_id != team_id:
                return False
            return owner_user_id is None or item.owner_user_id == owner_user_id

        if self._db is None:
            found = [r.stored for r in self._memory.values() if r.stored.org_id == org_id]
        else:
            async with self._db.session(tenant_org_id=org_id) as session:
                rows = await session.execute(
                    select(ProviderCredentialModel).where(ProviderCredentialModel.org_id == org_id)
                )
                found = [_stored(r) for r in rows.scalars()]
        return sorted(
            (item for item in found if wanted(item)), key=lambda c: (c.provider, c.label, c.id)
        )

    async def update(
        self, org_id: str, credential_id: str, changes: CredentialChanges
    ) -> StoredCredential | None:
        """Apply ``changes``; raises :class:`EndpointChangeNeedsKeyError` for a new endpoint
        without a key (the stored one must never be sent somewhere it was not entered for)."""
        now = int(time.time())
        self._forget(org_id, credential_id)
        if self._db is None:
            row = self._memory.get(credential_id)
            if row is None or row.stored.org_id != org_id:
                return None
            updated = _apply(row.stored, changes, now)
            _require_key_for_new_endpoint(row.stored, updated, changes)
            if changes.api_key is not None:
                row.encrypted = self._cipher.encrypt(changes.api_key)
                updated = replace(
                    updated, fingerprint=CredentialCipher.fingerprint(changes.api_key)
                )
            if changes.api_base is not None:
                row.api_base_set_by = changes.api_base_set_by
            row.stored = updated
        else:
            async with self._db.session(tenant_org_id=org_id) as session:
                # Locked: the endpoint compared is the one replaced.
                found = await session.get(
                    ProviderCredentialModel, credential_id, with_for_update=True
                )
                if found is None or found.org_id != org_id:
                    return None
                before = _stored(found)
                updated = _apply(before, changes, now)
                _require_key_for_new_endpoint(before, updated, changes)
                if changes.api_key is not None:
                    updated = replace(
                        updated, fingerprint=CredentialCipher.fingerprint(changes.api_key)
                    )
                    found.encrypted_secret = self._cipher.encrypt(changes.api_key)
                    found.key_fingerprint = updated.fingerprint
                if changes.api_base is not None:
                    found.api_base_set_by = changes.api_base_set_by
                found.label = updated.label
                found.api_base = updated.api_base
                found.default_for_provider = updated.default_for_provider
                found.restricted_to_agents = updated.restricted_to_agents
                found.shared_with_org_agents = list(updated.shared_with_org_agents)
                found.updated_at = now
            self._forget(org_id, credential_id)
        if changes.default_for_provider:
            await self._clear_default(org_id, updated)
        return updated

    async def set_harness_fields(
        self,
        org_id: str,
        credential_id: str,
        *,
        terms_ack: Mapping[str, Any] | None = None,
        quota: Mapping[str, Any] | None = None,
        health: Mapping[str, Any] | None = None,
        clear_health: bool = False,
    ) -> StoredCredential | None:
        """Record a subscription's accepted terms, its latest quota or its health (each when
        given; ``clear_health`` forgets a refusal once the credential works again)."""
        if self._db is None:
            row = self._memory.get(credential_id)
            if row is None or row.stored.org_id != org_id:
                return None
            row.stored = replace(
                row.stored,
                terms_ack=dict(terms_ack) if terms_ack is not None else row.stored.terms_ack,
                quota=dict(quota) if quota is not None else row.stored.quota,
                health=None
                if clear_health
                else (dict(health) if health is not None else row.stored.health),
            )
            return row.stored
        async with self._db.session(tenant_org_id=org_id) as session:
            found = await session.get(ProviderCredentialModel, credential_id)
            if found is None or found.org_id != org_id:
                return None
            if terms_ack is not None:
                found.terms_ack = dict(terms_ack)
            if quota is not None:
                found.quota = dict(quota)
            if clear_health:
                found.health = None
            elif health is not None:
                found.health = dict(health)
            return _stored(found)

    async def move(
        self,
        org_id: str,
        credential_id: str,
        owner_kind: OwnerKind,
        owner_user_id: str | None,
        team_id: str | None,
    ) -> StoredCredential | None:
        """Give the key to another owner (bindings are kept; ``ownership_moves`` checks first
        that none would break). A moved key stops being a default: its new owner chooses."""
        now = int(time.time())
        self._forget(org_id, credential_id)
        user = owner_user_id if owner_kind == "member" else None
        team = team_id if owner_kind == "team" else None
        if self._db is None:
            row = self._memory.get(credential_id)
            if row is None or row.stored.org_id != org_id:
                return None
            if row.stored.team_id:
                note_memory_owned(org_id, row.stored.team_id, "credentials", -1)
            if team:
                note_memory_owned(org_id, team, "credentials", 1)
            row.stored = replace(
                row.stored,
                owner_kind=owner_kind,
                owner_user_id=user,
                team_id=team,
                default_for_provider=False,
                updated_at=now,
            )
            return row.stored
        async with self._db.session(tenant_org_id=org_id) as session:
            found = await session.get(ProviderCredentialModel, credential_id)
            if found is None or found.org_id != org_id:
                return None
            found.owner_kind, found.owner_user_id, found.team_id = owner_kind, user, team
            found.default_for_provider, found.updated_at = False, now
            return _stored(found)

    async def rotate(
        self, org_id: str, credential_id: str, api_key: str
    ) -> StoredCredential | None:
        """Replace the secret, keeping the credential's identity and every binding to it."""
        now = int(time.time())
        encrypted = self._cipher.encrypt(api_key)
        fingerprint = CredentialCipher.fingerprint(api_key)
        self._forget(org_id, credential_id)
        if self._db is None:
            row = self._memory.get(credential_id)
            if row is None or row.stored.org_id != org_id:
                return None
            row.encrypted = encrypted
            row.stored = replace(row.stored, fingerprint=fingerprint, updated_at=now)
            return row.stored
        async with self._db.session(tenant_org_id=org_id) as session:
            found = await session.get(ProviderCredentialModel, credential_id)
            if found is None or found.org_id != org_id:
                return None
            found.encrypted_secret = encrypted
            found.key_fingerprint = fingerprint
            found.updated_at = now
            return _stored(found)

    async def delete(self, org_id: str, credential_id: str) -> StoredCredential | None:
        self._forget(org_id, credential_id)
        if self._db is None:
            row = self._memory.get(credential_id)
            if row is None or row.stored.org_id != org_id:
                return None
            del self._memory[credential_id]
            if row.stored.team_id:
                note_memory_owned(org_id, row.stored.team_id, "credentials", -1)
            return row.stored
        async with self._db.session(tenant_org_id=org_id) as session:
            found = await session.get(ProviderCredentialModel, credential_id)
            if found is None or found.org_id != org_id:
                return None
            removed = _stored(found)
            await session.delete(found)
            return removed

    def _forget(self, org_id: str, credential_id: str) -> None:
        self._cache.pop((org_id, credential_id), None)

    async def secret(self, org_id: str, credential_id: str) -> BYOKCredentials | None:
        """The decrypted key, for the gateway only."""
        cache_key = (org_id, credential_id)
        cached = self._cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < KEY_CACHE_TTL_SECONDS:
            return cached[1]
        credentials: BYOKCredentials | None = None
        if self._db is None:
            row = self._memory.get(credential_id)
            if row is not None and row.stored.org_id == org_id:
                credentials = BYOKCredentials(
                    provider=row.stored.provider,
                    api_key=self._cipher.decrypt(row.encrypted),
                    api_base=row.stored.api_base,
                    public_endpoint_only=not _trusted_endpoint(
                        row.stored.owner_kind, row.api_base_set_by
                    ),
                )
        else:
            async with self._db.session(tenant_org_id=org_id) as session:
                found = await session.get(ProviderCredentialModel, credential_id)
                if found is not None and found.org_id == org_id:
                    credentials = BYOKCredentials(
                        provider=found.provider,
                        api_key=self._cipher.decrypt(found.encrypted_secret),
                        api_base=found.api_base,
                        public_endpoint_only=not _trusted_endpoint(
                            found.owner_kind, found.api_base_set_by
                        ),
                    )
        self._cache[cache_key] = (time.monotonic(), credentials)
        return credentials

    async def default_for(
        self,
        org_id: str,
        provider: str,
        *,
        owner_user_id: str | None,
        team_id: str | None = None,
    ) -> StoredCredential | None:
        """The unrestricted credential the default chain uses for ``provider``: the owner's
        marked default, else their newest (a member's, else a team's, else the
        organization's)."""
        kind: OwnerKind = "member" if owner_user_id else ("team" if team_id else "org")
        candidates = [
            item
            for item in await self.list(
                org_id, owner_user_id=owner_user_id, owner_kind=kind, team_id=team_id
            )
            if item.provider == provider
            and not item.restricted_to_agents
            and item.kind not in HARNESS_ONLY_KINDS
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda c: (c.default_for_provider, c.created_at))


_SHARED_STORES: dict[int, ModelCredentialStore] = {}


def shared_credential_store(db_mgr: Any) -> ModelCredentialStore:
    """The process's store for ``db_mgr``: one per database (and one in memory), so every
    reader sees the credentials every writer saved, and the short secret cache is shared."""
    key = id(db_mgr) if db_mgr is not None and getattr(db_mgr, "session_factory", None) else 0
    store = _SHARED_STORES.get(key)
    if store is None:
        store = _SHARED_STORES[key] = ModelCredentialStore(db_mgr)
    return store


# Whether the member's role holds ``bring_own_keys`` now: (org_id, user_id) -> bool.
MemberMayUseKeys = Callable[[str, str], Awaitable[bool]]


class CredentialResolver:
    """``CredentialResolverProtocol``: the agent's binding, else the default chain."""

    def __init__(
        self,
        db_mgr: Any,
        store: ModelCredentialStore,
        member_may_use_keys: MemberMayUseKeys | None = None,
    ) -> None:
        self._db = db_mgr
        self._store = store
        self._member_may_use_keys = member_may_use_keys

    async def resolve(self, scope: ModelScope, model: str) -> ResolvedCredentials | None:
        provider = provider_of(model)
        models = await effective_settings(self._db, scope.org_id, "models")
        member_keys = str(models.get("member_keys") or "preferred")
        binding = next((b for b in scope.credential_bindings if b.provider == provider), None)
        if binding is not None:
            return await self._bound(scope, binding.credential_id, provider, member_keys)
        if scope.strict_binding:
            raise CredentialRefusedError(
                f"This agent may only call the providers it is bound to; it has no "
                f"credential for {provider}.",
                reason="unbound",
                provider=provider,
            )
        return await self._default_chain(scope, provider, member_keys)

    async def _bound(
        self, scope: ModelScope, credential_id: str, provider: str, member_keys: str
    ) -> ResolvedCredentials:
        stored = await self._store.get(scope.org_id, credential_id)
        if stored is not None and stored.owner_kind == "member":
            shared = scope.agent_id is not None and scope.agent_id in stored.shared_with_org_agents
            own = stored.owner_user_id == scope.member_id
            if member_keys == "off" or not (shared or own):
                stored = None
        # A team's key serves that team's agents only: one moved out of the team loses it.
        if stored is not None and stored.owner_kind == "team" and stored.team_id != scope.team_id:
            stored = None
        secret = await self._store.secret(scope.org_id, credential_id) if stored else None
        if stored is None or secret is None:
            raise CredentialRefusedError(
                f"The {provider} credential bound to this agent was withdrawn; an "
                "administrator must bind another one.",
                reason="withdrawn",
                provider=provider,
            )
        return ResolvedCredentials(secret, "agent", stored.id)

    async def _member_key(self, scope: ModelScope, provider: str) -> ResolvedCredentials | None:
        if self._member_may_use_keys is not None and not await self._member_may_use_keys(
            scope.org_id, scope.member_id
        ):
            return None
        stored = await self._store.default_for(
            scope.org_id, provider, owner_user_id=scope.member_id
        )
        secret = await self._store.secret(scope.org_id, stored.id) if stored else None
        return ResolvedCredentials(secret, "user", stored.id) if stored and secret else None

    async def _org_key(self, scope: ModelScope, provider: str) -> ResolvedCredentials | None:
        """The team's key in a team's context, else the organization's."""
        if scope.team_id:
            team = await self._store.default_for(
                scope.org_id, provider, owner_user_id=None, team_id=scope.team_id
            )
            secret = await self._store.secret(scope.org_id, team.id) if team else None
            if team and secret:
                return ResolvedCredentials(secret, "team", team.id)
        stored = await self._store.default_for(scope.org_id, provider, owner_user_id=None)
        secret = await self._store.secret(scope.org_id, stored.id) if stored else None
        return ResolvedCredentials(secret, "org", stored.id) if stored and secret else None

    async def _default_chain(
        self, scope: ModelScope, provider: str, member_keys: str
    ) -> ResolvedCredentials | None:
        if member_keys == "preferred":
            return await self._member_key(scope, provider) or await self._org_key(scope, provider)
        if member_keys == "fallback":
            return await self._org_key(scope, provider) or await self._member_key(scope, provider)
        return await self._org_key(scope, provider)
