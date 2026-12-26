"""A question asked in a chat before a restart is still answered by its number afterwards."""

from __future__ import annotations

import os
import time
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from api.bootstrap import chat as chat_bootstrap
from api.bootstrap.chat import _Callbacks
from api.db.models import OrganizationModel, SessionModel, TurnTraceModel, UserModel
from api.db.session import DatabaseSessionManager
from api.db.store import PostgresSessionStore
from api.events import AsyncIOEventBus

from specifications.interfaces.chat import IncomingChatMessage
from specifications.interfaces.session import TURN_LIMITS_KEY

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not TEST_DATABASE_URL, reason="needs PostgreSQL")


class _NewProcess:
    """The orchestrator of a server that did not ask the question."""

    async def submit_question_answer(self, **_: Any) -> None:
        raise KeyError("no such gate")

    def is_running(self, session_id: str) -> bool:
        return False


THREAD_REQUEST = {"role": "user", "content": "[Speaker: Ada] deploy", "author_user_id": "guest"}
WEB_REQUEST = {"role": "user", "content": "carry on", "author_user_id": "member-bob"}


@pytest.mark.parametrize(
    ("metadata", "history", "answers"),
    [
        ({TURN_LIMITS_KEY: {"last": "discord:g1:ada", "recent": []}}, [], True),
        # Left by a release that only noted the platform's user, then restarted on this one.
        ({"chat_requester": "ada"}, [THREAD_REQUEST], True),
        # A member went on from the web app since: the question is theirs.
        ({"chat_requester": "ada"}, [THREAD_REQUEST, WEB_REQUEST], False),
    ],
    ids=["today", "before the upgrade", "before the upgrade, then a member"],
)
async def test_the_stored_question_is_found_and_its_answer_carries_on(
    metadata: dict[str, Any],
    history: list[dict[str, Any]],
    answers: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
        s.add(
            SessionModel(
                id=session_id,
                org_id=org,
                user_id=user,
                title="t",
                source="chat",
                metadata_json=metadata,
                conversation_history=history,
            )
        )
        await s.flush()
        s.add(
            TurnTraceModel(
                id=f"trace_{suffix}",
                org_id=org,
                session_id=session_id,
                turn_index=1,
                status="interrupted",
                started_at=now,
                pending_decision=question,
            )
        )
    withdrawn: list[str] = []

    async def withdraw(**kwargs: Any) -> int:
        withdrawn.append(kwargs["session_id"])
        return 1

    monkeypatch.setattr(chat_bootstrap, "withdraw_what_follows", withdraw)
    core = SimpleNamespace(
        db_manager=db,
        session_store=PostgresSessionStore(db),
        event_bus=AsyncIOEventBus(),
        orchestrator=_NewProcess(),
    )
    callbacks = _Callbacks(core, org)  # type: ignore[arg-type]

    def says(user_id: str) -> IncomingChatMessage:
        return IncomingChatMessage("discord", "c", "t", "m", user_id, user_id, "2", "g1")

    assert await callbacks.pending_gate(session_id, says("eve")) is None, "not hers to answer"
    assert await callbacks.stop_turn(session_id, says("eve")) == "nothing"
    if not answers:
        assert await callbacks.pending_gate(session_id, says("ada")) is None
        assert await callbacks.stop_turn(session_id, says("ada")) == "nothing"
        assert withdrawn == []
        await db.close()
        return
    gate = await callbacks.pending_gate(session_id, says("ada"))
    assert gate is not None and gate.gate_id == "q1"
    carry_on = await callbacks.submit_answer(session_id, "q1", ["US"], None)
    assert carry_on is not None and "Which region?" in carry_on and "US" in carry_on
    with pytest.raises(KeyError):
        await callbacks.submit_answer(session_id, "q1", ["EU"], None)
    assert await callbacks.stop_turn(session_id, says("ada")) == "paused"
    assert withdrawn == [session_id]
    await db.close()
