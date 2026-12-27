"""Knowledge Base ingestion, chunking, embedding generation, and pgvector cosine search."""

import asyncio
import hashlib
import logging
import math
import os
import re
import time
import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import ColumnElement, and_, case, func, literal, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.models import KnowledgeBaseModel, KnowledgeChunkModel, KnowledgeDocumentModel
from api.services.embeddings import EmbeddingError, organization_scope, provider_embedding
from api.services.ownership import visible_clause
from api.services.words import search_terms
from specifications.interfaces.llm import refuse_model_call_in_model_free_scope
from specifications.interfaces.ownership import Viewer

logger = logging.getLogger(__name__)

# Knowledge bases without a database (development and tests); the routes and moves read it.
_kb_fallback_store: dict[str, dict[str, Any]] = {
    "kb-architecture": {
        "id": "kb-architecture",
        "name": "Platform Architecture & RFCs",
        "description": "Architectural guidelines, ReAct state diagrams, and RFC contracts",
        "vector_index": "pgvector_hnsw_platform_docs",
        "embedding_model": "text-embedding-3-small (1536d)",
        "hybrid_search": True,
        "documents": {},
        "created_at": int(time.time()),
        "updated_at": int(time.time()),
    }
}


# Fallback deterministic pseudo-embedding generator (1536d) when external embedding API key is absent
def generate_deterministic_embedding(text: str, dim: int = 1536) -> list[float]:
    """Generate normalized 1536-dimensional embedding vector from text hash."""
    vector = [0.0] * dim
    clean = text.strip().lower()
    for i, word in enumerate(clean.split()):
        h = int(hashlib.sha256(f"{word}_{i % 64}".encode()).hexdigest(), 16)
        idx = h % dim
        vector[idx] += 1.0

    # Fallback if text is empty
    if sum(vector) == 0.0:
        h = int(hashlib.sha256(clean.encode() or b"empty").hexdigest(), 16)
        vector[h % dim] = 1.0

    norm = math.sqrt(sum(v * v for v in vector))
    if norm > 0:
        vector = [v / norm for v in vector]
    return vector


async def embed_text(text: str, model_name: str) -> list[float] | None:
    """The embedding of ``text``; ``None`` when no provider is configured. Raises
    ``EmbeddingError`` when the configured one cannot be used. What is stored is a model's
    vector or none: a stand-in one would stay wrong after the provider is fixed."""
    refuse_model_call_in_model_free_scope()
    return await provider_embedding(text, model_name)


async def compute_embedding(text: str, model_name: str = "text-embedding-3-small") -> list[float]:
    """The embedding of ``text``; a word-hash vector (keyword matching) when no provider is
    configured. Raises ``EmbeddingError`` when the configured one cannot be used: a pseudo
    vector stored in its place would stay wrong after the provider is fixed."""
    refuse_model_call_in_model_free_scope()
    vector = await provider_embedding(text, model_name)
    return vector if vector is not None else generate_deterministic_embedding(text)


def chunk_text(content: str, max_chars: int = 1200, overlap_chars: int = 150) -> list[str]:
    """Split content into overlapping text chunks honoring paragraph boundaries."""
    if len(content) <= max_chars:
        return [content.strip()] if content.strip() else []

    paragraphs = re.split(r"\n\s*\n", content)
    chunks: list[str] = []
    current_chunk = ""

    for para in paragraphs:
        cleaned_para = para.strip()
        if not cleaned_para:
            continue

        if len(current_chunk) + len(cleaned_para) + 2 <= max_chars:
            current_chunk = f"{current_chunk}\n\n{cleaned_para}".strip()
        else:
            if current_chunk:
                chunks.append(current_chunk)
            if len(cleaned_para) > max_chars:
                # Sub-chunk very long single paragraph
                step = max_chars - overlap_chars
                for i in range(0, len(cleaned_para), step):
                    sub = cleaned_para[i : i + max_chars].strip()
                    if sub:
                        chunks.append(sub)
                current_chunk = ""
            else:
                current_chunk = cleaned_para

    if current_chunk:
        chunks.append(current_chunk)

    return chunks


class IngestionLimitError(ValueError):
    """The document exceeds what one ingestion call may embed."""


# One document is embedded chunk by chunk, so an unbounded upload is both a memory and a
# provider-cost amplifier. The defaults hold a long book; deployments tune them by env.
DEFAULT_MAX_DOCUMENT_CHARS = 2_000_000
DEFAULT_MAX_CHUNKS_PER_DOCUMENT = 2_000
EMBEDDING_CONCURRENCY = 8


