"""kb_search reads only collections the caller and bound persona may."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import litellm
import pytest
from api.db.models import KnowledgeBaseModel, KnowledgeChunkModel, UsageEventModel
from api.db.session import DatabaseSessionManager
from api.main import app
from api.services import knowledge
from api.services.embeddings import EmbeddingError
from api.services.knowledge import ingest_document, query_knowledge_base, search_knowledge
from fastapi.testclient import TestClient
from sqlalchemy import select

TEST_DB_URL = os.getenv("TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(not TEST_DB_URL, reason="TEST_DATABASE_URL not configured")


@pytest.fixture
async def manager(tenant_rows: None) -> AsyncIterator[DatabaseSessionManager]:
    db = DatabaseSessionManager(TEST_DB_URL)
    async with db.session(tenant_org_id="test_org") as s:
        for kb_id, name, scope, owner in (
            ("kb-handbook", "Handbook", "org", None),
            ("kb-runbooks", "Runbooks", "org", None),
            ("kb-bobs-notes", "Bob Notes", "user", "member_user"),
        ):
            s.add(
                KnowledgeBaseModel(
                    id=kb_id, org_id="test_org", user_id=owner, scope=scope, name=name
                )
            )
        await s.flush()
        await ingest_document(
            s, "kb-handbook", "test_org", "Vacation", "vacation policy is generous"
        )
        await ingest_document(
            s, "kb-runbooks", "test_org", "Restart", "restart the api with systemctl"
        )
        await ingest_document(
            s, "kb-bobs-notes", "test_org", "Secret", "bob keeps private notes here"
        )
    async with db.session(tenant_org_id="usage_org") as s:
        s.add(
            KnowledgeBaseModel(id="kb-other-org", org_id="usage_org", scope="org", name="Handbook")
        )
        await s.flush()
        await ingest_document(
            s, "kb-other-org", "usage_org", "Foreign", "foreign organization secrets"
        )
    yield db
    await db.close()


async def _search(db: DatabaseSessionManager, user: str, **kwargs: object) -> str:
    async with db.session(tenant_org_id="test_org") as s:
        return await search_knowledge(
            s,
            org_id="test_org",
            user_id=user,
            query_text="policy notes restart",
            **kwargs,  # type: ignore[arg-type]
        )


@pytest.mark.asyncio
async def test_unscoped_search_covers_org_collections_and_the_callers_own(
    manager: DatabaseSessionManager,
) -> None:
    result = await _search(manager, "member_user")

    assert "Vacation" in result and "Restart" in result and "Secret" in result
    assert "Foreign" not in result


@pytest.mark.asyncio
async def test_another_members_personal_collection_is_never_searched(
    manager: DatabaseSessionManager,
) -> None:
    assert "Secret" not in await _search(manager, "user_1")
    assert "not available" in await _search(manager, "user_1", kb_ref="kb-bobs-notes")


@pytest.mark.asyncio
async def test_a_persona_is_limited_to_its_attached_collections(
    manager: DatabaseSessionManager,
) -> None:
    result = await _search(manager, "member_user", allowed_kb_ids=("kb-runbooks",))

    assert "Restart" in result and "Vacation" not in result and "Secret" not in result
    assert "not available" in await _search(
        manager, "member_user", kb_ref="Handbook", allowed_kb_ids=("kb-runbooks",)
    )


@pytest.mark.asyncio
async def test_a_collection_can_be_selected_by_name_or_id(manager: DatabaseSessionManager) -> None:
    by_name = await _search(manager, "member_user", kb_ref="handbook")
    by_id = await _search(manager, "member_user", kb_ref="kb-handbook")

    assert "Vacation" in by_name and "Restart" not in by_name
    assert by_name == by_id


def test_the_ingest_endpoint_works_under_row_level_security() -> None:
    from api.main import app
    from fastapi.testclient import TestClient

    headers = {
        "X-Tenant-Org-Id": "test_org",
        "X-Tenant-User-Id": "admin_user",
        "X-User-Role": "admin",
    }
    with TestClient(app) as client:
        kb = client.post(
            "/v1/knowledge/bases", json={"name": "API KB", "scope": "org"}, headers=headers
        )
        assert kb.status_code == 200, kb.text
        doc = client.post(
            f"/v1/knowledge/bases/{kb.json()['id']}/documents",
            json={"title": "Doc", "content": "the deploy window is tuesday"},
            headers=headers,
        )
        assert doc.status_code == 200, doc.text
        assert doc.json()["chunk_count"] >= 1
        found = client.post(
            f"/v1/knowledge/bases/{kb.json()['id']}/query",
            json={"query": "deploy window"},
            headers=headers,
        )
        assert found.status_code == 200 and found.json()["results"]


def test_an_import_counts_for_whoever_imports(monkeypatch: pytest.MonkeyPatch) -> None:
    async def aembedding(**kwargs: Any) -> Any:
        data = [{"embedding": [0.5] * 1536} for _ in kwargs["input"]]
        return SimpleNamespace(data=data, usage={"prompt_tokens": 7, "total_tokens": 7})

    monkeypatch.setattr(litellm, "aembedding", aembedding)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-invented")
    monkeypatch.delenv("MAJORDOME_MODEL_STUB", raising=False)  # CI's; the real gateway books
    importer = f"importer-{uuid.uuid4().hex[:6]}"
    headers = {
        "X-Tenant-Org-Id": "test_org",
        "X-Tenant-User-Id": importer,
        "X-User-Role": "developer",
    }
    with TestClient(app) as client:
        base = client.post(
            "/v1/knowledge/bases", json={"name": importer, "scope": "user"}, headers=headers
        ).json()
        done = client.post(
            f"/v1/knowledge/bases/{base['id']}/documents",
            json={"title": "t", "content": "restart the api"},
            headers=headers,
        )
        assert done.status_code == 200, done.text

        async def charged() -> list[str]:
            manager = app.state.db_manager
            async with manager.session(tenant_org_id="test_org") as s:
                rows = await s.execute(
                    select(UsageEventModel.user_id).where(
                        UsageEventModel.call_role == "embedding",
                        UsageEventModel.user_id.in_([importer, ""]),
                    )
                )
                return list(rows.scalars())

        assert client.portal.call(charged) == [importer]  # type: ignore[union-attr]


async def _add_base(s: Any, kb_id: str, name: str, *documents: str, **fields: Any) -> None:
    s.add(KnowledgeBaseModel(id=kb_id, org_id="test_org", scope="org", name=name, **fields))
    await s.flush()
    for n, content in enumerate(documents):
        await ingest_document(s, kb_id, "test_org", f"{name} {n}", content)


@pytest.mark.asyncio
async def test_every_collection_is_searched_and_named(manager: DatabaseSessionManager) -> None:
    async with manager.session(tenant_org_id="test_org") as s:
        for n in range(5):
            await _add_base(s, f"kb-{n}", f"A collection {n}", "nothing of interest here")
        await _add_base(s, "kb-z", "Zulu", "the failover drill happens on Friday")
        found = await search_knowledge(
            s, org_id="test_org", user_id="member_user", query_text="failover drill"
        )
        unknown = await search_knowledge(
            s, org_id="test_org", user_id="member_user", query_text="x", kb_ref="nope"
        )

    assert "failover drill happens on Friday" in found and "Zulu" in found
    assert "A collection 4" in unknown and "Zulu" in unknown


@pytest.mark.asyncio
async def test_without_a_working_embedding_model_an_exact_identifier_is_found(
    manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_provider(_text: str, _model: str) -> None:
        return None

    async def failing(_text: str, _model: str) -> None:
        raise EmbeddingError("rate limited")

    monkeypatch.setattr(knowledge, "embed_text", no_provider)
    async with manager.session(tenant_org_id="test_org") as s:
        await _add_base(
            s,
            "kb-errors",
            "Errors",
            "Retry later when ERR_QUOTA_EXCEEDED appears",
            "Unrelated page about holidays",
        )
        stored = await s.scalar(
            select(KnowledgeChunkModel.embedding).where(KnowledgeChunkModel.kb_id == "kb-errors")
        )
    assert stored is None  # no stand-in vector under the model's name

    monkeypatch.setattr(knowledge, "embed_text", failing)
    async with manager.session(tenant_org_id="test_org") as s:
        hits = await query_knowledge_base(s, "kb-errors", "test_org", "ERR_QUOTA_EXCEEDED")
        with pytest.raises(EmbeddingError):
            await ingest_document(s, "kb-errors", "test_org", "More", "another page")
    assert [hit["content"] for hit in hits] == ["Retry later when ERR_QUOTA_EXCEEDED appears"]


@pytest.mark.asyncio
async def test_a_hybrid_collection_finds_the_exact_code_the_vectors_miss(
    manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def embed(text: str, _model: str) -> list[float]:
        # The page holding the code is the furthest from every query.
        vector = [0.0] * 1536
        vector[1 if "E-4042" in text and "page" in text else 0] = 1.0
        return vector

    monkeypatch.setattr(knowledge, "embed_text", embed)
    async with manager.session(tenant_org_id="test_org") as s:
        pages = [f"general guidance number {n}" for n in range(8)]
        await _add_base(s, "kb-hybrid", "Hybrid", *pages, "page for code E-4042")
        await _add_base(
            s, "kb-vector", "Vector", *pages, "page for code E-4042", hybrid_search=False
        )
        hybrid = await query_knowledge_base(s, "kb-hybrid", "test_org", "E-4042", limit=3)
        vector_only = await query_knowledge_base(s, "kb-vector", "test_org", "E-4042", limit=3)

    assert "page for code E-4042" in [hit["content"] for hit in hybrid]
    assert "page for code E-4042" not in [hit["content"] for hit in vector_only]


@pytest.mark.asyncio
async def test_a_chunk_stored_without_a_model_is_still_found_once_there_is_one(
    manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_provider(_text: str, _model: str) -> None:
        return None

    async def model(_text: str, _model: str) -> list[float]:
        return [1.0] + [0.0] * 1535

    monkeypatch.setattr(knowledge, "embed_text", no_provider)
    async with manager.session(tenant_org_id="test_org") as s:
        await _add_base(s, "kb-early", "Early", "the badge code is 7781", hybrid_search=False)
    monkeypatch.setattr(knowledge, "embed_text", model)
    async with manager.session(tenant_org_id="test_org") as s:
        hits = await query_knowledge_base(s, "kb-early", "test_org", "badge code")

    assert [hit["content"] for hit in hits] == ["the badge code is 7781"]
