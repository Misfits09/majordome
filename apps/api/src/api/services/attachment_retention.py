"""Deleting the bytes of uploaded files when retention deletes the rows that name them.

The bytes are shared: the same file attached in two sessions, or by two organizations, is kept
once. They go before their rows, so that a failure or a restart in between leaves rows for the
next sweep to try again, never bytes that nothing names any more.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from sqlalchemy import ColumnElement, false, or_, select

from api.db.models import AttachmentModel, SessionModel
from api.db.session import DatabaseSessionManager
from api.services.blob_store import BlobStore, BlobStoreError

logger = logging.getLogger(__name__)

# A file written this recently may be an upload whose row is not saved yet.
UPLOAD_GRACE_SECONDS = 3600
_HASHES_PER_QUERY = 500

_File = tuple[str, str]  # sha256, name


async def _files_named_elsewhere(
    manager: DatabaseSessionManager,
    org_ids: Sequence[str],
    files: set[_File],
    expired_ids: set[str],
) -> set[_File]:
    """Those of ``files`` that a row outside ``expired_ids`` names, in any organization."""
    hashes = sorted({sha256 for sha256, _ in files})
    named: set[_File] = set()
    # One organization at a time: the schema owner may see only the one that is set.
    for org_id in org_ids:
        async with manager.session(tenant_org_id=org_id) as session:
            for start in range(0, len(hashes), _HASHES_PER_QUERY):
                rows = await session.execute(
                    select(AttachmentModel.id, AttachmentModel.sha256, AttachmentModel.name).where(
                        AttachmentModel.org_id == org_id,
                        AttachmentModel.sha256.in_(hashes[start : start + _HASHES_PER_QUERY]),
                    )
                )
                named |= {(sha256, name) for id_, sha256, name in rows if id_ not in expired_ids}
    return files & named


async def delete_expired_bytes(
    manager: DatabaseSessionManager,
    blobs: BlobStore,
    org_id: str,
    org_ids: Sequence[str],
    *,
    attachments_before: int | None,
    sessions_before: int | None,
    now: int,
) -> dict[str, str]:
    """Delete the bytes only expired attachments of ``org_id`` name: those older than their own
    window, and those of a session about to go. Returns the attachments (id to session) whose
    bytes are still there: their rows, and those sessions, must stay for the next sweep."""
    if attachments_before is None and sessions_before is None:
        return {}
    expired: ColumnElement[bool] = false()
    if attachments_before is not None:
        expired = or_(expired, AttachmentModel.created_at < attachments_before)
    if sessions_before is not None:
        old_sessions = select(SessionModel.id).where(
            SessionModel.org_id == org_id, SessionModel.updated_at < sessions_before
        )
        expired = or_(expired, AttachmentModel.session_id.in_(old_sessions))
    async with manager.session(tenant_org_id=org_id) as session:
        rows = (
            await session.execute(
                select(
                    AttachmentModel.id,
                    AttachmentModel.session_id,
                    AttachmentModel.sha256,
                    AttachmentModel.name,
                ).where(AttachmentModel.org_id == org_id, expired)
            )
        ).all()
    if not rows:
        return {}
    files = {(row.sha256, row.name) for row in rows}
    files -= await _files_named_elsewhere(manager, org_ids, files, {row.id for row in rows})
    kept: set[_File] = set()
    for sha256, name in sorted(files):
        try:
            if not await blobs.delete(f"{sha256}/{name}", now - UPLOAD_GRACE_SECONDS):
                kept.add((sha256, name))
        except BlobStoreError as err:
            logger.warning("Could not delete the expired upload %s/%s: %s", sha256, name, err)
            kept.add((sha256, name))
    return {row.id: row.session_id for row in rows if (row.sha256, row.name) in kept}
