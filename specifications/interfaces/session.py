"""
Interface definitions for Session State & Persistence Models.
Defines the structure of sessions stored in PostgreSQL.
"""

import base64
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal

from .chat import SHARED_SLACK_GUEST, guest_platform
from .llm import ChatMessage
from .sandbox import SandboxStatus


class SessionSource(str, Enum):
    WEB_UI = "web_ui"
    SLACK = "slack"
    GITHUB_WEBHOOK = "github_webhook"
    CLI = "cli"
    SCHEDULED = "scheduled"
    # Microsoft Teams or Mattermost (``metadata.chat_platform``).
    CHAT = "chat"
    # A sandbox opened through the sandbox MCP by an agent that runs elsewhere: tool calls only,
    # no model of the platform's (see ``specifications/interfaces/sandbox_mcp.py``).
    MCP = "mcp"


@dataclass
class SessionRecord:
    session_id: str
    tenant_org_id: str
    tenant_user_id: str
    title: str
    source: SessionSource = SessionSource.WEB_UI
    created_at: int = field(default_factory=lambda: int(time.time()))
    updated_at: int = field(default_factory=lambda: int(time.time()))
    sandbox_status: SandboxStatus = SandboxStatus.NON_EXISTENT
    container_image: str | None = None
    git_repo: str | None = None
    git_branch: str | None = None
    conversation_history: list[ChatMessage] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    is_shared: bool = False
    collaborators: list[str] = field(default_factory=list)
    checklist: list[dict[str, Any]] = field(default_factory=list)
    # Sidebar ergonomics: pinning floats a session to the top of the
    # sidebar, archiving hides it from the default listing.
    is_pinned: bool = False
    is_archived: bool = False
    is_processing: bool = False
    # Whether ``conversation_history`` was read. A record read without it can be saved: its
    # empty list is not the conversation, and never replaces the stored one.
    history_read: bool = True


# The reasoning efforts a person may choose for a session (metadata key ``reasoning_effort``) or
# for one turn; "none" switches reasoning off. A turn's own choice wins over the session's.
SESSION_REASONING_EFFORTS: tuple[str, ...] = ("none", "minimal", "low", "medium", "high")
SESSION_REASONING_EFFORT_KEY = "reasoning_effort"
# The teams a session is shared with (session metadata, a list of team ids): their members open
# and write in it like collaborators, for as long as they are in the team.
SHARED_TEAMS_KEY = "shared_teams"


def shared_teams_of(metadata: object) -> tuple[str, ...]:
    """The teams a session's metadata shares it with."""
    raw = metadata.get(SHARED_TEAMS_KEY) if isinstance(metadata, dict) else None
    return tuple(str(team) for team in raw) if isinstance(raw, list) else ()


# The team that owns a session (session metadata, a team id): the team whose mission it is a run
# of. Its administrators have an administrator's rights on it. Written by the platform only; being
# shared with a team (``shared_teams``) opens a session to its members and gives no such right.
OWNING_TEAM_KEY = "mission_team"


def owning_team_of(metadata: object) -> str | None:
    """The team that owns a session with this metadata, if one does."""
    team = metadata.get(OWNING_TEAM_KEY) if isinstance(metadata, dict) else None
    return str(team) if team else None


# A session whose agent uses credentials its caller supplied (session metadata, written by the
# platform only): ``{"readers": [user ids], "running": bool}``. Besides administrators (the
# organization's, and the owning team's) and its owner, only ``readers`` may read it, and it is
# never shared. While ``running``, nobody steers it: whoever wrote in it would act with the
# caller's credentials.
RESTRICTED_KEY = "restricted"


@dataclass(frozen=True)
class Restriction:
    readers: tuple[str, ...]
    running: bool


def restriction_of(metadata: object) -> Restriction | None:
    raw = metadata.get(RESTRICTED_KEY) if isinstance(metadata, dict) else None
    if not isinstance(raw, dict):
        return None
    return Restriction(tuple(str(r) for r in raw.get("readers") or ()), bool(raw.get("running")))


