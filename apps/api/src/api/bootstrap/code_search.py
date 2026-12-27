"""Session-scoped semantic code search bound to the tool registry."""

import os
from typing import Any

from agent_core.context import current_execution_ctx
from agent_core.tools.registry import ToolRegistry

from api.services.code_index import (
    DEFAULT_CACHE_MAX_BYTES,
    DEFAULT_CACHE_MAX_SESSIONS,
    DEFAULT_CACHE_TTL_SECONDS,
    DEFAULT_MAX_CHUNKS,
    DEFAULT_MAX_FILES,
    CodeEmbeddings,
    CodeIndexCache,
    build_code_index,
    related_code,
    survey_source_files,
)
from api.services.memory import configured_embedding_model
from api.services.settings import effective_settings
from specifications.interfaces.sandbox import SandboxDriverProtocol


def _int_setting(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw.isdigit() else default


def _code_index_budgets() -> tuple[int, int, float, int, int]:
    """Read the code-index budgets from the environment (tunable per deployment)."""
    return (
        _int_setting("MAJORDOME_CODE_INDEX_MAX_SESSIONS", DEFAULT_CACHE_MAX_SESSIONS),
        _int_setting("MAJORDOME_CODE_INDEX_MAX_BYTES", DEFAULT_CACHE_MAX_BYTES),
        float(_int_setting("MAJORDOME_CODE_INDEX_TTL_SECONDS", int(DEFAULT_CACHE_TTL_SECONDS))),
        _int_setting("MAJORDOME_CODE_INDEX_MAX_FILES", DEFAULT_MAX_FILES),
        _int_setting("MAJORDOME_CODE_INDEX_MAX_CHUNKS", DEFAULT_MAX_CHUNKS),
    )


def register_code_search(
    registry: ToolRegistry, driver: SandboxDriverProtocol | None, db_mgr: Any = None
) -> CodeIndexCache:
    """Bind what the semantic index adds to ``code_search`` (which finds definitions itself).

    The index is built on the first search that needs it, rebuilt when the files changed (an
    unchanged chunk is not embedded again), and cached per session in a bounded LRU + byte
    budget (``CodeIndexCache``), so a busy process cannot grow without limit. The cache is
    returned so the application can evict an entry when its session is deleted or archived.
    """
    max_sessions, max_bytes, ttl_seconds, max_files, max_chunks = _code_index_budgets()
    cache = CodeIndexCache(max_sessions=max_sessions, max_bytes=max_bytes, ttl_seconds=ttl_seconds)
    embeddings = CodeEmbeddings(db_mgr)

    async def _code_search(query: str, root: str, folder: str, file_glob: str | None) -> str:
        ctx = current_execution_ctx.get()
        session_id = ctx.session_id if ctx else None
        if not session_id or driver is None:
            return ""
        org_id = ctx.tenant_org_id if ctx else "default_org"
        model = configured_embedding_model(await effective_settings(db_mgr, org_id, "memory"))
        if not model:
            return ""
        survey = await survey_source_files(driver, session_id, max_files, root)
        index = cache.get(session_id)
        current = (root, survey.fingerprint, model)
        if index is None or (index.root, index.fingerprint, index.model) != current:
            index = await build_code_index(
                driver,
                session_id,
                max_files=max_files,
                max_chunks=max_chunks,
                max_bytes=max_bytes,
                embeddings=embeddings,
                org_id=org_id,
                model=model,
                root=root,
                survey=survey,
            )
            cache.put(session_id, index)
        return await related_code(index, query, folder, file_glob)

    registry.set_code_search_callback(_code_search)
    return cache
