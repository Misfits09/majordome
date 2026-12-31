"""SQLAlchemy 2.0 multi-tenant database models with Row-Level Security support."""

import time
from typing import Any, ClassVar

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy import false as sa_false
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import JSON

from api.db.sealed import (
    caller_values,
    keys,
    mcp_auth,
    mcp_member_tokens,
    sandbox_env,
    sealed,
    whole,
)


class Base(DeclarativeBase):
    """Base declarative class for all Majordome database entities."""

    type_annotation_map: ClassVar[dict[Any, Any]] = {
        dict[str, Any]: JSON().with_variant(JSONB, "postgresql"),
        list[dict[str, Any]]: JSON().with_variant(JSONB, "postgresql"),
        list[str]: JSON().with_variant(JSONB, "postgresql"),
    }


class OrganizationModel(Base):
    """Enterprise tenant boundary."""

    __tablename__ = "organizations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    slug: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    settings: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=dict
    )
    # From when the pull requests the agent opens are recorded: the upgrade that brought it, or
    # the organization's creation.
    results_since: Mapped[int] = mapped_column(
        BigInteger,
        server_default=text("floor(extract(epoch from now()))::bigint"),
        nullable=False,
        deferred=True,
    )

    users: Mapped[list["UserModel"]] = relationship(
        back_populates="organization", cascade="all, delete-orphan"
    )
    sessions: Mapped[list["SessionModel"]] = relationship(
        back_populates="organization", cascade="all, delete-orphan"
    )


class UserModel(Base):
    """User identity mapped from OIDC claims."""

    __tablename__ = "users"
    __table_args__ = (
        # Who a Slack message is from, asked for each one.
        Index("ix_users_slack_user", text("(settings ->> 'slack_user_id')")),
        Index("ix_users_email_lower", text("lower(email)")),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # The role in the home organization (``org_id``); kept for one release while
    # ``memberships`` takes over (a person may belong to several organizations).
    role: Mapped[str] = mapped_column(String(50), default="member", nullable=False)
    # The identity provider's subject and issuer, when the person signed in through one: the
    # stable key of a person, where the e-mail-derived id may change with the address.
    idp_issuer: Mapped[str | None] = mapped_column(String(500), nullable=True)
    idp_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    settings: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=dict
    )
    # Local (non-SSO) accounts: an argon2id hash, never the password. Null for SSO members.
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    password_updated_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    failed_login_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    locked_until: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Carried by the person's session tokens: raising it ends every sign-in made before.
    session_version: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    # The same count for each address that failed (``auth.login_failures``).
    login_failures: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=dict, server_default=text("'{}'")
    )

    organization: Mapped["OrganizationModel"] = relationship(back_populates="users")
    sessions: Mapped[list["SessionModel"]] = relationship(back_populates="user")


