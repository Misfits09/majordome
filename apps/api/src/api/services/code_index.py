"""Session-scoped semantic code index backing the ``code_search`` tool.

The index is built lazily from the sandbox workspace, chunked on line
boundaries, and embedded with the organization's embedding model (LiteLLM, with a
deterministic offline fallback). The index of a session is held in memory; each
chunk's embedding is kept in pgvector (``code_embeddings``, by content hash and
model), so an unchanged chunk is never embedded twice, in any session of the
organization or after a restart.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import posixpath
import re
import shlex
import time
import uuid
from array import array
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass, field

from agent_core.tools.globbing import glob_to_regex, whole_path_globs
from sandbox_driver.workspace import WORKSPACE
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from api.db.models import CodeEmbeddingModel
from api.services.embeddings import EmbeddingError, organization_scope
from api.services.knowledge import compute_embedding, generate_deterministic_embedding
from specifications.interfaces.sandbox import SandboxDriverProtocol

logger = logging.getLogger(__name__)

EXCLUDED_DIR_FRAGMENTS = (
    "/.git/",
    "/node_modules/",
    "/dist/",
    "/build/",
    "/target/",
    "/__pycache__/",
    "/.venv/",
    "/vendor/",
)

SOURCE_EXTENSIONS = (
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".go",
    ".rs",
    ".java",
    ".rb",
    ".c",
    ".h",
    ".cpp",
    ".hpp",
    ".md",
    ".toml",
    ".yaml",
    ".yml",
    ".json",
    ".sql",
)
# Cosine similarity under which a chunk is not about the query: an index always has a nearest
# chunk, however far from what was asked.
MIN_RELATED_SCORE = 0.3
RELATED_LIMIT = 5

DEFAULT_MAX_FILES = 300
DEFAULT_MAX_CHUNKS = 1500
CHUNK_LINES = 60
CHUNK_OVERLAP_LINES = 10
MAX_FILE_BYTES = 200_000

# Embeddings are stored as float32 rather than Python floats: a list of 1536 Python
# floats costs ~60 MB per full session, whereas ``array("f")`` costs ~9 MB. The index
# is a *cache* of derived data, so precision beyond float32 cosine ranking is not worth
# 6x the resident memory.
EMBEDDING_TYPECODE = "f"
EMBEDDING_BYTES = 4

# Per-chunk accounting overhead (dataclass + list slot + dict entry), so the byte
# budget tracks real resident cost rather than only payload bytes.
CHUNK_OVERHEAD_BYTES = 96

# Default cache budget for the whole process. A full session is ~9 MB, so 16 sessions
# (~144 MB) is a deliberate ceiling far below a 1Gi container limit, leaving room for
# the rest of the control plane.
DEFAULT_CACHE_MAX_SESSIONS = 16
DEFAULT_CACHE_MAX_BYTES = 192 * 1024 * 1024
DEFAULT_CACHE_TTL_SECONDS = 900.0


def to_embedding_vector(values: list[float]) -> array[float]:
    """Pack an embedding into a compact float32 array."""
    return array(EMBEDDING_TYPECODE, values)


@dataclass
class CodeChunk:
    """A retrievable unit of source code."""

    path: str
    start_line: int
    text: str


@dataclass
class IndexedChunk:
    """A code chunk paired with its compact embedding vector."""

    chunk: CodeChunk
    embedding: array[float]
    # Measured once: a search reads every vector of the index.
    norm: float = field(init=False)

    def __post_init__(self) -> None:
        self.norm = math.sqrt(math.sumprod(self.embedding, self.embedding))


@dataclass
class CodeIndex:
    """A searchable snapshot of the workspace, with its own resident byte count."""

    entries: list[IndexedChunk] = field(default_factory=list)
    byte_size: int = 0
    # The embedding model the chunks were embedded with: a query is embedded with the same one.
    model: str = "text-embedding-3-small"
    # The folder indexed, what its files looked like, and how many of them the index reached.
    root: str = WORKSPACE
    fingerprint: str = ""
    covered: int = 0
    total: int = 0

    @property
    def size(self) -> int:
        """Number of indexed chunks."""
        return len(self.entries)

    def add(self, path: str, start_line: int, text: str, vector: list[float]) -> None:
        """Append a chunk, packing the vector and updating the byte accounting."""
        embedding = to_embedding_vector(vector)
        self.entries.append(
            IndexedChunk(
                chunk=CodeChunk(path=path, start_line=start_line, text=text), embedding=embedding
            )
        )
        self.byte_size += len(embedding) * EMBEDDING_BYTES + len(text.encode("utf-8"))
        self.byte_size += len(path.encode("utf-8")) + CHUNK_OVERHEAD_BYTES

    def search(
        self, query_vector: Sequence[float], limit: int = 8, query_text: str | None = None
    ) -> list[tuple[float, CodeChunk]]:
        """Return the ``limit`` most similar chunks by cosine similarity with symbol boosting.

        It reads the whole index: tens of milliseconds, so async code runs it in a thread."""
        query_norm = math.sqrt(math.sumprod(query_vector, query_vector))
        scored = [(_cosine(query_vector, query_norm, e), e.chunk) for e in self.entries]
        if query_text:
            for idx, (score, chunk) in enumerate(scored):
                boost = _symbol_boost(chunk.text, query_text)
                if boost > 0.0:
                    scored[idx] = (min(1.0, score + boost), chunk)
        scored.sort(key=lambda item: item[0], reverse=True)
        return scored[: max(1, limit)]


def _cosine(query: Sequence[float], query_norm: float, entry: IndexedChunk) -> float:
    """Cosine similarity; 0 for a vector of another length (another model's: not comparable)."""
    if len(query) != len(entry.embedding) or not query_norm or not entry.norm:
        return 0.0
    return math.sumprod(query, entry.embedding) / (query_norm * entry.norm)


def chunk_source(
    text: str,
    chunk_lines: int = CHUNK_LINES,
    overlap_lines: int = CHUNK_OVERLAP_LINES,
) -> list[tuple[int, str]]:
    """Split source into overlapping (start_line, text) chunks on line boundaries."""
    lines = text.splitlines()
    if not lines:
        return []
    if len(lines) <= chunk_lines:
        return [(1, text.strip())]

    step = max(1, chunk_lines - overlap_lines)
    chunks: list[tuple[int, str]] = []
    for start in range(0, len(lines), step):
        window = lines[start : start + chunk_lines]
        if not window:
            break
        body = "\n".join(window).strip()
        if body:
            chunks.append((start + 1, body))
        if start + chunk_lines >= len(lines):
            break
    return chunks


def _is_indexable(path: str) -> bool:
    """Whether a workspace path should be indexed as source."""
    lowered = f"/{path.lstrip('/')}"
    if any(fragment in lowered for fragment in EXCLUDED_DIR_FRAGMENTS):
        return False
    return lowered.endswith(SOURCE_EXTENSIONS)


@dataclass(frozen=True)
class Survey:
    """The source files under a folder, as they are now."""

    paths: list[str]  # the ones an index would hold, relative to the folder
    total: int  # how many there are
    fingerprint: str  # changes when one of ``paths`` or the list of files does


async def survey_source_files(
    driver: SandboxDriverProtocol,
    session_id: str,
    limit: int = DEFAULT_MAX_FILES,
    root: str = WORKSPACE,
) -> Survey:
    """List the source files under ``root``. Only source files count against ``limit``: a
    repository's images or fixtures do not push its code out of the index."""
    folders = (fragment.strip("/") for fragment in EXCLUDED_DIR_FRAGMENTS)
    pruned = " -o ".join(f"-name {name}" for name in folders)
    kinds = " -o ".join(f"-name '*{extension}'" for extension in SOURCE_EXTENSIONS)
    command = (
        f"find {shlex.quote(root)} \\( {pruned} \\) -prune -o -type f \\( {kinds} \\) "
        f"-size -{MAX_FILE_BYTES}c -print 2>/dev/null | LC_ALL=C sort "
        f"| awk -v n={limit} 'NR<=n{{print}} END{{print \"total \" NR}}' "
        '| while IFS= read -r f; do case "$f" in "total "*) echo "$f";; *) cksum "$f";; esac; done'
    )
    result = await driver.exec_command(session_id=session_id, command=command, timeout_seconds=60)
    output = result.stdout or ""
    paths: list[str] = []
    total = 0
    for line in output.splitlines():
        if counted := re.fullmatch(r"total (\d+)", line.strip()):
            total = int(counted[1])
            continue
        summed = re.match(r"\d+ \d+ (/.*)", line)
        path = (summed[1] if summed else line.strip()).removeprefix(root.rstrip("/") + "/")
        if path and _is_indexable(path):
            paths.append(path)
    return Survey(
        paths=paths[:limit],
        total=max(total, len(paths)),
        fingerprint=hashlib.sha256(output.encode()).hexdigest(),
    )


def _budget_exhausted(index: CodeIndex, max_chunks: int, max_bytes: int) -> bool:
    """Whether either index budget has been reached."""
    if index.size >= max_chunks:
        logger.debug("Code index reached its chunk budget (%d); stopping.", max_chunks)
        return True
    if index.byte_size >= max_bytes:
        logger.info(
            "Code index reached its byte budget (%d bytes); stopping at %d chunks.",
            max_bytes,
            index.size,
        )
        return True
    return False


EMBEDDING_CONCURRENCY = 8
USE_NOTED_EVERY_SECONDS = 86_400


class CodeEmbeddings:
    """Embeddings of code chunks by content hash: read from ``code_embeddings`` before any is
    computed, and the new ones saved. Without a database they are kept in process memory."""

    def __init__(self, db_mgr: object | None = None) -> None:
        self._db = db_mgr
        self._memory: dict[tuple[str, str, str], list[float]] = {}

    @staticmethod
    def content_hash(model: str, text: str) -> str:
        return hashlib.sha256(f"{model}\0{text}".encode()).hexdigest()

    async def embed(self, org_id: str, model: str, texts: list[str]) -> list[list[float]]:
        hashes = [self.content_hash(model, text) for text in texts]
        known = await self._load(org_id, model, set(hashes))
        missing = {h: t for h, t in zip(hashes, texts, strict=True) if h not in known}
        gate = asyncio.Semaphore(EMBEDDING_CONCURRENCY)

        async def one(text: str) -> list[float]:
            async with gate:
                return await compute_embedding(text, model)

        with organization_scope(org_id):
            embedded = await asyncio.gather(*map(one, missing.values()))
        fresh = dict(zip(missing, embedded, strict=True))
        # A word-hash vector is not the model's: stored, it would outlive the missing provider.
        semantic = {
            h: v for h, v in fresh.items() if v != generate_deterministic_embedding(missing[h])
        }
        if semantic:
            await self._save(org_id, model, semantic)
        return [known.get(h) or fresh[h] for h in hashes]

    async def _load(self, org_id: str, model: str, hashes: set[str]) -> dict[str, list[float]]:
        if self._db is None:
            return {
                h: v
                for (o, m, h), v in self._memory.items()
                if o == org_id and m == model and h in hashes
            }
        async with self._db.session(tenant_org_id=org_id) as session:  # type: ignore[attr-defined]
            wanted = (
                CodeEmbeddingModel.org_id == org_id,
                CodeEmbeddingModel.model == model,
                CodeEmbeddingModel.content_hash.in_(hashes),
            )
            rows = await session.execute(
                select(CodeEmbeddingModel.content_hash, CodeEmbeddingModel.embedding).where(*wanted)
            )
            found = {h: [float(x) for x in v] for h, v in rows.all()}
            now = int(time.time())
            # Kept from retention, once a day. A row another session is noting is left to it: two
            # that waited for each other's rows would end in a deadlock.
            stale = (
                select(CodeEmbeddingModel.id)
                .where(*wanted, CodeEmbeddingModel.last_used_at < now - USE_NOTED_EVERY_SECONDS)
                .with_for_update(skip_locked=True)
            )
            await session.execute(
                update(CodeEmbeddingModel)
                .where(CodeEmbeddingModel.id.in_(stale))
                .values(last_used_at=now)
                .execution_options(synchronize_session=False)
            )
            return found

    async def _save(self, org_id: str, model: str, vectors: dict[str, list[float]]) -> None:
        if self._db is None:
            self._memory.update({(org_id, model, h): v for h, v in vectors.items()})
            return
        try:
            async with self._db.session(tenant_org_id=org_id) as session:  # type: ignore[attr-defined]
                # Two sessions may embed the same new chunk at once: the second insert is a no-op.
                await session.execute(
                    pg_insert(CodeEmbeddingModel)
                    .values(
                        [
                            {
                                "id": f"cemb_{uuid.uuid4().hex[:16]}",
                                "org_id": org_id,
                                "model": model,
                                "content_hash": h,
                                "embedding": v,
                                "created_at": int(time.time()),
                            }
                            for h, v in vectors.items()
                        ]
                    )
                    .on_conflict_do_nothing(constraint="uq_code_embeddings")
                )
        except Exception as err:
            logger.warning("Code embeddings not saved for %s: %s", org_id, err)


async def build_code_index(
    driver: SandboxDriverProtocol,
    session_id: str,
    max_files: int = DEFAULT_MAX_FILES,
    max_chunks: int = DEFAULT_MAX_CHUNKS,
    max_bytes: int = DEFAULT_CACHE_MAX_BYTES,
    *,
    embeddings: CodeEmbeddings | None = None,
    org_id: str = "default_org",
    model: str = "text-embedding-3-small",
    root: str = WORKSPACE,
    survey: Survey | None = None,
) -> CodeIndex:
    """Build a semantic index over the workspace source files.

    Stops as soon as the chunk or byte budget is exhausted, so a pathological
    workspace can never make the process allocate an unbounded index.
    """
    store = embeddings or CodeEmbeddings()
    files = survey or await survey_source_files(driver, session_id, max_files, root)
    index = CodeIndex(model=model, root=root, fingerprint=files.fingerprint, total=files.total)
    for path in files.paths:
        if _budget_exhausted(index, max_chunks, max_bytes):
            break
        try:
            content = await driver.read_file(session_id=session_id, path=posixpath.join(root, path))
        except Exception as err:
            logger.debug("Skipping unreadable file %s: %s", path, err)
            continue
        chunks = chunk_source(content)
        try:
            vectors = await store.embed(org_id, index.model, [body for _, body in chunks])
        except EmbeddingError as err:
            # Keyword search only, and nothing of it is saved: the next index asks again.
            logger.warning("Indexing %s by keyword: %s", session_id, err)
            return await build_code_index(
                driver,
                session_id,
                max_files=max_files,
                max_chunks=max_chunks,
                max_bytes=max_bytes,
                embeddings=store,
                org_id=org_id,
                model="",
                root=root,
                survey=files,
            )
        index.covered += 1
        for (start_line, body), vector in zip(chunks, vectors, strict=True):
            if _budget_exhausted(index, max_chunks, max_bytes):
                break
            index.add(path, start_line, body, vector)
    return index


SYMBOL_KEYWORDS = ("def", "class", "function", "type", "struct", "func", "interface", "fn")


def _symbol_boost(chunk_text: str, query_text: str) -> float:
    """Boost chunks that define matching functions, classes, or types (C5)."""
    clean = query_text.strip().lower()
    if not clean:
        return 0.0
    chunk_low = chunk_text.lower()
    for line in chunk_low.splitlines():
        stripped = line.strip()
        for kw in SYMBOL_KEYWORDS:
            if stripped.startswith(f"{kw} "):
                defn = stripped[len(kw) + 1 :]
                if clean in defn:
                    exact = any(
                        defn.startswith(f"{clean}{sep}")
                        for sep in ("(", ":", " ", "<", "[", "{", "\n")
                    )
                    return 0.35 if exact else 0.20
    return 0.0


async def search_code_index(
    index: CodeIndex, query: str, limit: int = 8
) -> list[tuple[float, CodeChunk]]:
    """Embed a query and retrieve the closest code chunks from the index."""
    if index.size == 0:
        return []
    try:
        query_vector = await compute_embedding(query, index.model)
    except EmbeddingError:
        query_vector = generate_deterministic_embedding(query)
    return await asyncio.to_thread(index.search, query_vector, limit, query)


def _shown_line(chunk: CodeChunk, words: set[str]) -> tuple[int, str]:
    """The line of a chunk that says most about the query, not just the chunk's first."""
    lines = chunk.text.splitlines() or [""]
    best = max(
        range(len(lines)),
        key=lambda n: (sum(word in lines[n].lower() for word in words), -n),
    )
    return chunk.start_line + best, lines[best].strip()[:160]


def format_results(results: list[tuple[float, CodeChunk]], query: str = "", root: str = "") -> str:
    """Render search results as a compact, model-friendly listing."""
    words = {word for word in re.findall(r"[a-z0-9]+", query.lower()) if len(word) > 2}
    lines = []
    for score, chunk in results:
        number, shown = _shown_line(chunk, words)
        lines.append(f"- {posixpath.join(root, chunk.path)}:{number} (score {score:.2f}) {shown}")
    return "\n".join(lines)


def _asked(path: str, folder: str, file_glob: str | None) -> bool:
    """Whether a file is one the search was asked to look in."""
    if path != folder and not path.startswith(folder.rstrip("/") + "/"):
        return False
    if not file_glob:
        return True
    globs = whole_path_globs(file_glob, folder)
    matched = any(re.search(glob_to_regex(glob.removeprefix("!")), path) for glob in globs)
    return matched != globs[0].startswith("!")


async def related_code(
    index: CodeIndex, query: str, folder: str, file_glob: str | None = None
) -> str:
    """What the semantic index adds to a search that found no definition: the chunks close
    enough to the query, among the files asked about, and how much of the folder was indexed.
    Empty without a real embedding model: a word hash ranks nothing by meaning."""
    if not index.model or index.size == 0:
        return ""
    try:
        vector = await compute_embedding(query, index.model)
    except EmbeddingError:
        return ""
    if vector == generate_deterministic_embedding(query):
        return ""
    close = [
        (score, chunk)
        for score, chunk in await asyncio.to_thread(index.search, vector, index.size)
        if score >= MIN_RELATED_SCORE
        and _asked(posixpath.join(index.root, chunk.path), folder, file_glob)
    ]
    if not close:
        return ""
    return (
        f"Close in meaning (semantic index of {index.covered} of {index.total} source files "
        f"under {index.root}; check before relying on it):\n"
        f"{format_results(close[:RELATED_LIMIT], query, index.root)}"
    )


class CodeIndexCache:
    """A bounded, TTL'd LRU cache of per-session code indexes.

    The index is derived data (rebuildable from the workspace at any time), so this
    class is the only thing that retains session state. It is bounded by *session
    count* and *total bytes* simultaneously: vectors dominate the footprint, and an
    unbounded process-resident cache is the most likely cause of an OOMKill in a
    long-lived pod serving many sessions.

    An index larger than the entire budget is refused rather than stored, and the
    refusal is counted so the condition is observable instead of silent.
    """

    def __init__(
        self,
        max_sessions: int = DEFAULT_CACHE_MAX_SESSIONS,
        max_bytes: int = DEFAULT_CACHE_MAX_BYTES,
        ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
        name: str = "code-index",
    ) -> None:
        if max_sessions < 1:
            raise ValueError("max_sessions must be at least 1")
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        self.max_sessions = max_sessions
        self.max_bytes = max_bytes
        self.ttl_seconds = ttl_seconds
        self.name = name
        self._entries: OrderedDict[str, tuple[float, CodeIndex]] = OrderedDict()
        self._hits = 0
        self._misses = 0
        self._evictions = 0
        self._refusals = 0

    @property
    def total_bytes(self) -> int:
        """Resident bytes across all cached indexes."""
        return sum(index.byte_size for _, index in self._entries.values())

    def get(self, session_id: str) -> CodeIndex | None:
        """Return a cached index, refreshing its LRU position, or ``None``."""
        entry = self._entries.get(session_id)
        if entry is None:
            self._misses += 1
            return None
        stored_at, index = entry
        if self.ttl_seconds > 0 and (time.time() - stored_at) > self.ttl_seconds:
            del self._entries[session_id]
            self._evictions += 1
            self._misses += 1
            logger.debug("%s: expired index for session %s", self.name, session_id)
            return None
        self._entries.move_to_end(session_id)
        self._hits += 1
        return index

    def put(self, session_id: str, index: CodeIndex) -> bool:
        """Cache an index, evicting least-recently-used sessions to stay in budget."""
        if index.byte_size > self.max_bytes:
            self._refusals += 1
            logger.warning(
                "%s: refusing to cache %d bytes for session %s (budget %d bytes)",
                self.name,
                index.byte_size,
                session_id,
                self.max_bytes,
            )
            return False
        self._entries.pop(session_id, None)
        self._entries[session_id] = (time.time(), index)
        self._enforce_budget()
        return True

    def _enforce_budget(self) -> None:
        """Evict least-recently-used entries until both budgets are satisfied."""
        while len(self._entries) > 1 and (
            len(self._entries) > self.max_sessions or self.total_bytes > self.max_bytes
        ):
            evicted_session, (_, evicted_index) = self._entries.popitem(last=False)
            self._evictions += 1
            logger.info(
                "%s: evicted session %s (%d bytes) to stay within %d sessions / %d bytes",
                self.name,
                evicted_session,
                evicted_index.byte_size,
                self.max_sessions,
                self.max_bytes,
            )

    def invalidate(self, session_id: str) -> bool:
        """Drop one session's index (session deleted/archived, or turn cancelled)."""
        return self._entries.pop(session_id, None) is not None

    def clear(self) -> None:
        """Drop every cached index."""
        self._entries.clear()

    def stats(self) -> dict[str, int | float]:
        """Snapshot for metrics and diagnostics."""
        return {
            "sessions": len(self._entries),
            "bytes": self.total_bytes,
            "max_sessions": self.max_sessions,
            "max_bytes": self.max_bytes,
            "hits": self._hits,
            "misses": self._misses,
            "evictions": self._evictions,
            "refusals": self._refusals,
        }