# How the sidebar splits what a person can see (``list_sessions_page(view=...)``): ``personal``
# their own sessions, ``team`` the other sessions of their teams (a team mission's runs), and
# ``shared`` everything else shared with them or the organization; ``all`` is every one.
SessionListView = Literal["all", "personal", "team", "shared"]
SESSION_LIST_VIEWS: tuple[SessionListView, ...] = ("all", "personal", "team", "shared")
# The session metadata key a mission run carries (``api.services.mission_records``).
MISSION_RUN_KEY = "mission_id"
# The Slack channels the run's mission is bound to (``SlackBinding`` dicts), written by the
# platform at each run; clients cannot set it (it is not client-patchable metadata).
SLACK_BINDINGS_KEY = "slack_bindings"
# What the person behind each turn may do (session metadata, written as every turn starts; see
# ``api.turns.limits``): ``{"last": author, "recent": [{"author", "overlay", "sole"}, ...]}``, one
# entry per author, the newest last (a list: JSONB does not keep the order of an object's keys).
TURN_LIMITS_KEY = "turn_limits"


def turn_author(record: SessionRecord) -> str | None:
    """The member or guest whose request the session's latest turn is: who may answer what it
    asks. One nobody asked for is its owner's; None when the session does not say."""
    limits = record.metadata.get(TURN_LIMITS_KEY) if isinstance(record.metadata, dict) else None
    if not isinstance(limits, dict) or "last" not in limits:
        return None
    return str(limits["last"]) or record.tenant_user_id


# Who releases before ``turn_limits`` noted as asking the latest turn from a chat: their id on that
# platform (Slack; Teams, Mattermost and Discord).
_EARLIER_REQUESTER_KEYS = ("slack_turn_requester", "chat_requester")
# How every chat platform's message starts, and nothing sent from the web app does.
SPEAKER_PREFIX = "[Speaker: "


@dataclass(frozen=True)
class EarlierRequester:
    chat_user_id: str
    # Who wrote from the web app since: the requester answers only when that is them.
    then_member: str | None = None


def earlier_requester(record: SessionRecord) -> EarlierRequester | None:
    """Who asked the latest turn of a session that has run none since the upgrade to
    ``turn_limits``; ``record`` needs its history. It says whose answer or stop counts, and never
    what a turn may do: that stays unknown, so the strictest."""
    metadata = record.metadata if isinstance(record.metadata, dict) else {}
    # A fork made then still names its original's requester.
    if turn_author(record) is not None or FORKED_FROM_KEY in metadata:
        return None
    noted = [str(metadata[key]) for key in _EARLIER_REQUESTER_KEYS if metadata.get(key)]
    if not noted:
        return None
    for message in reversed(record.conversation_history):
        if message.role != "user":
            continue
        if str(message.content or "").startswith(SPEAKER_PREFIX):
            break
        author = message.author_user_id or record.tenant_user_id
        # Unprefixed and in a guest's name: the platform wrote it (an event, a goal carrying
        # on), since a guest cannot sign in to write from the web app.
        if author != SHARED_SLACK_GUEST and guest_platform(author) is None:
            return EarlierRequester(noted[0], author)
    return EarlierRequester(noted[0])


def who_may_stop(record: SessionRecord) -> tuple[str, ...]:
    """Whose word stops the session's latest turn from a chat platform: its author's. Work nobody
    asked for (a pull request's events) goes on from what someone asked: it is also theirs to
    stop, since the owner may be a shared thread's guest, who is nobody."""
    author = turn_author(record)
    if author is None:
        return ()
    limits = record.metadata[TURN_LIMITS_KEY]
    if limits["last"]:
        return (author,)
    asked = [str(e.get("author") or "") for e in limits.get("recent") or [] if isinstance(e, dict)]
    return (author, *[a for a in asked if a][-1:])


def is_shared_mission_run(metadata: object) -> bool:
    """A run of a team's or the organization's mission: their work, even though its session
    belongs to the person who created the mission."""
    if not isinstance(metadata, dict) or not metadata.get(MISSION_RUN_KEY):
        return False
    return (
        bool(shared_teams_of(metadata) or owning_team_of(metadata))
        or metadata.get("is_shared") is True
    )


def session_list_view(
    owner_user_id: str, metadata: object, viewer_user_id: str, viewer_teams: Sequence[str]
) -> SessionListView:
    """Which view a session the viewer can see falls in (never ``all``)."""
    if owner_user_id == viewer_user_id and not is_shared_mission_run(metadata):
        return "personal"
    if {*shared_teams_of(metadata), owning_team_of(metadata)} & set(viewer_teams):
        return "team"
    return "shared"


def session_reasoning_effort(metadata: dict[str, Any] | None) -> str | None:
    """The reasoning effort saved on a session, or None when it follows the agent and organization."""
    value = (metadata or {}).get(SESSION_REASONING_EFFORT_KEY)
    return value if isinstance(value, str) and value in SESSION_REASONING_EFFORTS else None