class MembershipModel(Base):
    """A person's role in one organization; a person may belong to several. Forced RLS:
    an organization sees its own rows, and a person their own across organizations."""

    __tablename__ = "memberships"
    __table_args__ = (UniqueConstraint("user_id", "org_id", name="uq_memberships_user_org"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    role: Mapped[str] = mapped_column(String(50), nullable=False, default="member")
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


class FormerMemberModel(Base):
    """Someone an administrator removed from the organization: they stay out until they are
    invited again, whatever their identity provider says. Forced RLS."""

    __tablename__ = "former_members"

    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    # The role they held.
    role: Mapped[str] = mapped_column(String(50), nullable=False)
    removed_by: Mapped[str] = mapped_column(String(64), nullable=False)
    removed_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class TeamModel(Base):
    """A group of an organization's members that owns objects of its own. Forced RLS."""

    __tablename__ = "teams"
    __table_args__ = (UniqueConstraint("org_id", "name", name="uq_teams_org_name"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    description: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    created_by: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


class TeamMembershipModel(Base):
    """A member's role (``admin`` or ``member``) in one team of their organization. Forced RLS."""

    __tablename__ = "team_memberships"
    __table_args__ = (UniqueConstraint("team_id", "user_id", name="uq_team_memberships"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    team_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("teams.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="member")
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    # Given by a group of the identity provider (``GroupMappingModel``), and taken back with it.
    from_groups: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )


class GroupMappingModel(Base):
    """What a group of the identity provider gives its people: a role in the organization, or a
    place in one team. Forced RLS."""

    __tablename__ = "group_mappings"
    __table_args__ = (
        CheckConstraint("(role IS NULL) <> (team_id IS NULL)", name="ck_group_mappings_target"),
        Index(
            "uq_group_mappings_role",
            "org_id",
            "group_name",
            unique=True,
            postgresql_where=text("role IS NOT NULL"),
        ),
        Index(
            "uq_group_mappings_team",
            "org_id",
            "group_name",
            "team_id",
            unique=True,
            postgresql_where=text("team_id IS NOT NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    group_name: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str | None] = mapped_column(String(50), nullable=True)
    team_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("teams.id", ondelete="CASCADE"), nullable=True, index=True
    )
    team_role: Mapped[str | None] = mapped_column(String(16), nullable=True)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


class IdentityMemberModel(Base):
    """What the identity provider says of a person in one organization. It outlives their
    membership: someone deactivated and activated again is managed as before. Forced RLS."""

    __tablename__ = "identity_members"

    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    # Their role and teams follow their groups; otherwise an administrator set them by hand.
    by_groups: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    # The groups their last sign-in named.
    claim_groups: Mapped[list[str]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=list, server_default=text("'[]'")
    )
    # The teams (id: role) set by hand that a deactivation took, for the day they are back.
    kept_teams: Mapped[dict[str, str]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=dict, server_default=text("'{}'")
    )


class ScimTokenModel(Base):
    """A token the identity provider provisions one organization with: only the hash of its
    secret is stored. Forced RLS; the token names its organization, as an API token does."""

    __tablename__ = "scim_tokens"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    secret_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    last_used_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class ScimUserModel(Base):
    """A person the identity provider provisioned in the organization. Nothing it says of them
    is written to their account (``users``), which other organizations share. Forced RLS."""

    __tablename__ = "scim_users"
    __table_args__ = (
        Index("uq_scim_users_name", "org_id", text("lower(user_name)"), unique=True),
        Index("ix_scim_users_external", "org_id", "external_id"),
        Index("ix_scim_users_email", "org_id", text("lower(email)")),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Their account, once a sign-in proved the address or when it was a member's already.
    user_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    user_name: Mapped[str] = mapped_column(String(255), nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    email: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    display_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    given_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    family_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    updated_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


class ScimGroupModel(Base):
    """A group the identity provider pushes. Forced RLS."""

    __tablename__ = "scim_groups"
    __table_args__ = (
        Index("uq_scim_groups_name", "org_id", text("lower(display_name)"), unique=True),
        Index("ix_scim_groups_external", "org_id", "external_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    updated_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


class ScimGroupMemberModel(Base):
    """Who is in a pushed group. Forced RLS."""

    __tablename__ = "scim_group_members"

    group_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("scim_groups.id", ondelete="CASCADE"), primary_key=True
    )
    scim_user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("scim_users.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )


def _team_owner_column() -> Mapped[str | None]:
    # RESTRICT: a team that still owns objects cannot be deleted; they are moved or deleted first.
    return mapped_column(
        String(64), ForeignKey("teams.id", ondelete="RESTRICT"), nullable=True, index=True
    )


class OrgInviteModel(Base):
    """A link that makes its holder a member of an organization, until it expires or is used."""

    __tablename__ = "org_invites"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(50), nullable=False, default="member")
    # SHA-256 of the secret part of the link; the link itself is shown once.
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    accepted_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    accepted_by: Mapped[str | None] = mapped_column(String(64), nullable=True)


class SessionModel(Base):
    """Agent coding session state. Protected by PostgreSQL Row-Level Security (RLS)."""

    __tablename__ = "sessions"
    __table_args__ = (
        Index(
            "ix_sessions_slack",
            "org_id",
            text("(metadata_json ->> 'slack_user_id')"),
            "updated_at",
            postgresql_where=text("source = 'slack'"),
        ),
        Index("ix_sessions_org_updated", "org_id", text("updated_at DESC"), text("id DESC")),
        Index(
            "ix_sessions_processing", "updated_at", postgresql_where=text("is_processing IS TRUE")
        ),
        Index(
            "ix_sessions_with_workspace",
            "id",
            postgresql_where=text("sandbox_status <> 'non_existent'"),
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    source: Mapped[str] = mapped_column(String(50), default="web_ui", nullable=False)
    sandbox_status: Mapped[str] = mapped_column(String(50), default="non_existent", nullable=False)
    container_image: Mapped[str | None] = mapped_column(String(255), nullable=True)
    git_repo: Mapped[str | None] = mapped_column(String(255), nullable=True)
    git_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    conversation_history: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=list
    )
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=dict
    )
    # Sidebar ergonomics for tenants with hundreds of sessions: pinning keeps
    # a session at the top, archiving hides it from the default listing.
    is_pinned: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_processing: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    updated_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )

    organization: Mapped["OrganizationModel"] = relationship(back_populates="sessions")
    user: Mapped["UserModel"] = relationship(back_populates="sessions")


class WebhookSecretModel(Base):
    """An organization's own webhook secret, sealed (``services/webhook_secrets.py``)."""

    __tablename__ = "webhook_secrets"

    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True
    )
    encrypted_secret: Mapped[str] = mapped_column(Text, nullable=False, info=sealed(whole))
    fingerprint: Mapped[str] = mapped_column(String(50), nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class ProviderCredentialModel(Base):
    """A model provider credential with an identity: who owns it, which agents may use it.

    An organization may hold several for one provider (a restricted, expensive key for one
    agent beside the default). Sealed at rest; only the fingerprint leaves the database.
    """

    __tablename__ = "provider_credentials"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    label: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    owner_kind: Mapped[str] = mapped_column(String(16), nullable=False, default="org")
    owner_user_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    # ``owner_kind="team"``: the team whose agents and turns use it.
    team_id: Mapped[str | None] = _team_owner_column()
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    # ``api_key`` today; ``oauth`` and ``subscription`` logins fit the same row later.
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="api_key")
    encrypted_secret: Mapped[str] = mapped_column(Text, nullable=False, info=sealed(whole))
    key_fingerprint: Mapped[str] = mapped_column(String(50), nullable=False)
    # Self-hosted or proxied endpoints (Ollama, vLLM, an OpenAI-compatible gateway).
    api_base: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # "admin" or "member": who named ``api_base`` (only an administrator's may be internal).
    api_base_set_by: Mapped[str | None] = mapped_column(String(8), nullable=True)
    default_for_provider: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Skipped by the default chain: used only by the agents bound to it.
    restricted_to_agents: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Org agents a member's credential may be bound to; only its owner sets it.
    shared_with_org_agents: Mapped[list[str]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=list
    )
    # A subscription's accepted responsibility notice: {"version", "at"}.
    terms_ack: Mapped[dict[str, Any] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    # What a subscription had left when its CLI last reported it (``HarnessQuota``).
    quota: Mapped[dict[str, Any] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    # ``{"status": "rejected", "error", "at", "alerted_at"}`` once the provider refused it.
    health: Mapped[dict[str, Any] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    updated_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


class HarnessRunnerModel(Base):
    """A member's runner: their machine or VM running harness CLIs with their own sign-in.

    Only a hash of its token is stored; the token names its organization so it can be looked
    up under that organization's context. Protected by PostgreSQL Row-Level Security (RLS).
    """

    __tablename__ = "harness_runners"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    secret_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    # What the runner reported at connect: CLIs found and their versions, platform.
    capabilities: Mapped[dict[str, Any] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    # The latest plan usage its CLI reported, per harness kind (each with ``as_of``).
    quota: Mapped[dict[str, Any] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    # ``container`` (jobs run in a local container) or ``native`` (on the machine itself).
    isolation: Mapped[str] = mapped_column(String(20), nullable=False, default="container")
    # The API replica holding the runner's socket ("" while it is offline).
    connected_replica: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    last_seen_at: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    revoked_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class ApiTokenModel(Base):
    """A member's personal API token: only a hash of its secret is stored.

    Protected by PostgreSQL Row-Level Security (RLS); the token names its organization so it can
    be looked up under that organization's context.
    """

    __tablename__ = "api_tokens"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    secret_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    expires_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    last_used_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class RepositorySetupModel(Base):
    """How to prepare a folder of a repository before the agent works there.

    ``repository`` (``owner/name``) and ``folder`` (a path inside it, empty for its root) are
    shell-style patterns. Protected by PostgreSQL Row-Level Security (RLS).
    """

    __tablename__ = "repository_setups"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    repository: Mapped[str] = mapped_column(String(255), nullable=False)
    folder: Mapped[str] = mapped_column(String(255), nullable=False, default="", server_default="")
    command: Mapped[str] = mapped_column(Text, nullable=False)
    timeout_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=900, server_default="900"
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # The agent's commands are refused when it fails, instead of running with a warning.
    blocks_on_failure: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    updated_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


class SessionQueuedMessageModel(Base):
    """A message or a platform prompt that no turn has begun yet.

    ``pending``: kept for a turn to take (a message that steers the running turn or waits for its
    end). ``accepted``: ``owner_instance`` is to run it as a turn, which has not begun.
    Then ``started``, ``taken`` (by a turn that was running) or ``cancelled``. Protected by
    PostgreSQL Row-Level Security (RLS).
    """

    __tablename__ = "session_queued_messages"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    author_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    delivery: Mapped[str] = mapped_column(String(16), nullable=False)
    # What the sender may do; NULL (older rows) is read as the strictest.
    limits: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    # What the turn is started with besides its text (``TurnChoices``): model, agent, files...
    request: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    # The replica that accepted it and its latest sign of life (epoch seconds); one that went
    # silent loses it to a peer.
    owner_instance: Mapped[str | None] = mapped_column(String(64), nullable=True)
    owner_seen_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # When the sweeper may start it (epoch milliseconds); NULL: a minute after it was sent.
    startable_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # The trace of the turn that runs it.
    turn_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # Epoch milliseconds: messages sent within one second must keep their order when merged.
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: time.time_ns() // 1_000_000, nullable=False
    )


class AnswerFeedbackModel(Base):
    """A member's thumbs up or down, with an optional comment, on one answer of a session.

    One row per member and answered turn (``turn_number``: the 1-indexed user turn); the prompt
    and answer are kept as excerpts so a later rewind or deletion of the turn leaves the rating
    readable for evaluation. Protected by PostgreSQL Row-Level Security (RLS).
    """

    __tablename__ = "answer_feedback"
    __table_args__ = (
        UniqueConstraint("session_id", "user_id", "turn_number", name="uq_answer_feedback_turn"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    turn_number: Mapped[int] = mapped_column(Integer, nullable=False)
    rating: Mapped[str] = mapped_column(String(8), nullable=False)
    comment: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    prompt_excerpt: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    answer_excerpt: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    agent_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    updated_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


class ApprovalRuleModel(Base):
    """An approval a member remembered: the gate it answers is not raised again.

    ``scope`` ``session`` applies to every later call of ``tool`` in ``session_id``;
    ``repository`` applies to the same ``command`` in ``repository`` (``owner/name``) in every
    session of ``user_id``. Protected by PostgreSQL Row-Level Security (RLS).
    """

    __tablename__ = "approval_rules"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    scope: Mapped[str] = mapped_column(String(16), nullable=False)
    session_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=True, index=True
    )
    repository: Mapped[str] = mapped_column(
        String(255), nullable=False, default="", server_default=""
    )
    tool: Mapped[str] = mapped_column(String(255), nullable=False)
    command: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    last_used_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class TeamSettingModel(Base):
    """A team's own defaults for one domain, used in its context (its agents' turns). Forced
    RLS; only ``org_default`` keys, still held by the organization's locks and ceilings."""

    __tablename__ = "team_settings"
    __table_args__ = (UniqueConstraint("team_id", "domain", name="uq_team_settings_domain"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    team_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("teams.id", ondelete="CASCADE"), nullable=False, index=True
    )
    domain: Mapped[str] = mapped_column(String(64), nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=dict
    )
    updated_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


class OrgSettingModel(Base):
    """Organization-level configuration defaults and lockouts for a domain."""

    __tablename__ = "org_settings"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    domain: Mapped[str] = mapped_column(String(64), nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=dict
    )
    locked_keys: Mapped[list[str]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=list
    )
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    updated_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


class UserSettingModel(Base):
    """User-specific overrides for a configuration domain."""

    __tablename__ = "user_settings"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    domain: Mapped[str] = mapped_column(String(64), nullable=False)
    overrides: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=dict
    )
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    updated_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


class UserCredentialModel(Base):
    """Encrypted user credentials (OAuth tokens, personal keys)."""

    __tablename__ = "user_credentials"
    __table_args__ = (
        Index("uq_user_credentials_provider", "org_id", "user_id", "provider", unique=True),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    encrypted_secret: Mapped[str] = mapped_column(Text, nullable=False, info=sealed(whole))
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"),
        default=dict,
        info=sealed(keys("refresh_token_enc")),
    )
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    updated_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


class KnowledgeBaseModel(Base):
    """PGVector semantic knowledge collection."""

    __tablename__ = "knowledge_bases"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    scope: Mapped[str] = mapped_column(String(20), default="org", nullable=False, index=True)
    team_id: Mapped[str | None] = _team_owner_column()
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    embedding_model: Mapped[str] = mapped_column(
        String(100), default="text-embedding-3-small (1536d)"
    )
    hybrid_search: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    updated_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )

    documents: Mapped[list["KnowledgeDocumentModel"]] = relationship(
        back_populates="knowledge_base", cascade="all, delete-orphan"
    )
    chunks: Mapped[list["KnowledgeChunkModel"]] = relationship(
        back_populates="knowledge_base", cascade="all, delete-orphan"
    )


class KnowledgeDocumentModel(Base):
    """Individual document ingested into a Knowledge Base."""

    __tablename__ = "knowledge_documents"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kb_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), nullable=False, index=True
    )
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    source_type: Mapped[str] = mapped_column(String(50), default="text")
    content: Mapped[str] = mapped_column(Text, nullable=False)
    chunk_count: Mapped[int] = mapped_column(Integer, default=0)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=dict
    )
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )

    knowledge_base: Mapped["KnowledgeBaseModel"] = relationship(back_populates="documents")
    chunks: Mapped[list["KnowledgeChunkModel"]] = relationship(
        back_populates="document", cascade="all, delete-orphan"
    )


class KnowledgeChunkModel(Base):
    """Vectorized text chunk for semantic similarity search."""

    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        Index(
            "ix_knowledge_chunks_words",
            text("to_tsvector('simple', content)"),
            postgresql_using="gin",
        ),
        # Absent where pgvector is older than 0.8 (migration 112).
        Index(
            "ix_knowledge_chunks_embedding",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    doc_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("knowledge_documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    kb_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), nullable=False, index=True
    )
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    # NULL: no embedding model read it; searches find it by its words.
    embedding: Mapped[Any] = mapped_column(Vector(1536), nullable=True)
    token_count: Mapped[int] = mapped_column(Integer, default=0)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=dict
    )
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )

    knowledge_base: Mapped["KnowledgeBaseModel"] = relationship(back_populates="chunks")
    document: Mapped["KnowledgeDocumentModel"] = relationship(back_populates="chunks")


class CustomSkillModel(Base):
    """Custom prompt and operational skills loadable by agents."""

    __tablename__ = "custom_skills"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    scope: Mapped[str] = mapped_column(String(20), default="org", nullable=False, index=True)
    team_id: Mapped[str | None] = _team_owner_column()
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    body: Mapped[str] = mapped_column(Text, default="", nullable=False)
    runtime: Mapped[str | None] = mapped_column(String(50), default="text", nullable=True)
    signature: Mapped[str | None] = mapped_column(String(255), default="", nullable=True)
    code: Mapped[str | None] = mapped_column(Text, default="", nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    updated_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


# One name per owner: a skill is saved, proposed against and invoked by its name. ``coalesce``
# because NULL owners would never collide.
Index(
    "uq_custom_skills_owner_name",
    CustomSkillModel.org_id,
    CustomSkillModel.scope,
    func.coalesce(CustomSkillModel.user_id, ""),
    func.coalesce(CustomSkillModel.team_id, ""),
    CustomSkillModel.name,
    unique=True,
)


class CustomSkillVersionModel(Base):
    """What a skill held before a change, so a person can put it back. Protected by forced RLS;
    deleting the skill deletes its versions."""

    __tablename__ = "custom_skill_versions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    skill_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("custom_skills.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Orders the versions of one skill (nanoseconds): several changes fall in one second.
    position: Mapped[int] = mapped_column(BigInteger, nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    files: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=list
    )
    # The repository commit the content came from, when it came from one.
    commit: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # What replaced it: sync, import, edit, proposal or restore.
    cause: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class CustomSkillFileModel(Base):
    """A file a skill written here carries, relative to the skill's folder. Protected by forced
    RLS; the skill is the parent, so deleting it deletes its files."""

    __tablename__ = "custom_skill_files"

    skill_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("custom_skills.id", ondelete="CASCADE"), primary_key=True
    )
    path: Mapped[str] = mapped_column(String(1024), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    executable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    updated_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


class ChatLinkModel(Base):
    """Which person on a chat platform (Teams, Mattermost, Discord) a member is. Forced RLS."""

    __tablename__ = "chat_links"
    __table_args__ = (
        UniqueConstraint("org_id", "platform", "member_id", name="uq_chat_links_member"),
    )

    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True
    )
    platform: Mapped[str] = mapped_column(String(16), primary_key=True)
    chat_user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    member_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    chat_user_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    linked_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class ChatLinkCodeModel(Base):
    """A one-time code a member sends the bot to link their chat account; its hash only."""

    __tablename__ = "chat_link_codes"

    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True
    )
    code_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    member_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    expires_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class ChatConversationModel(Base):
    """The session a direct chat without threads continues. Forced RLS."""

    __tablename__ = "chat_conversations"

    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True
    )
    platform: Mapped[str] = mapped_column(String(16), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(64), nullable=False)
    last_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class McpServerEntityModel(Base):
    """Registered external and built-in Model Context Protocol servers."""

    __tablename__ = "mcp_servers"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    scope: Mapped[str] = mapped_column(String(20), default="org", nullable=False, index=True)
    team_id: Mapped[str | None] = _team_owner_column()
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    transport: Mapped[str] = mapped_column(String(50), default="stdio")
    endpoint_or_command: Mapped[str] = mapped_column(Text, nullable=False)
    guidance: Mapped[str] = mapped_column(Text, default="")
    auth_type: Mapped[str] = mapped_column(String(50), default="none")
    encrypted_auth: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=dict, info=sealed(mcp_auth)
    )
    tools: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=list
    )
    status: Mapped[str] = mapped_column(String(50), default="connected")
    last_probed: Mapped[str] = mapped_column(String(100), default="Just now")
    is_builtin: Mapped[bool] = mapped_column(Boolean, default=False)
    # The tools as accepted and what has changed since (``api.services.mcp_review``).
    tool_review: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=dict, server_default="{}"
    )
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    updated_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


class McpMemberTokenModel(Base):
    """One member's encrypted OAuth tokens for an organization MCP server."""

    __tablename__ = "mcp_member_tokens"

    server_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("mcp_servers.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    tokens: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"),
        nullable=False,
        default=dict,
        info=sealed(mcp_member_tokens),
    )
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class AgentPersonaEntityModel(Base):
    """Database entity for custom agent personas."""

    __tablename__ = "agent_personas"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    scope: Mapped[str] = mapped_column(String(20), default="org", nullable=False, index=True)
    team_id: Mapped[str | None] = _team_owner_column()
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    role_title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    system_prompt: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(String(255), nullable=False)
    whitelisted_tools: Mapped[list[str]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=list
    )
    skill_ids: Mapped[list[str]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=list
    )
    knowledge_base_ids: Mapped[list[str]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=list
    )
    icon: Mapped[str] = mapped_column(String(50), default="bot")
    # The sandbox type (``sandbox_catalogue``) the agent runs in; the type holds the image,
    # CPU and memory, so an agent never sets resources of its own.
    sandbox_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    temperature: Mapped[float | None] = mapped_column(Float, nullable=True)
    reasoning_effort: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # The agent's own provider credentials: [{provider, credential_id}]. With
    # ``strict_binding`` a call on any other provider is refused.
    credential_bindings: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=list
    )
    strict_binding: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    sandbox_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    reads_agent_sessions: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    proposes_changes: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    max_turns: Mapped[int | None] = mapped_column(Integer, nullable=True)
    active_tools: Mapped[list[str]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=list
    )
    # The built-in agent this row replaces for the organization (None for an ordinary agent).
    overrides_builtin: Mapped[str | None] = mapped_column(String(64), nullable=True)
    enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    default_permission_mode: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # The external harness the agent runs through (``HarnessSpec`` as a mapping); ``None``: the
    # platform's own loop.
    harness: Mapped[dict[str, Any] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    updated_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


class SubagentConfigEntityModel(Base):
    """Database entity for specialized subagent configs."""

    __tablename__ = "subagent_configs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    role_title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    system_prompt: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    max_turns: Mapped[int] = mapped_column(Integer, default=5)
    whitelisted_tools: Mapped[list[str]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=lambda: ["*"]
    )
    # NULL: the provider's own.
    temperature: Mapped[float | None] = mapped_column(Float, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    tier: Mapped[str] = mapped_column(String(16), default="default", nullable=False)
    disallowed_tools: Mapped[list[str] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    reasoning_effort: Mapped[str | None] = mapped_column(String(16), nullable=True)
    max_cost_usd: Mapped[float] = mapped_column(Float, default=3.0, nullable=False)
    max_wall_seconds: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    isolation: Mapped[str] = mapped_column(String(16), default="none", nullable=False)
    can_ask_user: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    inherit: Mapped[list[str] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    output_schema: Mapped[dict[str, Any] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    updated_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


class SubagentRunModel(Base):
    """A background subagent as a supervised task, leased by the replica running it (forced RLS)."""

    __tablename__ = "subagent_runs"
    __table_args__ = (
        UniqueConstraint("session_id", "subagent_id", name="uq_subagent_runs_child"),
        Index("ix_subagent_runs_active_lease", "status", "lease_expires_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    subagent_id: Mapped[str] = mapped_column(String(64), nullable=False)
    role: Mapped[str] = mapped_column(String(64), nullable=False)
    task: Mapped[str] = mapped_column(Text, nullable=False)
    context: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    background: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    parent_tool_call_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_owner: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    lease_expires_at: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    result: Mapped[dict[str, Any] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class TurnTraceModel(Base):
    """Durable trace of one driver turn: tools, diffs, approvals, tokens.

    A turn inserts a ``running`` row up front and the same row is updated to
    ``completed``/``error`` when the stream ends, so a crash mid-turn leaves a recoverable
    marker rather than silence. Protected by PostgreSQL Row-Level Security (RLS).
    """

    __tablename__ = "turn_traces"
    __table_args__ = (
        Index(
            "ix_turn_traces_running", "owner_instance", postgresql_where=text("status = 'running'")
        ),
        Index(
            "ix_turn_traces_cut_off",
            "ended_at",
            postgresql_where=text("status IN ('interrupted', 'cancelled')"),
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    turn_index: Mapped[int] = mapped_column(Integer, nullable=False)
    started_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    ended_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    reasoning_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Written once, as the turn ends. Until then its calls are ``TurnToolCallModel`` rows.
    tool_calls: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=list
    )
    diff_paths: Mapped[list[str]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=list
    )
    approvals: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=list
    )
    tokens: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=dict
    )
    # Files the user attached to this turn (id, name, mime, size); the bytes stay in the
    # attachments table, the trace only needs to point at them.
    attachments: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=list, server_default="[]"
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The replica running the turn and its latest sign of life. A replica that dies stops
    # beating, so its turns can be recovered by a peer without touching healthy replicas' work.
    owner_instance: Mapped[str | None] = mapped_column(String(64), nullable=True)
    heartbeat_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # How many times this task has been resumed after an interruption, and the replica that
    # claimed the resume of this (interrupted) row, so exactly one replica resumes it.
    resume_attempt: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # When a person asked for the turn to stop: whatever happens to its process, it is not
    # resumed. And the trace of the turn that carried this interrupted one on: from then on its
    # own process, if it was only slow, writes nothing more about it.
    stop_requested_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    continued_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    resumed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The question this turn is paused on while it waits for a person. It lives on the row, not
    # only in a replica's memory, so a restart cannot make the question disappear. Cleared to SQL
    # NULL: a JSON ``null`` reads as a question still open, and the turn is never resumed.
    pending_decision: Mapped[dict[str, Any] | None] = mapped_column(
        JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql"), nullable=True
    )


class TurnToolCallModel(Base):
    """A finished tool call of a turn that has not ended: a row each, so that recording the
    thousandth costs what the first did. Kept when the turn is cut off, and dropped once it ends
    and its trace holds them all. Protected by PostgreSQL Row-Level Security (RLS)."""

    __tablename__ = "turn_tool_calls"
    __table_args__ = (Index("ix_turn_tool_calls_trace", "trace_id", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    trace_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("turn_traces.id", ondelete="CASCADE"), nullable=False
    )
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    call: Mapped[dict[str, Any]] = mapped_column(JSON().with_variant(JSONB, "postgresql"))


class SessionMessageModel(Base):
    """One message of a session's durable LLM transcript.

    Append-only and ordered by ``seq``; unlike ``sessions.conversation_history`` (what the
    cockpit renders) it keeps assistant tool calls and tool results exactly as the model
    saw them, so an agent turn can resume after a restart, a fork or on another replica.
    """

    __tablename__ = "session_messages"
    __table_args__ = (UniqueConstraint("session_id", "seq", name="uq_session_messages_seq"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str | None] = mapped_column(Text, nullable=True)
    tool_calls: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    tool_call_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reasoning: Mapped[str | None] = mapped_column(Text, nullable=True)
    reasoning_blocks: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    # On a user message: which of the person's messages it was logged for, counted from 1 in the
    # conversation (``None``: logged by an older version).
    turn: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SessionCompactionModel(Base):
    """Compaction checkpoints for crash-resilient session rehydration.

    Preserves the compacted conversation (the current request, the summary bridge, the latest
    steps; older versions: without those steps) as of ``boundary_seq`` so that sessions with hundreds of steps can rehydrate instantly
    without losing history or recompacting from scratch. Full raw messages remain in
    ``session_messages``.
    """

    __tablename__ = "session_compactions"
    __table_args__ = (
        UniqueConstraint("session_id", "boundary_seq", name="uq_session_compactions_boundary"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    boundary_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    # model, model_retry or digest (see agent_core.compaction_summary); legacy before 049.
    summary_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="legacy", server_default="legacy"
    )
    compacted_messages: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False
    )
    tokens_before: Mapped[int] = mapped_column(Integer, nullable=False)
    tokens_after: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SessionGoalModel(Base):
    """Goals and safety budgets for autonomous multi-turn continuations.

    Persists the overarching goal, completion status, safety caps (wall time, tokens, cost),
    and execution tallies across automatic turn continuations.
    """

    __tablename__ = "session_goals"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    description: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    max_wall_time_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_total_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    consumed_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    consumed_cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    continuation_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_continuations: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    stop_condition: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    completed_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class SubagentTranscriptModel(Base):
    """Subagent execution transcripts and structured delegation results.

    Persists delegated subagent messages, tool calls, results, changed files,
    artefacts, and token/cost metrics with Row-Level Security.
    """

    __tablename__ = "subagent_transcripts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    subagent_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    role: Mapped[str] = mapped_column(String(64), nullable=False)
    task: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="completed")
    turns_taken: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    tool_calls_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    changed_files: Mapped[list[Any]] = mapped_column(
        JSONB().with_variant(JSON(), "sqlite"), nullable=False, default=list
    )
    artefacts: Mapped[list[Any]] = mapped_column(
        JSONB().with_variant(JSON(), "sqlite"), nullable=False, default=list
    )
    messages: Mapped[list[Any]] = mapped_column(
        JSONB().with_variant(JSON(), "sqlite"), nullable=False, default=list
    )
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    report: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB().with_variant(JSON(), "sqlite"), nullable=True
    )
    model: Mapped[str] = mapped_column(String(255), nullable=False, default="")


class SessionArtifactModel(Base):
    """Durable session artifact deliverables (markdown, diffs, specs, diagrams).

    Stored independently of sandbox pod lifecycles with forced Row-Level Security.
    """

    __tablename__ = "session_artifacts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    artifact_type: Mapped[str] = mapped_column(String(32), nullable=False, default="markdown")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB().with_variant(JSON(), "sqlite"), nullable=False, default=dict
    )
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SessionArtifactVersionModel(Base):
    """Every saved version of a session artifact, so an edit never loses what it replaced.

    Forced Row-Level Security by organization, like the artifacts they belong to.
    """

    __tablename__ = "session_artifact_versions"
    __table_args__ = (UniqueConstraint("artifact_id", "version", name="uq_artifact_version"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    artifact_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("session_artifacts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    session_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SessionWaitModel(Base):
    """Durable session wait requests (timers, background process exits, GitHub CI/reviews).

    Persisted with forced Row-Level Security so wait state and scheduled resumptions
    survive container reboots, crashes, and multi-replica leader handovers.
    """

    __tablename__ = "session_waits"
    __table_args__ = (Index("ix_session_waits_status_deadline", "status", "deadline"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    target: Mapped[str] = mapped_column(String(255), nullable=False)
    deadline: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="waiting")
    wake_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB().with_variant(JSON(), "sqlite"), nullable=False, default=dict
    )
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    claimed_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    completed_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Renewed by the process watching the wait; past it, another one takes the watch over.
    watched_until: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class AttachmentModel(Base):
    """A file uploaded into a session, addressed by its content hash.

    ``sha256`` is indexed so the upload service can dedupe identical bytes within a
    session instead of streaming the same blob twice. RLS scopes every row to its
    ``org_id``, matching the rest of the tenant-owned tables.
    """

    __tablename__ = "attachments"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    mime: Mapped[str] = mapped_column(String(255), nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    workspace_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


class SessionPurgeModel(Base):
    """What a deleted session left behind, until all of it is gone (``session_purge.py``).

    Written in the transaction that deletes the session, whose id it keeps without a foreign key.
    Protected by RLS."""

    __tablename__ = "session_purges"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    session_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # Sandbox ids, ``WorkspaceSnapshot`` fields and ``[sha256, name]`` pairs still to delete.
    workspaces: Mapped[list[str]] = mapped_column(JSON().with_variant(JSONB, "postgresql"))
    snapshots: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql")
    )
    files: Mapped[list[list[str]]] = mapped_column(JSON().with_variant(JSONB, "postgresql"))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    last_error: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    next_attempt_at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)


class SessionFileModel(Base):
    """A file kept with a session: an offloaded tool output or a sandbox-free scratch file."""

    __tablename__ = "session_files"

    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True
    )
    path: Mapped[str] = mapped_column(String(512), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(16), default="output", nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    # Write order for eviction and listing: several writes share one second.
    written_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SessionAgentModel(Base):
    """An agent answered in a session (first and last time): what ``agent_sessions_list`` reads."""

    __tablename__ = "session_agents"
    __table_args__ = (Index("ix_session_agents_agent_last", "agent_id", "last_at"),)

    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True
    )
    agent_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    first_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    last_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class ChangeProposalModel(Base):
    """An agent's staged change to its instructions or a skill, waiting for a person."""

    __tablename__ = "change_proposals"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    agent_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    target_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    target_id: Mapped[str] = mapped_column(String(64), nullable=False)
    target_name: Mapped[str] = mapped_column(String(255), nullable=False)
    summary: Mapped[str] = mapped_column(String(500), nullable=False)
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    base_content: Mapped[str] = mapped_column(Text, nullable=False)
    proposed_content: Mapped[str] = mapped_column(Text, nullable=False)
    edits: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=list
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    session_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True
    )
    requested_by: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decided_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    decision_note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    change_request_url: Mapped[str] = mapped_column(String(500), nullable=False, default="")


class ExternalSourceModel(Base):
    """A repository the organization imports objects (skills) from and keeps them in sync with.

    Owned like every shared object. ``next_sync_at`` doubles as the periodic synchronisation's
    claim token. Protected by forced RLS.
    """

    __tablename__ = "external_sources"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    scope: Mapped[str] = mapped_column(String(20), default="org", nullable=False, index=True)
    user_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    team_id: Mapped[str | None] = _team_owner_column()
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    repository: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    repository_id: Mapped[str] = mapped_column(
        String(32), nullable=False, default="", server_default=""
    )
    ref: Mapped[str] = mapped_column(String(255), nullable=False)
    auth: Mapped[str] = mapped_column(String(16), nullable=False, default="app")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    last_commit: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    last_synced_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    catalogue: Mapped[dict[str, Any] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    next_sync_at: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, index=True)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class ExternalSourceLinkModel(Base):
    """Where an imported object comes from: its source, its folder there and its sync state.

    ``object_id`` is not a foreign key: one table links every kind of object (skills today).
    Protected by forced RLS.
    """

    __tablename__ = "external_source_links"
    __table_args__ = (
        UniqueConstraint("org_id", "kind", "object_id", name="uq_external_source_link_object"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("external_sources.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    object_id: Mapped[str] = mapped_column(String(64), nullable=False)
    path: Mapped[str] = mapped_column(String(1024), nullable=False)
    plugin: Mapped[str | None] = mapped_column(String(120), nullable=True)
    commit: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    document_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    digest: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="synced")
    problem: Mapped[str] = mapped_column(Text, nullable=False, default="")
    deactivated_by_sync: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa_false()
    )
    files: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=list
    )
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class MemoryModel(Base):
    """Deliberately stored long-term knowledge.

    ``embedding`` is the same 1536-dim component ``knowledge_chunks`` uses, so ``recall``
    can reuse the existing pgvector cosine-search helpers. ``last_used_at`` drives decay
    ranking and ``confidence`` lets the writer down-weight uncertain memories.
    ``user_id`` stays nullable so an org-scoped memory needs no single owner.
    """

    __tablename__ = "memories"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    scope: Mapped[str] = mapped_column(String(20), default="user", nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(20), default="fact", nullable=False, index=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    # NULL: no embedding model could read it; recall matches its words.
    embedding: Mapped[Any] = mapped_column(Vector(1536), nullable=True)
    source_session_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True, index=True
    )
    confidence: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    last_used_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # "pending" until an administrator approves it (organization memories an agent wrote).
    status: Mapped[str] = mapped_column(
        String(16), default="active", server_default="active", nullable=False
    )
    replaces_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    replaced_content: Mapped[str | None] = mapped_column(Text, nullable=True)


class SlackWorkspaceModel(Base):
    """Binding of a Slack workspace (team) to the organization that owns it.

    Deliberately not row-level-secured: the lookup happens before any tenant is known (the
    Slack event only carries the team id). Writes go through the admin-only API.
    """

    __tablename__ = "slack_workspaces"

    team_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    bound_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SlackBotModel(Base):
    """One Slack bot of an organization: its own Slack app, agent or router, and policy.

    Tokens are sealed with ``CredentialCipher`` and never leave the API. Protected by RLS; the
    bot manager lists every organization's enabled bots on the schema-owner connection.
    """

    __tablename__ = "slack_bots"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    bot_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True, info=sealed(whole))
    app_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True, info=sealed(whole))
    bot_token_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    app_token_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Discovered with auth.test when the tokens are saved.
    team_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    team_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    bot_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    app_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    handle: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # The bot's slash command; NULL names it after the handle.
    slash_command: Mapped[str | None] = mapped_column(String(32), nullable=True)
    agent_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    response_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="thread")
    respond_in_dms: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    listen_channels: Mapped[list[str]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=list
    )
    private_reaction: Mapped[str] = mapped_column(
        String(64), nullable=False, default="white_check_mark"
    )
    # The router (classifier agent, routes, dismiss, fallback); NULL answers with ``agent_id``.
    router: Mapped[dict[str, Any] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    # Overrides of the organization's ``slack`` settings, key by key.
    policy: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=dict
    )
    # The latest report of the replica that connects the bot (``services/slack_bot_status.py``).
    connection_status: Mapped[dict[str, Any] | None] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=True
    )
    # The Slack app's OAuth client, for members connecting their own Slack accounts; the
    # secret is sealed like the tokens and leaves only as a fingerprint.
    oauth_client_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    oauth_client_secret_encrypted: Mapped[str | None] = mapped_column(
        Text, nullable=True, info=sealed(whole)
    )
    oauth_client_secret_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SlackPrivateThreadModel(Base):
    """The private session a thread of a requester's direct messages runs.

    A stop or a reply in that thread carries only the DM channel and thread, so this row names
    the session (and the channel thread it was asked in). Protected by RLS.
    """

    __tablename__ = "slack_private_threads"

    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True
    )
    dm_channel_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    dm_thread_ts: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    slack_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    origin_channel_id: Mapped[str] = mapped_column(String(64), nullable=False)
    origin_thread_ts: Mapped[str] = mapped_column(String(64), nullable=False)
    origin_channel_type: Mapped[str] = mapped_column(String(20), nullable=False, default="channel")
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SlackRouteDecisionModel(Base):
    """What a bot's router decided for one message, for the decision log. Protected by RLS."""

    __tablename__ = "slack_route_decisions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    bot_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("slack_bots.id", ondelete="CASCADE"), nullable=False
    )
    channel_id: Mapped[str] = mapped_column(String(64), nullable=False)
    thread_ts: Mapped[str] = mapped_column(String(64), nullable=False)
    slack_user_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    excerpt: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # What the classifier answered, and the route that applied after threshold and fallback.
    route: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    applied: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    model: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (Index("ix_slack_route_decisions_bot_time", "bot_id", "created_at"),)


class MissionModel(Base):
    """An agent run the platform starts on its own: triggers, agent, instructions, deliveries.

    Owned like every shared object (``scope``, ``user_id``, ``team_id``). ``next_run_at`` is the
    earliest firing of its schedule triggers and doubles as the scheduler's claim token.
    Protected by forced RLS.
    """

    __tablename__ = "missions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    scope: Mapped[str] = mapped_column(String(20), default="user", nullable=False, index=True)
    user_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    team_id: Mapped[str | None] = _team_owner_column()
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    instructions: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # [{source, filter: {repositories, labels, branches, topics}, schedule, timezone}]
    triggers: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=list
    )
    # [{kind, bot_id, channel, url, output_schema, optional, check_name}]; a webhook's secret is
    # in ``secrets``.
    deliveries: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=list
    )
    # Sealed secrets: {"inbound": ..., "webhook": ...} (CredentialCipher), never returned.
    secrets: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"),
        nullable=False,
        default=dict,
        info=sealed(keys("inbound", "webhook")),
    )
    webhook_fingerprint: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    agent_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    permission_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    model_tier: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    sandbox_type: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # Empty: the organization's network access; ``trusted``: the trusted preset for its runs.
    network_access: Mapped[str] = mapped_column(
        String(16), nullable=False, default="", server_default=""
    )
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="work")
    auto_fix: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # ["owner/name", ...]: the repositories the runs work in.
    git_repos: Mapped[list[str]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=list
    )
    git_branch: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # Review missions: every run reviews the whole pull request.
    full_review: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # [{name, command}]: run by the platform on a pull request's head before the agent starts.
    pre_checks: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=list
    )
    # The Slack channels the mission is bound to (``SlackBinding`` dicts); written only by
    # binding from a channel.
    slack_bindings: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=list
    )
    # [{server_id, required}]: the MCP servers whose credentials each run's caller provides.
    caller_servers: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=list
    )
    github_write: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    run_as: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # The built-in mission, until someone changes its triggers.
    follows_deployment: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa_false()
    )
    next_run_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    last_run_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_session_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class MissionRunModel(Base):
    """One run of a mission: what started it, its session, how its deliveries went. Forced RLS."""

    __tablename__ = "mission_runs"
    __table_args__ = (Index("ix_mission_runs_mission_started", "mission_id", "started_at"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    mission_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("missions.id", ondelete="CASCADE"), nullable=False
    )
    session_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(40), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # The item the run is about, for the deliveries that post on it.
    item: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=dict
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="running", index=True)
    deliveries: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=list
    )
    started_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    finished_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Why the run failed (the turn's error as a person reads it) and its ``TurnErrorKind``.
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # What a ``caller`` delivery handed back, and the member who asked for the run.
    result: Mapped[dict[str, Any] | None] = mapped_column(
        JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql"), nullable=True
    )
    caller_user_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")


class MissionDeliveryModel(Base):
    """A run's result waiting to be posted (Slack, a webhook, GitHub): stored before any attempt,
    each attempt claimed by moving its due time, so a restart or another replica loses none and
    sends none twice. Forced RLS."""

    __tablename__ = "mission_deliveries"
    __table_args__ = (Index("ix_mission_deliveries_due", "status", "next_attempt_at"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    run_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("mission_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=dict
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    last_error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class MissionDelayedRunModel(Base):
    """An event a mission took whose run waits: for its trigger's delay (``due_at``), or for
    another run to end (``queued_at``). The row goes in the transaction that records the run, so a
    restart loses none and another replica starts none twice. Forced RLS."""

    __tablename__ = "mission_delayed_runs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    mission_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("missions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # The ``TriggerEvent`` the run is about, as it was received.
    event: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=dict
    )
    # Who the run acts as when the mission names nobody (the event's author).
    fallback_owner: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    due_at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # A run that waits for another to end: the session it will work in, and its place (epoch
    # nanoseconds); 0 for one that waits for a time.
    session_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", server_default=""
    )
    queued_at: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )


class MissionRunCredentialModel(Base):
    """The values a run's caller supplied for its MCP servers, each sealed (``CredentialCipher``),
    kept until the run ends. Forced RLS."""

    __tablename__ = "mission_run_credentials"

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    mission_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("missions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # {server id: {"endpoint": ..., "values": {name: sealed}}}
    sealed: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"),
        nullable=False,
        default=dict,
        info=sealed(caller_values),
    )
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class LiveRunModel(Base):
    """A live mission run's connection (``LiveRun``), from its ticket on. Forced RLS."""

    __tablename__ = "mission_live_runs"

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    mission_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("missions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    state: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    # The rest of the ``LiveRun``: its tools, options, token hashes and pending event.
    details: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=dict
    )
    seen_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    changed_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class LiveCallModel(Base):
    """What the agent asked of a live run's caller, and the answer. Forced RLS."""

    __tablename__ = "mission_live_calls"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    run_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("mission_live_runs.run_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    arguments: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=dict
    )
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    output: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_error: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SessionTemplateModel(Base):
    """A reusable way to start a session; ``user_id`` NULL means organization-wide."""

    __tablename__ = "session_templates"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Owner: ``user`` (``user_id``), ``team`` (``team_id``) or ``org``.
    scope: Mapped[str] = mapped_column(String(20), nullable=False, default="user")
    team_id: Mapped[str | None] = _team_owner_column()
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    agent_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    git_repo: Mapped[str | None] = mapped_column(String(255), nullable=True)
    git_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    permission_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SandboxProcessModel(Base):
    """A background process a session started in its sandbox."""

    __tablename__ = "sandbox_processes"

    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True
    )
    process_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    command: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    started_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    ended_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SandboxCatalogueModel(Base):
    """An image an organization offers for sessions, with what it can do."""

    __tablename__ = "sandbox_catalogue"
    __table_args__ = (UniqueConstraint("org_id", "name", name="uq_sandbox_catalogue_org_name"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    image: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    capabilities: Mapped[list[str]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=list
    )
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    profile: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    cpu_limit: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    memory_limit: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    disk_size: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    release_after_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # A team's own type (its members' sessions and its agents only); NULL: the organization's.
    team_id: Mapped[str | None] = _team_owner_column()
    # [{name, value, secret}]; a secret's value is sealed with the credential cipher.
    env: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"),
        nullable=False,
        default=list,
        info=sealed(sandbox_env),
    )


class GithubWatchModel(Base):
    """A session following a repository's pull request (or branch) for GitHub events."""

    __tablename__ = "github_watches"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    repo: Mapped[str] = mapped_column(String(200), nullable=False)
    pr_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    wake: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    wakes_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Events that arrived while the agent was not asked to wake: shown to it on its next turn.
    pending_events: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=list
    )
    # "<sha>:<passed|failed>" of the CI result the session was last told.
    ci_reported: Mapped[str] = mapped_column(
        String(96), nullable=False, default="", server_default=""
    )
    # The head the pull request was last seen at, and the one a conflict was reported at.
    head_seen: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", server_default=""
    )
    conflict_reported: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", server_default=""
    )


