"""Attachment ingestion for the web upload path.

One uploaded file is validated (MIME + per-org size cap), content-addressed by its
SHA-256, streamed into the session workspace and persisted as an ``attachments`` row so
it survives the request that carried it. Text-like files are also inlined under a byte
budget; images stay binary and reach the model as ``image_url`` blocks.

The service is deliberately storage-pluggable: with PostgreSQL configured it writes the
``attachments`` table under the tenant RLS context, and without a database (E2E runs)
it falls back to an in-memory registry, mirroring the session store. Either way a
failure raises a typed error so the caller can surface it instead of silently dropping
the file.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import re
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, ClassVar

from agent_core.context_policy import NOT_IN_WORKSPACE
from fastapi import UploadFile
from sandbox_driver.blobs import file_size, write_bytes
from sandbox_driver.exceptions import SandboxNotFoundError
from sqlalchemy import select

from api.auth.signed_token import get_session_secret
from api.db.models import AttachmentModel
from api.db.session import DatabaseSessionManager
from api.services.blob_store import BlobStore, BlobStoreError, blob_store_from_env
from specifications.interfaces.llm import AttachmentRef
from specifications.interfaces.sandbox import SandboxDriverProtocol, SandboxStatus

logger = logging.getLogger(__name__)

MAX_BYTES_ENV = "MAJORDOME_ATTACHMENT_MAX_BYTES"
INLINE_BYTES_ENV = "MAJORDOME_ATTACHMENT_INLINE_BYTES"
SIGNING_KEY_ENV = "MAJORDOME_ATTACHMENT_SIGNING_KEY"

DEFAULT_MAX_BYTES = 25 * 1024 * 1024
DEFAULT_INLINE_BYTES = 64 * 1024
# Tokens are short-lived: the cockpit fetches a preview immediately after upload, not
# long after, so a narrow window keeps a leaked URL from staying useful.
TOKEN_TTL_SECONDS = 15 * 60
# A sandbox that starts gets at most this many of its session's newest attachments.
MAX_COPIED_ATTACHMENTS = 100

IMAGE_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp"})
# Documents whose bytes the model cannot usefully receive as text are still accepted and
# referenced by workspace path so Tier-2 tools can open them.
BINARY_DOCUMENT_MIME_TYPES = frozenset(
    {
        "application/pdf",
        "application/octet-stream",
        "application/vnd.ms-excel",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    }
)
TEXT_MIME_TYPES = frozenset(
    {"application/json", "application/xml", "application/x-yaml", "application/yaml"}
)
TEXT_EXTENSIONS = frozenset(
    {
        ".log",
        ".txt",
        ".md",
        ".markdown",
        ".csv",
        ".tsv",
        ".json",
        ".diff",
        ".patch",
        ".yaml",
        ".yml",
        ".xml",
        ".ini",
        ".cfg",
        ".conf",
        ".toml",
    }
)

_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


class AttachmentError(Exception):
    """A user-facing attachment failure (unsupported type, too large, missing)."""


@dataclass
class AttachmentRecord:
    """A persisted attachment row, decoupled from the ORM entity."""

    id: str
    session_id: str
    org_id: str
    name: str
    mime: str
    size: int
    sha256: str
    workspace_path: str
    created_at: int


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw and raw.strip().isdigit():
        return int(raw.strip())
    return default


def _safe_name(name: str) -> str:
    """Reduce an uploaded filename to a single safe path segment."""
    basename = os.path.basename(name or "").strip() or "attachment"
    cleaned = _UNSAFE_NAME.sub("_", basename)
    # A leading dot would hide the file; leading dashes confuse shell tooling.
    return cleaned.lstrip(".").lstrip("-")[:255] or "attachment"


def _is_text(mime: str, name: str) -> bool:
    if mime.startswith("text/") or mime in TEXT_MIME_TYPES:
        return True
    return Path(name).suffix.lower() in TEXT_EXTENSIONS


def _validate_mime(mime: str, name: str) -> None:
    if mime in IMAGE_MIME_TYPES or mime in BINARY_DOCUMENT_MIME_TYPES or _is_text(mime, name):
        return
    raise AttachmentError(
        f"Unsupported attachment type '{mime or 'unknown'}'. "
        "Accepted: images, text files (.log, .txt, .md, .csv, .json, .diff) and PDF/office documents."
    )


def _workspace_path(sha256: str, name: str) -> str:
    return f"/workspace/.attachments/{sha256}/{name}"


class AttachmentService:
    """Validates, stores and dereferences session attachments."""

    # Without a database (E2E, development) the records live here, for every instance.
    _memory: ClassVar[dict[str, AttachmentRecord]] = {}

    def __init__(
        self,
        db_manager: DatabaseSessionManager | None,
        driver: SandboxDriverProtocol | None = None,
        *,
        max_bytes: int | None = None,
        inline_bytes: int | None = None,
    ) -> None:
        self._db = db_manager
        self._driver = driver
        self._max_bytes = max_bytes or _env_int(MAX_BYTES_ENV, DEFAULT_MAX_BYTES)
        self._inline_bytes = inline_bytes or _env_int(INLINE_BYTES_ENV, DEFAULT_INLINE_BYTES)
        self._blobs: BlobStore = blob_store_from_env()
        self._signing_key = self._resolve_signing_key()

    @staticmethod
    def _resolve_signing_key() -> bytes:
        configured = os.getenv(SIGNING_KEY_ENV)
        if configured:
            return configured.encode("utf-8")
        # Derived from the session secret, so that a link holds on every replica and after a
        # restart, without sharing the secret itself.
        secret = get_session_secret().encode("utf-8")
        return hmac.new(secret, b"majordome:attachment-retrieval", hashlib.sha256).digest()

    # -- storage ---------------------------------------------------------------

    async def store(
        self,
        *,
        session_id: str,
        org_id: str,
        file: UploadFile,
        name: str | None = None,
        org_cap_bytes: int | None = None,
    ) -> AttachmentRecord:
        """Validate and persist one uploaded file, deduping identical bytes per session."""
        filename = name or file.filename or "attachment"
        mime = (file.content_type or "application/octet-stream").split(";")[0].strip()
        _validate_mime(mime, filename)

        cap = org_cap_bytes or self._max_bytes
        data = await file.read()
        if len(data) > cap:
            raise AttachmentError(
                f"Attachment '{filename}' is {len(data)} bytes, exceeding the {cap} byte limit."
            )
        if not data:
            raise AttachmentError(f"Attachment '{filename}' is empty.")

        sha256 = hashlib.sha256(data).hexdigest()
        existing = await self._find_by_sha(session_id, org_id, sha256)
        if existing is not None:
            # Attaching it again brings back bytes that were lost since the first time.
            await self._write_blob(sha256, existing.name, data)
            await self._put_in_workspace(existing, data)
            return existing

        safe = _safe_name(filename)
        await self._write_blob(sha256, safe, data)
        record = AttachmentRecord(
            id=f"att_{uuid.uuid4().hex[:16]}",
            session_id=session_id,
            org_id=org_id,
            name=safe,
            mime=mime,
            size=len(data),
            sha256=sha256,
            workspace_path=_workspace_path(sha256, safe),
            created_at=int(time.time()),
        )
        await self._persist(record)
        # Recorded first: a sandbox that starts meanwhile finds it in the session's list.
        await self._put_in_workspace(record, data)
        return record

    async def store_bytes(
        self,
        *,
        session_id: str,
        org_id: str,
        user_id: str | None = None,
        name: str,
        mime: str,
        content: bytes,
    ) -> AttachmentRef:
        """Store non-HTTP bytes (e.g. a downloaded Slack file) through the same pipeline.

        This is the single ingestion entrypoint the Slack assistant injects, so web uploads
        and Slack files share one validation/dedupe/mirroring path. ``user_id``
        is accepted for signature parity with the web caller; the table is org/session scoped.
        """
        record = await self.store_content(
            session_id=session_id, org_id=org_id, name=name, mime=mime, content=content
        )
        return await self.build_ref(record)

    async def store_content(
        self, *, session_id: str, org_id: str, name: str, mime: str, content: bytes
    ) -> AttachmentRecord:
        """``store_bytes``, keeping the record (its id reads the bytes back later)."""
        from io import BytesIO

        from starlette.datastructures import Headers

        upload = UploadFile(
            BytesIO(content),
            filename=name,
            headers=Headers({"content-type": mime}),
        )
        return await self.store(session_id=session_id, org_id=org_id, file=upload, name=name)

    async def _write_blob(self, sha256: str, name: str, data: bytes) -> None:
        try:
            await self._blobs.put(f"{sha256}/{name}", data)
        except BlobStoreError as err:
            logger.exception("Could not store attachment %s", name)
            raise AttachmentError(f"Failed to store attachment bytes: {err}") from err

    async def _read_blob(self, record: AttachmentRecord) -> bytes:
        try:
            return await self._blobs.get(f"{record.sha256}/{record.name}")
        except BlobStoreError as err:
            raise AttachmentError(f"Attachment bytes are unavailable: {err}") from err

    async def _put_in_workspace(self, record: AttachmentRecord, data: bytes) -> None:
        """Give the session's running sandbox a file just attached. One that is not running is
        not started for it: it gets the session's attachments when it starts
        (``copy_to_sandbox``)."""
        await self._record_copy(
            record, refused=not await self._delivered(record.session_id, record, data)
        )

    async def copy_to_sandbox(self, sandbox_id: str, session_id: str, org_id: str) -> None:
        """Give the sandbox ``sandbox_id``, just started, the files attached to ``session_id``.

        A file already there is left alone. A failure is logged and never stops the start. Tool
        calls made together each start the sandbox, so this runs several times at once.
        """
        if self._driver is None:
            return
        try:
            records = await self.list_for_session(session_id, org_id)
            for record in records[-MAX_COPIED_ATTACHMENTS:]:
                delivered = await self._delivered(sandbox_id, record)
                if sandbox_id == session_id:  # a subagent's own sandbox says nothing of this one
                    await self._record_copy(record, refused=not delivered)
        except Exception:
            logger.exception("Could not give %s its attachments", sandbox_id)

    async def _delivered(
        self, sandbox_id: str, record: AttachmentRecord, data: bytes | None = None
    ) -> bool:
        """Copy the file; ``False`` only when a running sandbox was left without it. One that is
        not running gets it when it starts."""
        if self._driver is None:
            return True
        try:
            if await self._driver.get_status(sandbox_id) == SandboxStatus.RUNNING:
                await self._copy(sandbox_id, record, data)
            return True
        except SandboxNotFoundError:
            return True
        except Exception:
            logger.exception("Could not copy attachment %s into the sandbox", record.name)
        try:
            # Only the answer may have been lost, or another start have made the copy.
            await file_size(self._driver, sandbox_id, _workspace_path(record.sha256, record.name))
            return True
        except SandboxNotFoundError:
            return True
        except Exception:
            return False

    async def _copy(
        self, sandbox_id: str, record: AttachmentRecord, data: bytes | None = None
    ) -> None:
        """Copy the file unless the sandbox holds one there, which the agent may have edited."""
        assert self._driver is not None
        path = _workspace_path(record.sha256, record.name)
        try:
            await file_size(self._driver, sandbox_id, path)
            return
        except FileNotFoundError:
            pass
        content = await self._read_blob(record) if data is None else data
        try:
            await write_bytes(
                self._driver, sandbox_id, path, content, overwrite=False, max_bytes=len(content)
            )
        except FileExistsError:
            logger.debug("%s arrived meanwhile", path)

    async def _record_copy(self, record: AttachmentRecord, *, refused: bool) -> None:
        """Keep where the file is, or no path when the sandbox refused it, so that nobody is told
        it is there."""
        path = "" if refused else _workspace_path(record.sha256, record.name)
        if path == record.workspace_path:
            return
        record.workspace_path = path
        if self._db is not None:
            async with self._db.session(tenant_org_id=record.org_id) as session:
                model = await session.get(AttachmentModel, record.id)
                if model is not None:
                    model.workspace_path = path

    # -- forks -------------------------------------------------------------------

    async def records_for_fork(
        self, session_id: str, fork_id: str, org_id: str, attachment_ids: set[str]
    ) -> dict[str, AttachmentRecord]:
        """By their id in ``session_id``, the records a fork needs for the files its messages
        name: the same bytes under the fork's own ids, to keep once the fork exists. Each keeps
        its date, so that it expires with the file it came from."""
        if not attachment_ids:
            return {}
        return {
            record.id: replace(
                record,
                id=f"att_{uuid.uuid4().hex[:16]}",
                session_id=fork_id,
                workspace_path=_workspace_path(record.sha256, record.name),
            )
            for record in await self.list_for_session(session_id, org_id)
            if record.id in attachment_ids
        }

    async def keep_fork_records(self, records: Sequence[AttachmentRecord]) -> None:
        """Keep them, and give the fork's sandbox the files if it already runs."""
        for record in records:
            await self._persist(record)
        if records:
            await self.copy_to_sandbox(
                records[0].session_id, records[0].session_id, records[0].org_id
            )

    # -- persistence -----------------------------------------------------------

    def _model_to_record(self, model: AttachmentModel) -> AttachmentRecord:
        return AttachmentRecord(
            id=model.id,
            session_id=model.session_id,
            org_id=model.org_id,
            name=model.name,
            mime=model.mime,
            size=model.size,
            sha256=model.sha256,
            workspace_path=model.workspace_path,
            created_at=model.created_at,
        )

    async def _find_by_sha(
        self, session_id: str, org_id: str, sha256: str
    ) -> AttachmentRecord | None:
        if self._db is None:
            for record in self._memory.values():
                if (
                    record.session_id == session_id
                    and record.org_id == org_id
                    and record.sha256 == sha256
                ):
                    return record
            return None
        async with self._db.session(tenant_org_id=org_id) as session:
            result = await session.execute(
                select(AttachmentModel).where(
                    AttachmentModel.session_id == session_id,
                    AttachmentModel.sha256 == sha256,
                )
            )
            model = result.scalar_one_or_none()
            return self._model_to_record(model) if model else None

    async def _persist(self, record: AttachmentRecord) -> None:
        if self._db is None:
            self._memory[record.id] = record
            return
        async with self._db.session(tenant_org_id=record.org_id) as session:
            session.add(
                AttachmentModel(
                    id=record.id,
                    session_id=record.session_id,
                    org_id=record.org_id,
                    name=record.name,
                    mime=record.mime,
                    size=record.size,
                    sha256=record.sha256,
                    workspace_path=record.workspace_path,
                    created_at=record.created_at,
                )
            )

    @classmethod
    def forget_in_memory(cls, org_id: str, session_id: str) -> set[tuple[str, str]]:
        """Without a database: drop a deleted session's files; the names of their bytes."""
        theirs = {
            id_: record
            for id_, record in cls._memory.items()
            if record.session_id == session_id and record.org_id == org_id
        }
        for id_ in theirs:
            del cls._memory[id_]
        return {(record.sha256, record.name) for record in theirs.values()}

    @classmethod
    def names_in_memory(cls) -> set[tuple[str, str]]:
        """Without a database: the bytes that some session still names."""
        return {(record.sha256, record.name) for record in cls._memory.values()}

    async def get(self, attachment_id: str, org_id: str) -> AttachmentRecord | None:
        """Fetch one attachment, tenant-scoped by RLS (or the in-memory org key)."""
        if self._db is None:
            record = self._memory.get(attachment_id)
            if record is None or record.org_id != org_id:
                return None
            return record
        async with self._db.session(tenant_org_id=org_id) as session:
            model = await session.get(AttachmentModel, attachment_id)
            if model is None:
                return None
            return self._model_to_record(model)

    async def list_for_session(self, session_id: str, org_id: str) -> list[AttachmentRecord]:
        """List a session's attachments, newest last."""
        if self._db is None:
            return sorted(
                (
                    r
                    for r in self._memory.values()
                    if r.session_id == session_id and r.org_id == org_id
                ),
                key=lambda r: r.created_at,
            )
        async with self._db.session(tenant_org_id=org_id) as session:
            result = await session.execute(
                select(AttachmentModel)
                .where(AttachmentModel.session_id == session_id)
                .order_by(AttachmentModel.created_at)
            )
            return [self._model_to_record(model) for model in result.scalars().all()]

    # -- model dereferencing ---------------------------------------------------

    async def build_ref(self, record: AttachmentRecord) -> AttachmentRef:
        """Turn a stored row into the payload the gateway formats for the model.

        Images carry their bytes for an ``image_url`` block; text-like files carry their
        content, truncated to the inline budget so one large log cannot blow the context.
        """
        is_image = record.mime in IMAGE_MIME_TYPES
        if is_image:
            data = await self._read_blob(record)
            return AttachmentRef(
                name=record.name,
                mime=record.mime,
                attachment_id=record.id,
                sha256=record.sha256,
                size=record.size,
                workspace_path=record.workspace_path,
                is_image=True,
                data=data,
            )
        if _is_text(record.mime, record.name):
            data = await self._read_blob(record)
            text = data[: self._inline_bytes].decode("utf-8", errors="replace")
            if len(data) > self._inline_bytes:
                whole = (
                    f"the whole file is at {record.workspace_path} in the sandbox"
                    if record.workspace_path
                    else f"the whole file was {NOT_IN_WORKSPACE}"
                )
                text += f"\n… [attachment truncated at the inline byte budget; {whole}]"
            return AttachmentRef(
                name=record.name,
                mime=record.mime,
                attachment_id=record.id,
                sha256=record.sha256,
                size=record.size,
                workspace_path=record.workspace_path,
                is_image=False,
                text=text,
            )
        # Binary document: referenced by workspace path, no bytes sent to the model.
        return AttachmentRef(
            name=record.name,
            mime=record.mime,
            attachment_id=record.id,
            sha256=record.sha256,
            size=record.size,
            workspace_path=record.workspace_path,
            is_image=False,
        )

    async def resolve_refs(
        self, session_id: str, org_id: str, attachment_ids: list[str]
    ) -> list[AttachmentRef]:
        """Resolve accepted attachment ids for the *current* turn.

        A missing id is skipped rather than failing the whole turn: the user may have
        pasted an id from another session, and the rest of the turn is still answerable.
        Tenant scoping is enforced by ``get`` so another org's id resolves to nothing.
        """
        records = await self._of_session(session_id, org_id, attachment_ids)
        return [await self.build_ref(record) for record in records]

    async def message_files(
        self, session_id: str, org_id: str, attachment_ids: list[str]
    ) -> list[dict[str, Any]]:
        """What a stored message keeps of its files: which they are, never their content."""
        records = await self._of_session(session_id, org_id, attachment_ids)
        return [{"id": r.id, "name": r.name, "mime": r.mime, "size": r.size} for r in records]

    async def _of_session(
        self, session_id: str, org_id: str, attachment_ids: list[str]
    ) -> list[AttachmentRecord]:
        found: list[AttachmentRecord] = []
        for attachment_id in attachment_ids:
            record = await self.get(attachment_id, org_id)
            if record is None or record.session_id != session_id:
                logger.warning(
                    "Ignoring unknown attachment id %s for session %s", attachment_id, session_id
                )
                continue
            found.append(record)
        return found

    # -- signed retrieval ------------------------------------------------------

    def issue_token(self, attachment_id: str, org_id: str) -> str:
        """Issue a short-lived HMAC token authorising a preview fetch."""
        expiry = int(time.time()) + TOKEN_TTL_SECONDS
        payload = f"{attachment_id}:{org_id}:{expiry}"
        signature = hmac.new(self._signing_key, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        raw = f"{expiry}:{signature}"
        return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")

    def verify_token(self, token: str, attachment_id: str, org_id: str) -> bool:
        """Constant-time validation of a retrieval token, rejecting expired ones."""
        try:
            decoded = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
            expiry_str, signature = decoded.split(":", 1)
            expiry = int(expiry_str)
        except (ValueError, UnicodeDecodeError):
            return False
        if expiry < int(time.time()):
            return False
        payload = f"{attachment_id}:{org_id}:{expiry}"
        expected = hmac.new(self._signing_key, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature)

    async def preview_data_url(self, record: AttachmentRecord) -> str | None:
        """A data URL for image previews; ``None`` when the bytes are not an image."""
        if record.mime not in IMAGE_MIME_TYPES:
            return None
        try:
            data = await self._read_blob(record)
        except AttachmentError:
            # Its bytes are gone (expired): the record is still listed.
            logger.warning("No preview for %s: its bytes are unavailable", record.id)
            return None
        encoded = base64.b64encode(data).decode("ascii")
        return f"data:{record.mime};base64,{encoded}"

    async def read_bytes(self, record: AttachmentRecord) -> bytes:
        """Public accessor for an attachment's stored bytes (signed retrieval)."""
        return await self._read_blob(record)


def record_response(record: AttachmentRecord, preview: str | None) -> dict[str, Any]:
    """Serialise an attachment row for the REST response."""
    return {
        "attachment_id": record.id,
        "name": record.name,
        "mime": record.mime,
        "size": record.size,
        "sha256": record.sha256,
        "workspace_path": record.workspace_path,
        "preview": preview,
    }