@dataclass(frozen=True)
class SessionCursor:
    """The keyset position of a session in ``(updated_at, session_id)`` order.

    Both fields are carried because ``updated_at`` alone is not unique — many sessions
    can share a second — so pagination must fall through to the immutable id to stay
    skip-free and duplicate-free across pages.
    """

    updated_at: int
    session_id: str


@dataclass
class SessionPage:
    """One keyset page of sessions plus the cursor that continues after it."""

    records: list[SessionRecord] = field(default_factory=list)
    next_cursor: str | None = None


def encode_session_cursor(cursor: SessionCursor) -> str:
    """Encode a keyset position as a URL-safe, opaque cursor token."""
    raw = f"{cursor.updated_at}:{cursor.session_id}".encode()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_session_cursor(token: str) -> SessionCursor:
    """Decode a cursor token, raising ``ValueError`` when it is malformed.

    A malformed cursor is a client error, never a silent fallback to page one: silently
    resetting would make a paging loop repeat the first page forever.
    """
    padding = "=" * (-len(token) % 4)
    try:
        raw = base64.urlsafe_b64decode(token + padding).decode("utf-8")
        updated_at_text, _, session_id = raw.partition(":")
        return SessionCursor(updated_at=int(updated_at_text), session_id=session_id)
    except (ValueError, UnicodeDecodeError) as err:
        raise ValueError(f"Invalid session cursor: {token!r}") from err


class SessionStoreProtocol(ABC):
    """Contract for persisting and retrieving session states from PostgreSQL."""

    @abstractmethod
    async def create_session(self, record: SessionRecord) -> None:
        """Persists a new session record."""
        pass

    @abstractmethod
    async def get_session(
        self,
        session_id: str,
        tenant_org_id: str | None = None,
        *,
        include_history: bool = True,
    ) -> SessionRecord | None:
        """Retrieves a session record by its unique ID.

        ``tenant_org_id`` scopes the read to one organization where the store enforces tenancy
        (row-level security); a store that keeps one process-wide dict ignores it.
        ``include_history=False`` leaves ``conversation_history`` empty: a read of who may see
        the session or where it stands need not load a transcript that can run to megabytes.
        ``history_read`` is then false, and saving the record keeps the stored conversation.
        """
        pass

    @abstractmethod
    async def update_session(self, record: SessionRecord) -> None:
        """Updates session conversation history and metadata."""
        pass

    async def mutate_session(
        self,
        session_id: str,
        tenant_org_id: str,
        mutate: Callable[[SessionRecord], None],
    ) -> SessionRecord | None:
        """Apply ``mutate`` to the stored record and save it, atomically where the store can.

        Read-modify-write through ``get_session`` + ``update_session`` loses updates when two
        writers overlap (a turn appending its answer while the title task renames the
        session: the later write restores the earlier read). Stores that can serialise per
        session override this (PostgreSQL does, under a row lock); ``mutate`` must therefore
        be synchronous and quick. Returns the saved record, or ``None`` if there is none. A store
        may read the conversation only when ``mutate`` does: a caller that wants it from the
        returned record reads it in ``mutate``.
        """
        record = await self.get_session(session_id)
        if record is None:
            return None
        mutate(record)
        await self.update_session(record)
        return record

    @abstractmethod
    async def list_sessions(
        self,
        tenant_org_id: str,
        tenant_user_id: str | None = None,
        limit: int = 50,
    ) -> list[SessionRecord]:
        """Lists active and past sessions for a tenant."""
        pass

    @abstractmethod
    async def find_sessions(
        self,
        tenant_org_id: str,
        source: str,
        metadata: Mapping[str, str],
        *,
        is_processing: bool | None = None,
        updated_since: int = 0,
        limit: int = 50,
    ) -> list[SessionRecord]:
        """The latest sessions of ``source`` whose metadata holds each of these texts, without
        their conversation: how a chat platform finds a person's or a channel's threads."""
        pass

    @abstractmethod
    async def list_sessions_page(
        self,
        tenant_org_id: str,
        *,
        tenant_user_id: str | None = None,
        visible_to_user_id: str | None = None,
        include_archived: bool = False,
        query: str | None = None,
        limit: int = 50,
        cursor: SessionCursor | None = None,
        visible_to_teams: Sequence[str] = (),
        administered_teams: Sequence[str] = (),
        view: SessionListView = "all",
    ) -> SessionPage:
        """Lists one keyset page of sessions, newest ``(updated_at, session_id)`` first.

        ``visible_to_user_id`` applies the non-admin access rule (owner, shared, collaborator,
        shared with one of ``visible_to_teams``, the person's teams, or owned by one of
        ``administered_teams``, those they administer); ``tenant_user_id`` is
        an exact owner filter an admin may request. With ``visible_to_user_id``, ``view``
        keeps the sessions :func:`session_list_view` puts in that view for that person.
        ``query`` is a case-insensitive substring match on the title.
        """
        pass

    @abstractmethod
    async def set_session_flags(
        self,
        session_id: str,
        tenant_org_id: str,
        *,
        is_pinned: bool | None = None,
        is_archived: bool | None = None,
    ) -> SessionRecord | None:
        """Update the pin/archive flags of one session, returning the updated record."""
        pass

    @abstractmethod
    async def delete_session(self, session_id: str, tenant_org_id: str | None = None) -> bool:
        """Deletes a session record by its unique ID (scoped like ``get_session``)."""
        pass