class GithubInstallationModel(Base):
    """A GitHub App installation mapped to the organization that may use it.

    Not row-level-secured, like ``slack_workspaces``: the installation id arrives on a GitHub
    redirect before any tenant is known. Writes go through the admin-only, state-signed flow.
    """

    __tablename__ = "github_installations"

    installation_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    account_login: Mapped[str] = mapped_column(String(255), nullable=False)
    bound_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SlackWorkspaceQuotaModel(Base):
    """Per-workspace caps and counters for the unauthenticated Slack path.

    ``team_id`` is the natural key (one row per Slack workspace). The ``*_cap`` columns hold
    the configured limits; the remaining counters and ``hour_window_start`` are the mutable
    state the pre-dispatch quota check reads and updates.
    """

    __tablename__ = "slack_workspace_quotas"

    team_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    turns_per_hour: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_concurrent_sessions: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    turns_this_hour: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    hour_window_start: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    updated_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


class AuditEventModel(Base):
    """Durable governance audit event.

    One row per tool execution, approval request/decision, model call, credential change
    and settings mutation, so "who ran what, when, with what result" is answerable after
    the fact. ``approved_by`` carries the approver attribution the spec's approval trail
    requires. ``redacted``/``redaction_count`` are the durable marker that a
    redaction happened, without ever storing the removed value. Protected by RLS.
    """

    __tablename__ = "audit_events"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    actor_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    session_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    event_type: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    tool_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    risk_level: Mapped[str | None] = mapped_column(String(20), nullable=True)
    approved_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    result_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    redacted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    redaction_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), default=dict
    )


