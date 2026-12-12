"""A question asked in a chat before a restart is still answered by its number afterwards."""

from __future__ import annotations

import os
import time
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from api.bootstrap.chat import REQUESTER_KEY, _Callbacks
from api.db.models import OrganizationModel, SessionModel, TurnTraceModel, UserModel
from api.db.session import DatabaseSessionManager
from api.events import AsyncIOEventBus
from api.store import InMemorySessionStore

from specifications.interfaces.session import SessionRecord

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not TEST_DATABASE_URL, reason="needs PostgreSQL")


class _NewProcess:
    """The orchestrator of a server that did not ask the question."""

    async def submit_question_answer(self, **_: Any) -> None:
        raise KeyError("no such gate")


async def test_the_stored_question_is_found_and_its_answer_carries_on() -> None:
    assert TEST_DATABASE_URL is not None
    db = DatabaseSessionManager(TEST_DATABASE_URL)
    suffix, now = uuid.uuid4().hex[:12], int(time.time())
    org, user, session_id = f"org_{suffix}", f"user_{suffix}", f"discord_{suffix}"
    question = {"question_id": "q1", "question_text": "Which region?", "options": ["EU", "US"]}
    async with db.session(tenant_org_id=org) as s:
        s.add(OrganizationModel(id=org, name=org, slug=org, created_at=now))
        await s.flush()
        s.add(UserModel(id=user, org_id=org, email=f"{user}@x.io", name="A", created_at=now))
        await s.flush()
        s.add(SessionModel(id=session_id, org_id=org, user_id=user, title="t"))
        await s.flush()
        s.add(
            TurnTraceModel(
                id=f"trace_{suffix}",
                org_id=org,
                session_id=session_id,
                user_id=user,
                turn_index=1,
                status="interrupted",
                started_at=now,
                pending_decision=question,
            )
        )
    store = InMemorySessionStore()
    await store.create_session(
        SessionRecord(
            session_id=session_id,
            tenant_org_id=org,
            tenant_user_id=user,
            title="t",
            metadata={REQUESTER_KEY: "ada"},
        )
    )
    core = SimpleNamespace(
        db_manager=db,
        session_store=store,
        event_bus=AsyncIOEventBus(),
        orchestrator=_NewProcess(),
    )
    callbacks = _Callbacks(core, org)  # type: ignore[arg-type]

    gate = await callbacks.pending_gate(session_id)
    assert gate is not None and (gate.gate_id, gate.requester) == ("q1", "ada")
    carry_on = await callbacks.submit_answer(session_id, "q1", ["US"])
    assert carry_on is not None and "Which region?" in carry_on and "US" in carry_on
    with pytest.raises(KeyError):
        await callbacks.submit_answer(session_id, "q1", ["EU"])
    await db.close()