class GoalStatus(str, Enum):
    ACTIVE = "active"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    PAUSED = "paused"


@dataclass
class SessionGoal:
    """Overarching goal and safety budgets for autonomous multi-turn continuations."""

    id: str
    session_id: str
    tenant_org_id: str
    description: str
    status: GoalStatus = GoalStatus.ACTIVE
    max_wall_time_seconds: int | None = None
    max_total_tokens: int | None = None
    max_cost_usd: float | None = None
    consumed_tokens: int = 0
    consumed_cost_usd: float = 0.0
    continuation_count: int = 0
    max_continuations: int = 10
    stop_condition: str | None = None
    created_at: int = field(default_factory=lambda: int(time.time()))
    updated_at: int = field(default_factory=lambda: int(time.time()))
    completed_at: int | None = None


class GoalStoreProtocol(ABC):
    """Storage protocol for autonomous session goals and safety budgets."""

    @abstractmethod
    async def create_goal(self, goal: SessionGoal) -> None:
        """Persist the session's goal, replacing the one it had."""
        pass

    @abstractmethod
    async def get_goal(self, session_id: str, tenant_org_id: str) -> SessionGoal | None:
        """Get the active goal for a session, if any."""
        pass

    @abstractmethod
    async def mutate_goal(
        self, session_id: str, tenant_org_id: str, mutate: Callable[[SessionGoal], None]
    ) -> SessionGoal | None:
        """Read, change and save the session's goal, atomically; the saved goal, if there is one.

        ``mutate`` sees the goal as it is stored now, so it decides on the status someone may
        have just changed. It must be synchronous and quick."""
        pass

    @abstractmethod
    async def record_consumption(
        self,
        session_id: str,
        tenant_org_id: str,
        tokens: int,
        cost_usd: float,
    ) -> tuple[SessionGoal | None, bool, str | None]:
        """Add to what an active goal used; returns (goal, budget_exceeded, warning_reason)."""
        pass


@dataclass
class SessionArtifact:
    """Durable session deliverable stored independently of the sandbox lifecycle."""

    id: str
    session_id: str
    tenant_org_id: str
    title: str
    filename: str
    artifact_type: str = "markdown"  # 'markdown', 'diff', 'diagram', 'html', 'json'
    version: int = 1
    content: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: int = field(default_factory=lambda: int(time.time()))
    updated_at: int = field(default_factory=lambda: int(time.time()))


@dataclass
class ArtifactVersion:
    """One saved version of an artifact (``content`` is only filled by ``get_version``)."""

    version: int
    created_at: int
    size: int = 0
    content: str | None = None


class ArtifactStoreProtocol(ABC):
    """Storage protocol for durable session artifacts."""

    @abstractmethod
    async def create_artifact(self, artifact: SessionArtifact) -> SessionArtifact:
        """Create and persist a new session artifact."""
        pass

    @abstractmethod
    async def get_artifact(
        self, session_id: str, artifact_id: str, tenant_org_id: str
    ) -> SessionArtifact | None:
        """Retrieve an artifact by its ID."""
        pass

    @abstractmethod
    async def list_artifacts(self, session_id: str, tenant_org_id: str) -> list[SessionArtifact]:
        """List all artifacts for a session."""
        pass

    @abstractmethod
    async def update_artifact(
        self, session_id: str, artifact_id: str, tenant_org_id: str, content: str
    ) -> SessionArtifact | None:
        """Update artifact content, incrementing version and updated_at."""
        pass

    @abstractmethod
    async def list_versions(
        self, session_id: str, artifact_id: str, tenant_org_id: str
    ) -> list[ArtifactVersion]:
        """The saved versions of an artifact, oldest first, without their content."""
        pass

    @abstractmethod
    async def get_version(
        self, session_id: str, artifact_id: str, tenant_org_id: str, version: int
    ) -> ArtifactVersion | None:
        """One saved version of an artifact with its content."""
        pass

    @abstractmethod
    async def delete_artifacts(self, session_id: str, tenant_org_id: str) -> None:
        """Delete all artifacts for a session (and their versions)."""
        pass