# Indexes for rapid tenant lookups
Index("ix_sessions_org_created", SessionModel.org_id, SessionModel.created_at.desc())
Index(
    "ix_turn_traces_session_turn",
    TurnTraceModel.session_id,
    TurnTraceModel.turn_index,
)
Index("uq_org_settings_domain", OrgSettingModel.org_id, OrgSettingModel.domain, unique=True)
Index("uq_user_settings_domain", UserSettingModel.user_id, UserSettingModel.domain, unique=True)
Index(
    "ix_custom_skills_org_user",
    CustomSkillModel.org_id,
    CustomSkillModel.user_id,
    CustomSkillModel.name,
)
Index(
    "ix_mcp_servers_org_user",
    McpServerEntityModel.org_id,
    McpServerEntityModel.user_id,
    McpServerEntityModel.name,
)
Index("ix_knowledge_chunks_kb", KnowledgeChunkModel.kb_id, KnowledgeChunkModel.chunk_index)
# Dedupe point for uploads: the same bytes in one session must map to one stored blob.
Index(
    "uq_attachments_session_sha256",
    AttachmentModel.session_id,
    AttachmentModel.sha256,
    unique=True,
)
Index(
    "ix_memories_org_user_scope",
    MemoryModel.org_id,
    MemoryModel.user_id,
    MemoryModel.scope,
)
# Admin audit listing and the retention sweep both scan one org newest-first over
# (created_at, id); the composite index keeps that a keyset lookup, not a sort.
Index(
    "ix_audit_events_org_created",
    AuditEventModel.org_id,
    AuditEventModel.created_at.desc(),
    AuditEventModel.id.desc(),
)


