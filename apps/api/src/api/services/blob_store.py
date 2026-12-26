"""Where uploaded files' bytes are kept: a folder, or an S3-compatible bucket.

A bucket is what several replicas share. The folder is for a single one, on a volume that
outlives its container.
"""

from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol

import anyio

logger = logging.getLogger(__name__)

ATTACHMENTS_DIR_ENV = "MAJORDOME_ATTACHMENTS_DIR"
S3_BUCKET_ENV = "MAJORDOME_ATTACHMENTS_S3_BUCKET"
DEFAULT_PREFIX = "attachments/"
_CONNECT_TIMEOUT_SECONDS = 5
_READ_TIMEOUT_SECONDS = 30


class BlobStoreError(Exception):
    """The bytes could not be kept or read back."""


class BlobStore(Protocol):
    """Content-addressed bytes, named ``<sha256>/<file name>``."""

    async def put(self, key: str, data: bytes) -> None: ...

    async def get(self, key: str) -> bytes: ...

    async def delete(self, key: str, written_before: float) -> bool:
        """Delete the bytes, or do nothing and answer False when they were written since
        ``written_before`` (epoch seconds). Bytes that are not there count as deleted."""
        ...


class DirectoryBlobStore:
    """Files under one folder."""

    def __init__(self, root: Path) -> None:
        self.root = root

    async def put(self, key: str, data: bytes) -> None:
        path = self.root / key

        def write() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            # Renamed whole, so a reader never sees half a file.
            partial = path.with_name(f".{uuid.uuid4().hex}.partial")
            partial.write_bytes(data)
            partial.replace(path)

        try:
            await anyio.to_thread.run_sync(write)
        except OSError as err:
            raise BlobStoreError(str(err)) from err

    async def get(self, key: str) -> bytes:
        try:
            return await anyio.to_thread.run_sync((self.root / key).read_bytes)
        except OSError as err:
            raise BlobStoreError(str(err)) from err

    async def delete(self, key: str, written_before: float) -> bool:
        path = self.root / key

        def remove() -> bool:
            try:
                if path.stat().st_mtime >= written_before:
                    return False
                # Its folder stays: an upload may be about to write there.
                path.unlink()
            except FileNotFoundError:
                pass
            return True

        try:
            return await anyio.to_thread.run_sync(remove)
        except OSError as err:
            raise BlobStoreError(str(err)) from err


@dataclass(frozen=True)
class S3Settings:
    bucket: str
    prefix: str = DEFAULT_PREFIX
    endpoint_url: str | None = None
    region: str | None = None
    access_key_id: str | None = None
    secret_access_key: str | None = None
    addressing_style: str = "auto"

    @classmethod
    def from_env(cls) -> S3Settings | None:
        def read(name: str) -> str | None:
            return os.getenv(f"MAJORDOME_ATTACHMENTS_S3_{name}", "").strip() or None

        bucket = read("BUCKET")
        if bucket is None:
            return None
        return cls(
            bucket=bucket,
            prefix=read("PREFIX") or DEFAULT_PREFIX,
            endpoint_url=read("ENDPOINT_URL"),
            region=read("REGION"),
            access_key_id=read("ACCESS_KEY_ID"),
            secret_access_key=read("SECRET_ACCESS_KEY"),
            addressing_style=read("ADDRESSING_STYLE") or "auto",
        )


@lru_cache(maxsize=4)
def _s3_client(settings: S3Settings) -> Any:
    import boto3  # type: ignore[import-untyped]
    from botocore.config import Config  # type: ignore[import-untyped]

    config = Config(
        connect_timeout=_CONNECT_TIMEOUT_SECONDS,
        read_timeout=_READ_TIMEOUT_SECONDS,
        retries={"max_attempts": 3, "mode": "standard"},
        s3={"addressing_style": settings.addressing_style},
        # Many S3-compatible stores refuse the checksums newer clients add by default.
        request_checksum_calculation="when_required",
        response_checksum_validation="when_required",
    )
    # Without keys of its own the client takes the usual AWS sources (role, environment).
    return boto3.session.Session().client(
        "s3",
        endpoint_url=settings.endpoint_url,
        region_name=settings.region,
        aws_access_key_id=settings.access_key_id,
        aws_secret_access_key=settings.secret_access_key,
        config=config,
    )


class S3BlobStore:
    """Objects in a bucket; ``earlier`` still answers for files saved before there was one."""

    def __init__(self, settings: S3Settings, earlier: BlobStore | None = None) -> None:
        self._settings = settings
        self._earlier = earlier

    def _object(self, key: str) -> dict[str, str]:
        return {"Bucket": self._settings.bucket, "Key": f"{self._settings.prefix}{key}"}

    async def put(self, key: str, data: bytes) -> None:
        def write() -> None:
            _s3_client(self._settings).put_object(Body=data, **self._object(key))

        try:
            await anyio.to_thread.run_sync(write)
        except Exception as err:
            raise BlobStoreError(f"S3: {err}") from err

    async def get(self, key: str) -> bytes:
        def read() -> bytes:
            answer = _s3_client(self._settings).get_object(**self._object(key))
            return bytes(answer["Body"].read())

        try:
            return await anyio.to_thread.run_sync(read)
        except Exception as err:
            if self._earlier is not None:
                try:
                    return await self._earlier.get(key)
                except BlobStoreError:
                    logger.debug("No earlier copy of %s either", key)
            raise BlobStoreError(f"S3: {err}") from err

    async def delete(self, key: str, written_before: float) -> bool:
        def remove() -> bool:
            from botocore.exceptions import ClientError  # type: ignore[import-untyped]

            client = _s3_client(self._settings)
            try:
                written = client.head_object(**self._object(key))["LastModified"]
                if written.timestamp() >= written_before:
                    return False
            except ClientError as err:
                # Without the right to list, S3 answers 403 for what is not there. Deleting
                # nothing succeeds, and fails by itself when it is not allowed.
                if err.response["ResponseMetadata"]["HTTPStatusCode"] not in (403, 404):
                    raise
            client.delete_object(**self._object(key))
            return True

        try:
            deleted = await anyio.to_thread.run_sync(remove)
        except Exception as err:
            raise BlobStoreError(f"S3: {err}") from err
        if deleted and self._earlier is not None:
            return await self._earlier.delete(key, written_before)
        return deleted


def blob_store_from_env() -> BlobStore:
    """The bucket when one is configured, else the folder."""
    configured = os.getenv(ATTACHMENTS_DIR_ENV)
    folder = DirectoryBlobStore(
        Path(configured)
        if configured
        else Path(os.path.join(os.path.sep, "tmp", "majordome_attachments"))
    )
    settings = S3Settings.from_env()
    return folder if settings is None else S3BlobStore(settings, earlier=folder)