# Where a session's files live when the sandbox does not hold them: offloaded tool outputs and
# the scratch files of an agent that runs without a sandbox. Paths are workspace-relative.
SESSION_FILE_OUTPUT_DIRECTORY = ".majordome/outputs"


@dataclass
class SessionFile:
    """One file kept with the session, independently of the sandbox lifecycle.

    ``kind`` is ``output`` (a tool result too large for the conversation) or ``scratch`` (a
    file an agent without a sandbox wrote). ``content`` is empty in listings.
    """

    path: str
    size: int
    kind: str = "output"
    content: str = ""
    created_at: int = field(default_factory=lambda: int(time.time()))
    updated_at: int = field(default_factory=lambda: int(time.time()))


@dataclass(frozen=True)
class SessionFileWrite:
    """What a write kept: the stored size, whether it was cut, and the files evicted for room."""

    path: str
    size: int
    truncated: bool = False
    evicted: tuple[str, ...] = ()


class SessionFileStoreProtocol(ABC):
    """Durable, bounded storage for a session's files (PostgreSQL in production).

    Every implementation enforces a per-file and a per-session byte ceiling: a write past the
    session ceiling evicts the least recently written files of the session, never the one being
    written, so no single producer can grow the store without a bound.
    """

    @abstractmethod
    async def put(
        self, session_id: str, tenant_org_id: str, path: str, content: str, kind: str = "output"
    ) -> SessionFileWrite:
        """Create or replace one file."""

    @abstractmethod
    async def get(self, session_id: str, tenant_org_id: str, path: str) -> SessionFile | None:
        """One file with its content, or None."""

    @abstractmethod
    async def list_files(self, session_id: str, tenant_org_id: str) -> list[SessionFile]:
        """The session's files without their content, most recently written first."""

    @abstractmethod
    async def delete(self, session_id: str, tenant_org_id: str, path: str) -> bool:
        """Remove one file; False when it did not exist."""


class SessionFilesProtocol(ABC):
    """A session file store bound to one turn's session and organization (what tools see)."""

    @abstractmethod
    async def put(self, path: str, content: str, kind: str = "output") -> SessionFileWrite:
        """Create or replace one file of the turn's session."""

    @abstractmethod
    async def get(self, path: str) -> SessionFile | None:
        """One file of the turn's session, or None."""

    @abstractmethod
    async def list_files(self) -> list[SessionFile]:
        """The turn's session files without content, most recently written first."""

    @abstractmethod
    async def delete(self, path: str) -> bool:
        """Remove one file of the turn's session."""


# A session of a thread the chat platform confirmed anyone of the organization can read: members
# may open it from its link. ``link_access`` alone marks a shared thread, of any visibility.
PUBLIC_THREAD_KEY = "public_thread"
# Where a fork comes from (session metadata, ``{"session_id", "turn"}``).
FORKED_FROM_KEY = "forked_from"
# The turn the conversation went back to, once per rewind, oldest first (session metadata). A
# checkpoint names the rewinds that came before it, which tells the turns still in the
# conversation from removed ones that had the same number.
REWOUND_TO_KEY = "rewound_to"


# Sandboxes of the session's subagents (session metadata, sandbox ids), from before one is created
# until it is deleted: a child still works in it, it holds work that is not in the session's
# repository yet, or its replica died. They are deleted with the session's own workspace.
KEPT_SANDBOXES_KEY = "kept_subagent_sandboxes"


def rewinds_of(metadata: Any) -> list[int]:
    stored = metadata.get(REWOUND_TO_KEY) if isinstance(metadata, dict) else None
    return [int(kept) for kept in stored] if isinstance(stored, list) else []


def add_collaborators(record: SessionRecord, members: list[str]) -> None:
    """Add the people who took part to the session's collaborators."""
    known = record.metadata if isinstance(record.metadata, dict) else {}
    current = list(record.collaborators or known.get("collaborators") or [])
    merged = list(dict.fromkeys([*current, *members]))
    record.collaborators = merged
    record.metadata = {**known, "collaborators": merged}
