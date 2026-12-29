"""chat_links, chat_link_codes and chat_conversations under PostgreSQL row-level security, and a
code two people send at once."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from types import SimpleNamespace

import pytest
from api.db.models import (
    ChatConversationModel,
    ChatLinkCodeModel,
    ChatLinkModel,
    MembershipModel,
    OrganizationModel,
    UserModel,
)
from api.db.session import DatabaseSessionManager
from api.services import chat_links
from api.turns.tasks import overlay_after_restart
from chat_bridges import turn_overlay
from sqlalchemy import delete, select

from specifications.interfaces.agent import TurnOverlay
from specifications.interfaces.chat import ChatMember
from specifications.interfaces.session import SessionRecord, SessionSource

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL, reason="Requires disposable test PostgreSQL with RLS"
)


async def _org_with_member(db: DatabaseSessionManager, role: str = "member") -> tuple[str, str]:
    org, user = f"org_{uuid.uuid4().hex[:12]}", f"user_{uuid.uuid4().hex[:12]}"
    now = int(time.time())
    async with db.session(tenant_org_id=org) as s:
        s.add(OrganizationModel(id=org, name=org, slug=org, created_at=now))
        await s.flush()
        s.add(
            UserModel(
                id=user, org_id=org, email=f"{user}@x.io", name="Ada", role=role, created_at=now
            )
        )
    return org, user


async def test_links_codes_and_conversations_belong_to_one_organization() -> None:
    assert TEST_DATABASE_URL is not None
    db = DatabaseSessionManager(TEST_DATABASE_URL)
    org, ada = await _org_with_member(db)
    other, _ = await _org_with_member(db)
    code, _ = await chat_links.issue_code(db, org, ada)
    await chat_links.link_with_code(db, org, "discord", "u1", "Ada", code)
    waiting, _ = await chat_links.issue_code(db, org, ada)

    async def idle(session_id: str) -> bool:
        return False

    async def session(fresh: str) -> str:
        return await chat_links.continuing_session(
            db, org, "discord", "dm", fresh, restart=False, busy=idle, shared=False
        )

    await session("s1")

    async with db.session(tenant_org_id=other) as s:
        for model in (ChatLinkModel, ChatLinkCodeModel, ChatConversationModel):
            assert (await s.execute(select(model))).scalars().all() == []
            await s.execute(delete(model))
    assert await chat_links.spend_code(db, other, waiting) is None
    assert await chat_links.link_of(db, other, "discord", "u1") is None

    link = await chat_links.link_of(db, org, "discord", "u1")
    assert link is not None and link.member_id == ada and link.may_publish
    assert await session("s2") == "s1"
    await db.close()


async def test_one_code_sent_twice_at_once_links_one_person() -> None:
    assert TEST_DATABASE_URL is not None
    db = DatabaseSessionManager(TEST_DATABASE_URL)
    org, ada = await _org_with_member(db)
    for _ in range(10):
        code, _ = await chat_links.issue_code(db, org, ada)
        taken = await asyncio.gather(*(chat_links.spend_code(db, org, code) for _ in range(6)))
        assert sorted(taken, key=str) == [None] * 5 + [ada]
    await db.close()


async def test_a_person_who_left_or_only_reads_publishes_nothing() -> None:
    assert TEST_DATABASE_URL is not None
    db = DatabaseSessionManager(TEST_DATABASE_URL)
    org, viewer = await _org_with_member(db, role="viewer")
    code, _ = await chat_links.issue_code(db, org, viewer)
    await chat_links.link_with_code(db, org, "teams", "t1", "Vic", code)
    link = await chat_links.link_of(db, org, "teams", "t1")
    assert link is not None and not link.may_publish

    async def rebuilt() -> TurnOverlay | None:
        """The limits of a turn that wakes in a channel for them, after a CI wait say."""
        record = SessionRecord(
            session_id="s",
            tenant_org_id=org,
            tenant_user_id="teams:default:g",
            title="thread",
            source=SessionSource.CHAT,
            metadata={"chat_platform": "teams"},
        )
        return await overlay_after_restart(SimpleNamespace(db_manager=db), record, viewer)

    asked = ChatMember(viewer, link.may_publish)
    assert await rebuilt() == turn_overlay("teams", asked, "teams:default:g")

    elsewhere, _ = await _org_with_member(db)
    async with db.session(tenant_org_id=org) as s:
        await s.execute(delete(MembershipModel).where(MembershipModel.user_id == viewer))
        member = await s.get(UserModel, viewer)
        assert member is not None
        member.org_id = elsewhere
    assert await chat_links.link_of(db, org, "teams", "t1") is None
    left = await rebuilt()
    assert left is not None and not left.forge_writes and not left.gated_tools
    await db.close()
