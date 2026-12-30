"""Integration tests for cross-session, tenant-scoped memory recall.

Proves the trustworthiness contract of long-term memory: a fact remembered in one session
is recalled in a later, unrelated session, and an organisation can never recall — or even
observe — another organisation's memories. Runs against PostgreSQL because the value of the
test is the real pgvector cosine search under Row-Level Security.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import AsyncIterator, Callable

import pytest
from agent_core.context import ExecutionContext, current_execution_ctx
from api.db.models import OrganizationModel, SessionModel, UserModel
from api.db.session import DatabaseSessionManager
from api.db.store import PostgresSessionStore
from api.main import app
from api.routers.memory import router as memory_router
from api.services.audit import AuditService
from api.services.knowledge import generate_deterministic_embedding
from api.services.memory import (
    MemoryService,
    others_answered,
    others_take_part,
    remember_others_answer,
)
from api.services.settings import save_org_config
from api.turns.callbacks import _recall_project_memory_for_repo
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from specifications.interfaces.llm import ChatMessage

ADMIN_DB_URL = os.getenv("ADMIN_DATABASE_URL", "")
TEST_DB_URL = os.getenv("TEST_DATABASE_URL", "")


def _deterministic_embedder():
    async def _embed(content: str) -> list[float]:
        return generate_deterministic_embedding(content)

    return _embed


@pytest.fixture
async def admin_manager(
    require_database: Callable[[Exception, str], None],
) -> AsyncIterator[DatabaseSessionManager]:
    url = ADMIN_DB_URL or TEST_DB_URL
    if not url:
        pytest.skip("ADMIN_DATABASE_URL/TEST_DATABASE_URL not configured")
    manager = DatabaseSessionManager(url)
    try:
        async with manager.session() as session:
            await session.execute(text("SELECT 1"))
    except Exception as err:
        require_database(err, url)
    yield manager
    await manager.close()


@pytest.fixture
async def app_manager(
    require_database: Callable[[Exception, str], None],
) -> AsyncIterator[DatabaseSessionManager]:
    if not TEST_DB_URL:
        pytest.skip("TEST_DATABASE_URL not configured")
    manager = DatabaseSessionManager(TEST_DB_URL)
    try:
        async with manager.session() as session:
            await session.execute(text("SELECT 1"))
    except Exception as err:
        require_database(err, TEST_DB_URL)
    yield manager
    await manager.close()


async def _seed_tenant(
    admin: DatabaseSessionManager, org_id: str, user_id: str, session_id: str
) -> None:
    """Provision an org, a user and one session so the memory foreign keys resolve."""
    async with admin.session() as session:
        session.add(OrganizationModel(id=org_id, name=org_id, slug=org_id.replace("_", "-")))
        session.add(
            UserModel(id=user_id, org_id=org_id, email=f"{user_id}@majordome.fly", name=user_id)
        )
        await session.flush()
        session.add(SessionModel(id=session_id, org_id=org_id, user_id=user_id, title=session_id))


@pytest.mark.asyncio
async def test_cross_session_recall_returns_memory_and_is_tenant_scoped(
    admin_manager: DatabaseSessionManager, app_manager: DatabaseSessionManager
) -> None:
    suffix = uuid.uuid4().hex[:6]
    org_a, org_b = f"org_a_{suffix}", f"org_b_{suffix}"
    user_a, user_b = f"user_a_{suffix}", f"user_b_{suffix}"
    session_a, session_b = f"sess_a_{suffix}", f"sess_b_{suffix}"
    await _seed_tenant(admin_manager, org_a, user_a, session_a)
    await _seed_tenant(admin_manager, org_b, user_b, session_b)

    service = MemoryService(app_manager, embedder=_deterministic_embedder())
    fact = "Production deploys run at 09:00 UTC on Tuesdays."

    outcome = await service.remember(
        org_id=org_a,
        user_id=user_a,
        content=fact,
        scope="org",
        source_session_id=session_a,
    )
    assert outcome.status == "proposed" and outcome.record is not None
    assert await service.recall(org_id=org_a, user_id=user_a, query=fact) == []
    # Another organisation cannot approve it: row-level security hides the row.
    assert await service.approve(org_id=org_b, memory_id=outcome.record.id) is None
    assert await service.approve(org_id=org_a, memory_id=outcome.record.id) is not None

    # A later, unrelated session recalls it (recall is not scoped to the source session).
    recalled = await service.recall(org_id=org_a, user_id=user_a, query=fact)
    assert [record.content for record in recalled] == [fact]

    # A different organisation asking the exact same question sees nothing.
    assert await service.recall(org_id=org_b, user_id=user_b, query=fact) == []
    assert await service.list_memories(org_id=org_b, user_id=user_b) == []


@pytest.mark.asyncio
async def test_memories_without_vectors_are_found_by_words_and_session_ones_stay_put(
    admin_manager: DatabaseSessionManager, app_manager: DatabaseSessionManager
) -> None:
    suffix = uuid.uuid4().hex[:6]
    org, user, session_id = f"org_w_{suffix}", f"user_w_{suffix}", f"sess_w_{suffix}"
    await _seed_tenant(admin_manager, org, user, session_id)

    async def no_vector(_content: str) -> None:
        return None

    service = MemoryService(app_manager, embedder=no_vector)
    stored = await service.remember(org_id=org, user_id=user, content="The runbook is in ops/")
    assert stored.record is not None
    repeated = await service.remember(org_id=org, user_id=user, content="the runbook is in OPS/")
    assert repeated.status == "updated"
    await service.remember(
        org_id=org,
        user_id=user,
        content="This session works on branch feature-x",
        scope="session",
        source_session_id=session_id,
    )

    async def unasked(query: str, session: str | None) -> list[str]:
        records = await service.recall(
            org_id=org, user_id=user, query=query, session_id=session, automatic=True
        )
        return [r.content for r in records]

    assert await unasked("translate a poem", session_id) == []
    assert await unasked("where are the runbooks?", None) == ["the runbook is in OPS/"]
    assert await unasked("which branch?", session_id) == ["This session works on branch feature-x"]
    assert await unasked("which branch?", None) == []

    # A provider that works again reads the query; the rows it never read are still found.
    async def vector(_content: str) -> list[float]:
        return generate_deterministic_embedding("anything")

    later = MemoryService(app_manager, embedder=vector)
    found = await later.recall(org_id=org, user_id=user, query="runbook", automatic=True)
    assert [r.content for r in found] == ["the runbook is in OPS/"]
    corrected = await later.remember(
        org_id=org, user_id=user, content="The runbook moved to docs/", replaces=found[0].id
    )
    assert corrected.status == "replaced"
    assert await later.forget(org_id=org, user_id=user, memory_id=found[0].id) is False


@pytest.mark.asyncio
async def test_dedupe_updates_instead_of_inserting(
    admin_manager: DatabaseSessionManager, app_manager: DatabaseSessionManager
) -> None:
    suffix = uuid.uuid4().hex[:6]
    org_id, user_id, session_id = f"org_d_{suffix}", f"user_d_{suffix}", f"sess_d_{suffix}"
    await _seed_tenant(admin_manager, org_id, user_id, session_id)

    service = MemoryService(app_manager, embedder=_deterministic_embedder())
    content = "The team prefers trunk-based development."

    first = await service.remember(org_id=org_id, user_id=user_id, content=content)
    second = await service.remember(org_id=org_id, user_id=user_id, content=content)

    assert first.status == "created"
    assert second.status == "updated"
    assert second.record is not None and first.record is not None
    assert second.record.id == first.record.id
    assert len(await service.list_memories(org_id=org_id, user_id=user_id)) == 1


@pytest.mark.asyncio
async def test_forget_removes_memory_for_owner_only(
    admin_manager: DatabaseSessionManager, app_manager: DatabaseSessionManager
) -> None:
    suffix = uuid.uuid4().hex[:6]
    org_id, user_id, session_id = f"org_f_{suffix}", f"user_f_{suffix}", f"sess_f_{suffix}"
    await _seed_tenant(admin_manager, org_id, user_id, session_id)

    service = MemoryService(app_manager, embedder=_deterministic_embedder())
    outcome = await service.remember(
        org_id=org_id, user_id=user_id, content="Remember to purge this.", scope="user"
    )
    assert outcome.record is not None

    # A different user in the same org cannot forget another user's private memory.
    assert (
        await service.forget(org_id=org_id, user_id="someone_else", memory_id=outcome.record.id)
        is False
    )
    assert await service.forget(org_id=org_id, user_id=user_id, memory_id=outcome.record.id) is True
    assert await service.list_memories(org_id=org_id, user_id=user_id) == []


@pytest.mark.asyncio
async def test_recall_touches_last_used_at(
    admin_manager: DatabaseSessionManager, app_manager: DatabaseSessionManager
) -> None:
    suffix = uuid.uuid4().hex[:6]
    org_id, user_id, session_id = f"org_t_{suffix}", f"user_t_{suffix}", f"sess_t_{suffix}"
    await _seed_tenant(admin_manager, org_id, user_id, session_id)

    service = MemoryService(app_manager, embedder=_deterministic_embedder())
    content = "Run the release checklist before tagging."
    await service.remember(org_id=org_id, user_id=user_id, content=content)
    before = (await service.list_memories(org_id=org_id, user_id=user_id))[0].last_used_at

    await service.recall(org_id=org_id, user_id=user_id, query=content)

    after = (await service.list_memories(org_id=org_id, user_id=user_id))[0].last_used_at
    assert before is None
    assert after is not None and after >= int(time.time()) - 5


@pytest.mark.asyncio
async def test_memory_endpoints_list_and_forget(
    admin_manager: DatabaseSessionManager, app_manager: DatabaseSessionManager
) -> None:
    """The cockpit inspector contract: list the caller's memories, then forget one."""
    suffix = uuid.uuid4().hex[:6]
    org_id, user_id, session_id = f"org_e_{suffix}", f"user_e_{suffix}", f"sess_e_{suffix}"
    await _seed_tenant(admin_manager, org_id, user_id, session_id)

    service = MemoryService(app_manager, embedder=_deterministic_embedder())
    outcome = await service.remember(
        org_id=org_id, user_id=user_id, content="The release train leaves on Thursdays."
    )
    assert outcome.record is not None

    app.state.db_manager = app_manager
    if not any(getattr(route, "path", "") == "/v1/memories" for route in app.routes):
        app.include_router(memory_router)

    headers = {
        "X-Tenant-Org-Id": org_id,
        "X-Tenant-User-Id": user_id,
        "X-User-Role": "developer",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listing = await client.get("/v1/memories", headers=headers)
        assert listing.status_code == 200
        body = listing.json()
        assert body["total"] == 1
        assert body["memories"][0]["content"] == "The release train leaves on Thursdays."
        assert body["memories"][0]["scope"] == "user"

        forgotten = await client.delete(f"/v1/memories/{outcome.record.id}", headers=headers)
        assert forgotten.status_code == 200
        assert forgotten.json()["forgotten"] is True

        after = await client.get("/v1/memories", headers=headers)
        assert after.json()["total"] == 0

        # A read-only role cannot forget memories.
        readonly = await client.delete(
            f"/v1/memories/{outcome.record.id}",
            headers={**headers, "X-User-Role": "readonly"},
        )
        assert readonly.status_code == 403


@pytest.mark.asyncio
async def test_only_an_administrator_approves_an_organization_memory(
    admin_manager: DatabaseSessionManager, app_manager: DatabaseSessionManager
) -> None:
    suffix = uuid.uuid4().hex[:6]
    org_id, user_id, session_id = f"org_p_{suffix}", f"user_p_{suffix}", f"sess_p_{suffix}"
    await _seed_tenant(admin_manager, org_id, user_id, session_id)
    service = MemoryService(app_manager, embedder=_deterministic_embedder())
    content = "Every service ships a health endpoint."
    outcome = await service.remember(
        org_id=org_id,
        user_id=user_id,
        content=content,
        scope="org",
        source_session_id=session_id,
    )
    assert outcome.record is not None
    app.state.db_manager = app_manager
    if not any(getattr(route, "path", "") == "/v1/memories" for route in app.routes):
        app.include_router(memory_router)

    def headers(user: str, role: str) -> dict[str, str]:
        return {"X-Tenant-Org-Id": org_id, "X-Tenant-User-Id": user, "X-User-Role": role}

    approve = f"/v1/memories/{outcome.record.id}/approve"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        colleague = (await client.get("/v1/memories", headers=headers("c", "developer"))).json()
        assert colleague["pending"] == [] and colleague["memories"] == []
        rejected = await client.delete(
            f"/v1/memories/{outcome.record.id}", headers=headers("c", "developer")
        )
        assert rejected.status_code == 404
        assert (
            await client.post(approve, headers=headers(user_id, "developer"))
        ).status_code == 403

        waiting = (await client.get("/v1/memories", headers=headers("boss", "admin"))).json()
        assert waiting["can_approve"] and waiting["pending"][0]["source_session_id"] == session_id
        assert (await client.post(approve, headers=headers("boss", "admin"))).status_code == 200

        after = (await client.get("/v1/memories", headers=headers("c", "developer"))).json()
        assert [m["content"] for m in after["memories"]] == [content]

        # Everybody recalls it, so only its author or an administrator takes it away.
        url = f"/v1/memories/{outcome.record.id}"
        assert after["memories"][0]["can_forget"] is False
        assert (await client.delete(url, headers=headers("c", "developer"))).status_code == 403
        assert (await client.delete(url, headers=headers("boss", "admin"))).status_code == 200

    trail = await AuditService(app_manager).list_page(org_id, limit=10)
    removal, approval = trail[0], trail[1]
    if removal.event_type != "memory.deleted":
        removal, approval = approval, removal
    assert (removal.event_type, removal.actor_user_id) == ("memory.deleted", "boss")
    assert removal.metadata == {"memory_id": outcome.record.id, "author": user_id}
    assert (approval.event_type, approval.metadata["author"]) == ("approval_decision", user_id)
    assert content not in f"{trail}", "the audit log never holds what was remembered"


@pytest.mark.asyncio
async def test_a_clone_recalls_the_repository_memory_only_as_the_organization_allows(
    admin_manager: DatabaseSessionManager, app_manager: DatabaseSessionManager
) -> None:
    suffix = uuid.uuid4().hex[:6]
    org, user, session_id = f"org_c_{suffix}", f"user_c_{suffix}", f"sess_c_{suffix}"
    await _seed_tenant(admin_manager, org, user, session_id)
    service = MemoryService(app_manager)
    for content, scope in (
        ("backend-svc: build and test with uv run pytest", "user"),
        ("frontend-svc: build and test with pnpm test", "user"),
    ):
        assert (
            await service.remember(
                org_id=org, user_id=user, content=content, kind="convention", scope=scope
            )
        ).record

    async def cloned(*, others_spoke: bool = False) -> str | None:
        ctx = ExecutionContext(
            session_id=session_id,
            event_queue=asyncio.Queue(),
            parent_model="test-model",
            tenant_org_id=org,
            tenant_user_id=user,
        )
        ctx.others_spoke = others_spoke
        token = current_execution_ctx.set(ctx)
        try:
            return await _recall_project_memory_for_repo(
                app_manager, org, session_id, "/workspace/backend-svc"
            )
        finally:
            current_execution_ctx.reset(token)

    note = await cloned()
    assert note is not None and "uv run pytest" in note and "frontend-svc" not in note
    assert await cloned(others_spoke=True) is None, "the owner's memory is theirs"

    await save_org_config(app_manager, org, "memory", {"enabled": False}, [])
    assert await cloned() is None, "memory is off for this organization"


@pytest.mark.asyncio
async def test_a_colleagues_request_stays_theirs_once_the_owner_has_steered_it(
    admin_manager: DatabaseSessionManager, app_manager: DatabaseSessionManager
) -> None:
    tag = uuid.uuid4().hex[:8]
    org, owner, session_id = f"org_{tag}", f"usr_{tag}", f"ses_{tag}"
    await _seed_tenant(admin_manager, org, owner, session_id)
    store = PostgresSessionStore(app_manager)
    await store.mutate_session(
        session_id,
        org,
        lambda record: record.conversation_history.extend(
            [
                ChatMessage(role="user", content="deploy it", author_user_id="colleague"),
                ChatMessage(
                    role="user", content="to staging", author_user_id=owner, name="user_steering"
                ),
            ]
        ),
    )

    reloaded = await store.get_session(session_id, org)

    # A turn the platform starts by itself for the owner still carries the colleague's request.
    assert reloaded is not None
    assert others_take_part(reloaded.conversation_history, owner, owner)

    # Nor does the answer someone else gave: it is kept until the next request.
    await remember_others_answer(store, session_id, org, "colleague")
    answered = await store.get_session(session_id, org)
    assert answered is not None and others_answered(answered)
    await store.mutate_session(
        session_id,
        org,
        lambda record: record.conversation_history.append(
            ChatMessage(role="user", content="now the docs", author_user_id=owner)
        ),
    )
    moved_on = await store.get_session(session_id, org)
    assert moved_on is not None and not others_answered(moved_on)