class SessionEventCounterModel(Base):
    """Per-session event sequence shared by every API replica.

    Replicas publishing events for the same session must agree on ordering, so the next
    sequence number comes from this row. It holds only an opaque session id and a counter -
    no tenant data - and is read before a tenant context exists, so it has no row-level
    security.
    """

    __tablename__ = "session_event_counters"

    session_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    last_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)


class RelayedDecisionModel(Base):
    """A person's approval or answer on its way to the replica running their turn.

    It lives for seconds: that replica deletes it as it takes it, or the replica that sent it
    deletes it to say it never will be. Protected by RLS.
    """

    __tablename__ = "relayed_decisions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    body: Mapped[dict[str, Any]] = mapped_column(JSON().with_variant(JSONB, "postgresql"))
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class UsageEventModel(Base):
    """One model call's tokens and cost: the persisted usage ledger.

    Budgets, dashboards and the Slack workspace spend are all computed from these rows, so they
    survive restarts and agree across replicas. Written once; past ``usage_detail_months`` the
    calls of a day are summed up into fewer rows. Protected by RLS.
    """

    __tablename__ = "usage_events"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Not a foreign key: shared Slack threads are billed to a synthetic member
    # ("slack_global") that has no users row.
    user_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    session_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    model: Mapped[str] = mapped_column(String(255), nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_creation_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    key_source: Mapped[str] = mapped_column(String(16), nullable=False, default="platform")
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    # Attribution (rows from before it are reported as "unattributed").
    agent_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    credential_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    turn_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    subagent_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    call_role: Mapped[str | None] = mapped_column(String(64), nullable=True)
    requester_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    estimated: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa_false())
    # NULL: one call. Else the row sums up that many of one day (``services/usage_rollup.py``).
    daily_calls: Mapped[int | None] = mapped_column(Integer, nullable=True)