def _env_limit(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw.isdigit() and int(raw) >= 1 else default


def max_document_chars() -> int:
    return _env_limit("MAJORDOME_KB_MAX_DOCUMENT_CHARS", DEFAULT_MAX_DOCUMENT_CHARS)


def max_chunks_per_document() -> int:
    return _env_limit("MAJORDOME_KB_MAX_CHUNKS_PER_DOCUMENT", DEFAULT_MAX_CHUNKS_PER_DOCUMENT)


DEFAULT_EMBEDDING_MODEL = "text-embedding-3-small"


async def _embed_all(chunks: list[str], model: str) -> list[list[float] | None]:
    gate = asyncio.Semaphore(EMBEDDING_CONCURRENCY)

    async def embed(chunk: str) -> list[float] | None:
        async with gate:
            return await embed_text(chunk, model)

    return list(await asyncio.gather(*(embed(chunk) for chunk in chunks)))


async def ingest_document(
    session: AsyncSession,
    kb_id: str,
    org_id: str,
    title: str,
    content: str,
    source_type: str = "text",
    metadata_json: dict[str, Any] | None = None,
    embedding_model: str = DEFAULT_EMBEDDING_MODEL,
    user_id: str | None = None,
) -> KnowledgeDocumentModel:
    """Chunk and vectorize a document into knowledge_documents and knowledge_chunks, with the
    organization's embedding model (``memory.embedding_model``; queries use the same).
    ``user_id`` is who the embeddings are booked to."""
    if len(content) > max_document_chars():
        raise IngestionLimitError(
            f"Document is {len(content):,} characters; the limit is {max_document_chars():,}."
        )
    chunks_text = chunk_text(content)
    chunk_count = len(chunks_text)
    if chunk_count > max_chunks_per_document():
        raise IngestionLimitError(
            f"Document splits into {chunk_count:,} chunks; the limit is "
            f"{max_chunks_per_document():,}."
        )
    doc_id = f"doc-{uuid.uuid4().hex[:12]}"
    with organization_scope(org_id, user_id):
        vectors = await _embed_all(chunks_text, embedding_model)

    doc = KnowledgeDocumentModel(
        id=doc_id,
        kb_id=kb_id,
        org_id=org_id,
        title=title,
        source_type=source_type,
        content=content,
        chunk_count=chunk_count,
        metadata_json=metadata_json or {},
    )
    session.add(doc)

    logger.info(
        "Ingesting document '%s' (id=%s) into KB %s with %d chunks",
        title,
        doc_id,
        kb_id,
        chunk_count,
    )

    for idx, (c_text, vector) in enumerate(zip(chunks_text, vectors, strict=True)):
        chunk_id = f"chunk-{uuid.uuid4().hex[:12]}"
        chunk_model = KnowledgeChunkModel(
            id=chunk_id,
            doc_id=doc_id,
            kb_id=kb_id,
            org_id=org_id,
            chunk_index=idx,
            content=c_text,
            embedding=vector,
            token_count=max(1, len(c_text) // 4),
            metadata_json={"title": title, "chunk_index": idx},
        )
        session.add(chunk_model)

    # Flush, don't commit: the tenant context is transaction-local, so a commit here would
    # make the refresh (and the caller's next statement) run with no organization and, under
    # row-level security, see nothing. The caller's session context commits.
    await session.flush()
    await session.refresh(doc)
    return doc


# What one search returns to the agent, and how many collection names its answer spells out.
MAX_SEARCH_RESULTS = 10
MAX_NAMES_LISTED = 30
MAX_SEARCH_TERMS = 12
# Reciprocal rank fusion: the constant that keeps one ranking from deciding alone.
_RANK_CONSTANT = 60
_SIMPLE: Any = literal_column("'simple'")


async def query_knowledge_base(
    session: AsyncSession,
    kb_id: str,
    org_id: str,
    query_text: str,
    limit: int = 5,
    embedding_model: str = DEFAULT_EMBEDDING_MODEL,
) -> list[dict[str, Any]]:
    """The chunks of one collection that best answer ``query_text``."""
    hybrid = await session.scalar(
        select(KnowledgeBaseModel.hybrid_search).where(KnowledgeBaseModel.id == kb_id)
    )
    worded = [] if hybrid is False else [kb_id]
    return await _search_chunks(
        session, org_id, [kb_id], worded, query_text, limit, embedding_model
    )


async def _search_chunks(
    session: AsyncSession,
    org_id: str,
    kb_ids: Sequence[str],
    worded_ids: Sequence[str],
    query_text: str,
    limit: int,
    embedding_model: str,
) -> list[dict[str, Any]]:
    """Search ``kb_ids`` by meaning, and ``worded_ids`` (hybrid ones) also by their words, then
    merge the two rankings. What has no vector (no query one, or a chunk stored without a model)
    is searched by words in every collection."""
    try:
        with organization_scope(org_id):
            vector = await embed_text(query_text, embedding_model)
    except EmbeddingError as err:
        logger.warning("Searching %d knowledge bases by words only: %s", len(kb_ids), err)
        vector = None
    base = (
        select(
            KnowledgeChunkModel.id,
            KnowledgeChunkModel.content,
            KnowledgeChunkModel.chunk_index,
            KnowledgeChunkModel.kb_id,
            KnowledgeDocumentModel.title,
        )
        .join(KnowledgeDocumentModel, KnowledgeChunkModel.doc_id == KnowledgeDocumentModel.id)
        .where(KnowledgeChunkModel.org_id == org_id)
    )
    rankings: list[list[tuple[Any, float]]] = []
    if vector is not None:
        distance = KnowledgeChunkModel.embedding.cosine_distance(vector)
        rows = await session.execute(
            base.add_columns((1.0 - distance).label("score"))
            .where(KnowledgeChunkModel.kb_id.in_(list(kb_ids)))
            .where(KnowledgeChunkModel.embedding.is_not(None))
            .order_by(distance.asc())
            .limit(limit)
        )
        rankings.append([(row, float(row.score)) for row in rows.all()])
    else:
        worded_ids = kb_ids
    terms = search_terms(query_text)[:MAX_SEARCH_TERMS]
    if terms:
        document = func.to_tsvector(_SIMPLE, KnowledgeChunkModel.content)
        queries = [func.plainto_tsquery(_SIMPLE, term) for term in terms]
        any_term: ColumnElement[Any] = queries[0]
        for query in queries[1:]:
            any_term = any_term.op("||")(query)
        matched = sum((case((document.op("@@")(q), 1), else_=0) for q in queries), literal(0))
        rows = await session.execute(
            base.add_columns(matched.label("score"))
            .where(
                or_(
                    KnowledgeChunkModel.kb_id.in_(list(worded_ids)),
                    and_(
                        KnowledgeChunkModel.kb_id.in_(list(kb_ids)),
                        KnowledgeChunkModel.embedding.is_(None),
                    ),
                )
            )
            .where(document.op("@@")(any_term))
            .order_by(matched.desc(), func.ts_rank(document, any_term).desc())
            .limit(limit)
        )
        rankings.append([(row, int(row.score) / len(terms)) for row in rows.all()])
    return _fused(rankings, limit)


def _fused(rankings: Sequence[Sequence[tuple[Any, float]]], limit: int) -> list[dict[str, Any]]:
    """Reciprocal rank fusion of the rankings; a hit reports the score of the first that has it."""
    weights: dict[str, float] = {}
    hits: dict[str, dict[str, Any]] = {}
    for ranking in rankings:
        for rank, (row, score) in enumerate(ranking):
            key = str(row.id)
            weights[key] = weights.get(key, 0.0) + 1.0 / (_RANK_CONSTANT + rank)
            hits.setdefault(
                key,
                {
                    "id": key,
                    "content": str(row.content),
                    "chunk_index": int(row.chunk_index),
                    "kb_id": str(row.kb_id),
                    "title": str(row.title),
                    "score": round(max(0.0, min(1.0, score)), 4),
                },
            )
    best = sorted(weights, key=lambda key: (weights[key], hits[key]["score"]), reverse=True)
    return [hits[key] for key in best[:limit]]


def _names(collections: Sequence[Any]) -> str:
    listed = ", ".join(str(kb.name)[:80] for kb in collections[:MAX_NAMES_LISTED])
    more = len(collections) - MAX_NAMES_LISTED
    return f"{listed} (and {more} more)" if more > 0 else listed


async def search_knowledge(
    session: AsyncSession,
    *,
    org_id: str,
    user_id: str,
    query_text: str,
    kb_ref: str | None = None,
    limit: int = 5,
    allowed_kb_ids: Sequence[str] = (),
    embedding_model: str = DEFAULT_EMBEDDING_MODEL,
    team_ids: Sequence[str] = (),
) -> str:
    """Answer the agent's ``kb_search`` from the collections it may read.

    The candidates are the organization's collections, the member's teams' (``team_ids``) and
    their own personal ones,
    narrowed to the bound persona's ``allowed_kb_ids`` when it has any. ``kb_ref`` selects one
    by id or (case-insensitive) name; an unknown or disallowed reference lists what is
    available instead of silently searching something else.
    """
    stmt = select(KnowledgeBaseModel).where(
        KnowledgeBaseModel.org_id == org_id,
        visible_clause(KnowledgeBaseModel, Viewer(user_id=user_id, teams=frozenset(team_ids))),
    )
    if allowed_kb_ids:
        stmt = stmt.where(KnowledgeBaseModel.id.in_(list(allowed_kb_ids)))
    collections = list((await session.execute(stmt.order_by(KnowledgeBaseModel.name))).scalars())
    if not collections:
        return "No knowledge base is available to this agent."

    if kb_ref:
        wanted = kb_ref.strip().lower()
        chosen = [kb for kb in collections if kb.id == kb_ref or kb.name.lower() == wanted]
        if not chosen:
            return (
                f"Knowledge base '{kb_ref[:80]}' is not available to this agent. "
                f"Available: {_names(collections)}."
            )
        collections = chosen

    hits = await _search_chunks(
        session,
        org_id,
        [kb.id for kb in collections],
        [kb.id for kb in collections if kb.hybrid_search is not False],
        query_text,
        max(1, min(limit, MAX_SEARCH_RESULTS)),
        embedding_model,
    )
    searched = f"Knowledge bases searched: {_names(collections)}."
    if not hits:
        return f"No knowledge base entries matched '{query_text[:200]}'. {searched}"
    named = {kb.id: str(kb.name)[:80] for kb in collections}
    found = "\n\n".join(
        f"[{h['title'][:200]} - {named[h['kb_id']]} (score {h['score']})]\n{h['content']}"
        for h in hits
    )
    return f"{found}\n\n{searched}"
