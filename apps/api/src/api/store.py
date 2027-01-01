"""In-memory session repository implementing SessionStoreProtocol."""

import time
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import replace

from api.services.guest_ids import is_guest_id
from specifications.interfaces.session import (
    SessionCursor,
    SessionListView,
    SessionPage,
    SessionRecord,
    SessionStoreProtocol,
    encode_session_cursor,
    owning_team_of,
    restriction_of,
    session_list_view,
    shared_teams_of,
)


def _is_visible_to(
    record: SessionRecord,
    user_id: str,
    teams: Sequence[str] = (),
    administered: Sequence[str] = (),
) -> bool:
    """Non-admin access rule: owner, explicitly shared, a listed collaborator, shared with one of
    the person's teams, or owned by a team they administer."""
    if record.tenant_user_id == user_id:
        return True
    meta = record.metadata if isinstance(record.metadata, dict) else {}
    collaborators = record.collaborators or meta.get("collaborators", [])
    if is_guest_id(user_id):
        return user_id in collaborators
    if record.is_shared or bool(meta.get("is_shared", False)):
        return True
    return (
        user_id in collaborators
        or bool(set(shared_teams_of(meta)) & set(teams))
        or owning_team_of(meta) in administered
        or user_id in getattr(restriction_of(meta), "readers", ())
    )


def _without_history(record: SessionRecord) -> SessionRecord:
    """A copy of a record as a listing reads it: its own objects, no conversation."""
    return deepcopy(replace(record, conversation_history=[], history_read=False))


class InMemorySessionStore(SessionStoreProtocol):
    """In-memory repository managing session persistence and state lookup.

    As a database, it keeps its own objects and hands out copies: a change that is not saved
    is not stored.
    """

    def __init__(self) -> None:
        self._sessions: dict[str, SessionRecord] = {}

    async def create_session(self, record: SessionRecord) -> None:
        """Persist a new session record."""
        self._sessions[record.session_id] = deepcopy(record)

    async def get_session(
        self,
        session_id: str,
        tenant_org_id: str | None = None,
        *,
        include_history: bool = True,
    ) -> SessionRecord | None:
        """Retrieve a session by its unique ID (one process-wide dict: no tenant scoping)."""
        record = self._sessions.get(session_id)
        if record is None:
            return None
        return deepcopy(record) if include_history else _without_history(record)

    async def update_session(self, record: SessionRecord) -> None:
        """Update session record with latest timestamp and conversation history."""
        record.updated_at = int(time.time())
        stored = self._sessions.get(record.session_id)
        if stored is not None and not record.history_read:
            record = replace(
                deepcopy(replace(record, conversation_history=[])),
                conversation_history=stored.conversation_history,
                history_read=stored.history_read,
            )
        else:
            record = deepcopy(record)
        self._sessions[record.session_id] = record

    async def mutate_session(
        self,
        session_id: str,
        tenant_org_id: str,
        mutate: Callable[[SessionRecord], None],
    ) -> SessionRecord | None:
        """Apply ``mutate`` to the record; with no awaits in between it is atomic."""
        record = self._sessions.get(session_id)
        if record is None:
            return None
        # A change that fails halfway is not kept, as a transaction rolls back.
        changed = deepcopy(record)
        mutate(changed)
        changed.updated_at = int(time.time())
        self._sessions[session_id] = changed
        return deepcopy(changed)

    async def list_sessions(
        self,
        tenant_org_id: str,
        tenant_user_id: str | None = None,
        limit: int = 50,
    ) -> list[SessionRecord]:
        """List sessions filtered by tenant organisation and optional user ID, latest active first."""
        matching = [
            s
            for s in self._sessions.values()
            if s.tenant_org_id == tenant_org_id
            and (tenant_user_id is None or s.tenant_user_id == tenant_user_id)
        ]
        matching.sort(key=lambda s: s.updated_at, reverse=True)
        return [_without_history(s) for s in matching[:limit]]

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
        """The latest sessions of ``source`` whose metadata holds each of these texts."""
        matching = [
            s
            for s in self._sessions.values()
            if s.tenant_org_id == tenant_org_id
            and s.source == source
            and all((s.metadata or {}).get(key) == value for key, value in metadata.items())
            and (is_processing is None or s.is_processing is is_processing)
            and s.updated_at >= updated_since
        ]
        matching.sort(key=lambda s: s.updated_at, reverse=True)
        return [_without_history(s) for s in matching[:limit]]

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
        """List one keyset page, newest ``(updated_at, session_id)`` first.

        This mirrors the PostgreSQL query so the deterministic E2E/CI path and the
        production path paginate identically; the tuple ordering is what makes the page
        boundary stable when sessions are created between fetches.
        """
        matching = [s for s in self._sessions.values() if s.tenant_org_id == tenant_org_id]
        if tenant_user_id:
            matching = [s for s in matching if s.tenant_user_id == tenant_user_id]
        if visible_to_user_id is not None:
            matching = [
                s
                for s in matching
                if _is_visible_to(s, visible_to_user_id, visible_to_teams, administered_teams)
            ]
            if view != "all":
                matching = [
                    s
                    for s in matching
                    if session_list_view(
                        s.tenant_user_id, s.metadata, visible_to_user_id, visible_to_teams
                    )
                    == view
                ]
        if not include_archived:
            matching = [s for s in matching if not s.is_archived]
        if query:
            needle = query.lower()
            matching = [s for s in matching if needle in s.title.lower()]
        if cursor is not None:
            matching = [
                s
                for s in matching
                if (s.updated_at, s.session_id) < (cursor.updated_at, cursor.session_id)
            ]
        matching.sort(key=lambda s: (s.updated_at, s.session_id), reverse=True)

        page = [_without_history(s) for s in matching[:limit]]
        next_cursor: str | None = None
        if len(matching) > limit and page:
            last = page[-1]
            next_cursor = encode_session_cursor(
                SessionCursor(updated_at=last.updated_at, session_id=last.session_id)
            )
        return SessionPage(records=page, next_cursor=next_cursor)

    async def set_session_flags(
        self,
        session_id: str,
        tenant_org_id: str,
        *,
        is_pinned: bool | None = None,
        is_archived: bool | None = None,
    ) -> SessionRecord | None:
        """Update the pin/archive flags of one session in place."""
        record = self._sessions.get(session_id)
        if record is None or record.tenant_org_id != tenant_org_id:
            return None
        if is_pinned is not None:
            record.is_pinned = is_pinned
        if is_archived is not None:
            record.is_archived = is_archived
        record.updated_at = int(time.time())
        return deepcopy(record)

    async def delete_session(self, session_id: str, tenant_org_id: str | None = None) -> bool:
        """Delete a session by its unique ID."""
        if session_id in self._sessions:
            del self._sessions[session_id]
            return True
        return False
