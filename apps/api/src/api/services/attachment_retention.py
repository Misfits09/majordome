"""Deleting the bytes of uploaded files once the rows that named them expire or are gone.

The bytes are shared: the same file attached in two sessions, or by two organizations, is kept
once. When attachments expire, they go before their rows, so that a failure or a restart in between
leaves rows for the next sweep to try again; those of a deleted session are written down first
(``purge_log``). Never does it leave bytes that nothing names any more.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from sqlalchemy import select

from api.db.models import AttachmentModel
from api.db.session import DatabaseSessionManager
from api.services.blob_store import BlobStore, BlobStoreError

logger = logging.getLogger(__name__)

# A file written this recently may be an upload whose row is not saved yet.
UPLOAD_GRACE_SECONDS = 3600
_HASHES_PER_QUERY = 500

BlobName = tuple[str, str]  # sha256, file name


async def _files_named_elsewhere(
    manager: DatabaseSessionManager,
    org_ids: Sequence[str],
    files: set[BlobName],
    expired_ids: set[str],
) -> set[BlobName]:
    """Those of ``files`` that a row outside ``expired_ids`` names, in any organization."""
    hashes = sorted({sha256 for sha256, _ in files})
    named: set[BlobName] = set()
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


async def delete_unnamed_files(
    blobs: BlobStore,
    files: set[BlobName],
    now: int,
    manager: DatabaseSessionManager | None = None,
    org_ids: Sequence[str] = (),
    expired_ids: set[str] | None = None,
) -> set[BlobName]:
    """Delete the bytes of ``files`` that no row names but those of ``expired_ids``; what is still
    there, to try again. ``org_ids`` are all the organizations: with a ``manager`` each is asked."""
    if manager is not None and files:
        if not org_ids:
            return files  # Nothing says who else may name them.
        files = files - await _files_named_elsewhere(manager, org_ids, files, expired_ids or set())
    kept: set[BlobName] = set()
    for sha256, name in sorted(files):
        try:
            if not await blobs.delete(f"{sha256}/{name}", now - UPLOAD_GRACE_SECONDS):
                kept.add((sha256, name))
        except BlobStoreError as err:
            logger.warning("Could not delete the expired upload %s/%s: %s", sha256, name, err)
            kept.add((sha256, name))
    return kept


async def delete_expired_bytes(
    manager: DatabaseSessionManager,
    blobs: BlobStore,
    org_id: str,
    org_ids: Sequence[str],
    *,
    before: int,
    now: int,
) -> set[str]:
    """Delete the bytes only the attachments of ``org_id`` made before ``before`` name. Returns
    the attachments whose bytes are still there: their rows must stay for the next sweep."""
    async with manager.session(tenant_org_id=org_id) as session:
        rows = (
            await session.execute(
                select(AttachmentModel.id, AttachmentModel.sha256, AttachmentModel.name).where(
                    AttachmentModel.org_id == org_id, AttachmentModel.created_at < before
                )
            )
        ).all()
    files = {(row.sha256, row.name) for row in rows}
    expired_ids = {row.id for row in rows}
    kept = await delete_unnamed_files(blobs, files, now, manager, org_ids, expired_ids)
    return {row.id for row in rows if (row.sha256, row.name) in kept}