class SpendLimitModel(Base):
    """A spend limit on a subject over a period. Forced RLS.

    ``subject_kind``: ``org`` (no subject), ``member`` (a member, or every member when
    ``subject_id`` is NULL), ``agent``, ``agent_member`` (an agent for one member in
    ``member_id``, or for each member when NULL) or ``slack_workspace`` (a Slack team id).
    """

    __tablename__ = "spend_limits"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    subject_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    subject_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    member_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    period: Mapped[str] = mapped_column(String(16), nullable=False)
    amount_usd: Mapped[float] = mapped_column(Float, nullable=False)
    mode: Mapped[str] = mapped_column(String(8), nullable=False, default="block")
    warn_at_percent: Mapped[int] = mapped_column(Integer, nullable=False, default=80)
    # A default-for-each row marked as a ceiling: an explicit row may only lower it.
    is_ceiling: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # The team that owns the limit (its administrators manage it); NULL: the organization's.
    # It goes with its team.
    team_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("teams.id", ondelete="CASCADE"), nullable=True, index=True
    )
    created_by: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )
    updated_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


class SpendCounterModel(Base):
    """Spent and reserved dollars of one limit, for one subject, in one window. Forced RLS.

    Calendar periods have one row per window; rolling periods one per hour, summed over the
    window; ``session`` and ``turn`` one per session or turn (window 0).
    """

    __tablename__ = "spend_counters"

    limit_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("spend_limits.id", ondelete="CASCADE"), primary_key=True
    )
    subject_key: Mapped[str] = mapped_column(String(200), primary_key=True)
    window_start: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    spent_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    reserved_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)


class SpendReservationModel(Base):
    """An estimate set aside before a call; a sweeper releases those whose call never settled."""

    __tablename__ = "spend_reservations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    amount_usd: Mapped[float] = mapped_column(Float, nullable=False)
    # [[limit_id, subject_key, window_start], ...]
    counters: Mapped[list[Any]] = mapped_column(JSON().with_variant(JSONB, "postgresql"))
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)


class AgentGrantModel(Base):
    """Who may use an organization agent. No rows: every member (not guests). Forced RLS.

    ``principal_kind``: ``everyone``, ``member`` (``principal_id`` = user id), ``role``
    (``principal_id`` = role name) or ``guests`` (Slack guests and guest tokens).
    """

    __tablename__ = "agent_grants"
    __table_args__ = (
        UniqueConstraint(
            "agent_id", "principal_kind", "principal_id", name="uq_agent_grants_principal"
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    agent_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    principal_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    principal_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


Index(
    "ix_usage_events_org_agent_created",
    UsageEventModel.org_id,
    UsageEventModel.agent_id,
    UsageEventModel.created_at,
)


class WebhookDeliveryModel(Base):
    """A webhook delivery already handled: the unique key makes every replica start its
    session once. Rows older than a day are deleted by the retention job. RLS-protected."""

    __tablename__ = "webhook_deliveries"
    __table_args__ = (
        UniqueConstraint("org_id", "source", "delivery_id", name="uq_webhook_deliveries"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source: Mapped[str] = mapped_column(String(40), nullable=False)
    delivery_id: Mapped[str] = mapped_column(String(128), nullable=False)
    # ``starting`` until what the delivery starts has started: one that stays so may be taken again.
    state: Mapped[str] = mapped_column(
        String(16), nullable=False, default="started", server_default="started"
    )
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False, index=True
    )


class OutboundWebhookModel(Base):
    """An organization's URL that receives signed outcome reports. ``secret_encrypted`` is
    sealed with ``CredentialCipher``; only its fingerprint leaves the platform. RLS-protected."""

    __tablename__ = "outbound_webhooks"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    url: Mapped[str] = mapped_column(Text, nullable=False)
    events: Mapped[list[str]] = mapped_column(default=list, nullable=False)
    secret_encrypted: Mapped[str] = mapped_column(Text, nullable=False, info=sealed(whole))
    secret_fingerprint: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    description: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


class OutboundDeliveryModel(Base):
    """One report to send to an outbound webhook, kept until it is delivered or given up, so a
    restart loses none; replicas claim due rows. RLS-protected."""

    __tablename__ = "outbound_deliveries"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    webhook_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("outbound_webhooks.id", ondelete="CASCADE"), nullable=False
    )
    event: Mapped[str] = mapped_column(String(40), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(default=dict, nullable=False)
    # pending, delivered, failed (gave up after the last attempt).
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    last_error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False
    )


class OpenPageModel(Base):
    """When a page of a person's was last connected, to any replica (``services/open_pages.py``).
    RLS-protected."""

    __tablename__ = "open_pages"

    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    seen_at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)


class InputRequestModel(Base):
    """An approval or a question that waits for a person, and the direct message that carries it
    to them (``services/input_requests.py``). Deleted with the wait. RLS-protected."""

    __tablename__ = "input_requests"
    __table_args__ = (Index("ix_input_requests_state", "state", "opened_at"),)

    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True
    )
    # Not a foreign key: a deleted session's message must still be closed.
    session_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    gate_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False, default="", server_default="")
    # waiting, sent (``channel`` and ``message_ts`` name the message), or skipped.
    state: Mapped[str] = mapped_column(
        String(16), nullable=False, default="waiting", server_default="waiting"
    )
    # approved, rejected or answered, once it is.
    outcome: Mapped[str] = mapped_column(String(16), nullable=False, default="", server_default="")
    opened_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # The replica that set it last posts or closes the message.
    tried_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    channel: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    message_ts: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", server_default=""
    )


class OpenedPullRequestModel(Base):
    """A pull request the agent opened, for whom, and how it ended
    (``services/pull_request_results.py``). It outlives its session, mission and agent.
    RLS-protected."""

    __tablename__ = "opened_pull_requests"
    __table_args__ = (
        UniqueConstraint("org_id", "forge", "repository", "number", name="uq_opened_pull_requests"),
        Index("ix_opened_pull_requests_opened", "org_id", "opened_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    forge: Mapped[str] = mapped_column(String(16), nullable=False)
    repository: Mapped[str] = mapped_column(String(255), nullable=False)
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    session_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    mission_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    agent_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # open, merged or closed.
    state: Mapped[str] = mapped_column(
        String(16), nullable=False, default="open", server_default="open"
    )
    opened_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    closed_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class CodeEmbeddingModel(Base):
    """The embedding of one code chunk, by its content hash and the embedding model: code search
    reuses it for an unchanged chunk in any session of the organization. RLS-protected."""

    __tablename__ = "code_embeddings"
    __table_args__ = (
        UniqueConstraint("org_id", "model", "content_hash", name="uq_code_embeddings"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    model: Mapped[str] = mapped_column(String(255), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    embedding: Mapped[Any] = mapped_column(Vector(1536), nullable=False)
    created_at: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time()), nullable=False, index=True
    )
    # Refreshed about once a day while the chunk is searched. Not indexed: an update that changes
    # no indexed column leaves the vector and the indexes alone.
    last_used_at: Mapped[int] = mapped_column(
        BigInteger,
        default=lambda: int(time.time()),
        server_default=text("(extract(epoch FROM now()))::bigint"),
        nullable=False,
    )
