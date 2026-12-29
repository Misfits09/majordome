"""Slack ``files[]`` ingestion into the shared attachment pipeline.

Slack delivers uploaded files as metadata on the ``app_mention`` / ``message`` event. The
bytes live behind ``url_private`` and require the bot token as a bearer credential, so they
must be downloaded before the model can see them.

This module deliberately does **not** re-implement storage or vision: it downloads the
bytes and delegates each file to the shared attachment service (S5's
``services/attachments.py``) through an injected ``ingest_attachment_fn``. That keeps a
single pipeline for web uploads and Slack uploads, as the spec requires. The exact call
the assistant makes is documented in the session report under "orchestrator changes
needed".
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from agent_core.tools.safe_http import safe_download

from specifications.interfaces.llm import AttachmentRef

__all__ = [
    "FileDownloader",
    "IngestionResult",
    "SlackHttpFileDownloader",
    "SlackUploadedFile",
    "download_problem",
    "extract_uploaded_files",
    "ingest_slack_files",
    "missing_files_note",
    "needs_lookup",
    "unreadable_files",
]

# Text-like MIME types are inlined by the attachment service; images become vision blocks.
_IMAGE_MIME_PREFIX = "image/"
# Where Slack serves the files it hosts: the only hosts a token is ever sent to.
SLACK_FILE_HOSTS = frozenset({"files.slack.com", "files.slack-gov.com"})
# What one message attachment may download (the attachment service's own default cap).
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
MAX_NOTED_FILES = 10


@dataclass(frozen=True)
class SlackUploadedFile:
    """The subset of a Slack ``file`` object the ingestion path needs."""

    file_id: str
    name: str
    mime: str
    size: int
    url_private: str
    url_private_download: str | None = None
    # Hosted elsewhere (Google Drive, a remote file an app added): Slack only links to it.
    external: bool = False

    @property
    def is_image(self) -> bool:
        return self.mime.startswith(_IMAGE_MIME_PREFIX)


def extract_uploaded_files(event: Mapping[str, Any]) -> list[SlackUploadedFile]:
    """Extract uploadable Slack files from a Bolt event, ignoring malformed entries.

    Slack file IDs are prefixed ``F``. Entries without a private URL or a name are
    unusable (a deleted file) and are skipped rather than surfacing a half-built
    attachment.
    """
    raw_files = event.get("files")
    if not isinstance(raw_files, list):
        return []
    extracted: list[SlackUploadedFile] = []
    for raw in raw_files:
        if not isinstance(raw, Mapping):
            continue
        url = raw.get("url_private") or raw.get("url_private_download")
        file_id = str(raw.get("id") or "")
        name = str(raw.get("name") or "")
        if not url or not file_id or not name:
            continue
        extracted.append(uploaded_file(raw, file_id, name, str(url)))
    return extracted


# How Slack marks a file it does not give: why, for the person and the agent.
_WITHHELD_MODES = {
    "tombstone": "it was deleted",
    "hidden_by_limit": "Slack hides it (the workspace's plan)",
}
NO_ADDRESS = "Slack gave no address to read it from"


def needs_lookup(raw: Mapping[str, Any]) -> bool:
    """Whether the event only names the file (Slack Connect): ``files.info`` describes it."""
    if raw.get("mode") in _WITHHELD_MODES or not raw.get("id"):
        return False
    has_address = raw.get("url_private") or raw.get("url_private_download")
    return raw.get("file_access") == "check_file_info" or not has_address


def unreadable_files(raw_files: Sequence[Mapping[str, Any]]) -> list[str]:
    """What ``extract_uploaded_files`` leaves out, each with the reason."""
    missing = []
    for raw in raw_files:
        if extract_uploaded_files({"files": [raw]}):
            continue
        reason = _WITHHELD_MODES.get(str(raw.get("mode") or ""), NO_ADDRESS)
        missing.append(f"{raw.get('name') or raw.get('title') or 'a file'}: {reason}")
    return missing


def missing_files_note(failures: Sequence[str], ignored: int, limit: int) -> str:
    """What the agent is told of the files it does not have; bounded, whatever their names."""
    lines = [f"- {' '.join(failure.split())[:200]}" for failure in failures[:MAX_NOTED_FILES]]
    more = ignored + max(0, len(failures) - MAX_NOTED_FILES)
    if more:
        lines.append(f"- {more} more (at most {limit} per message are read)")
    if not lines:
        return ""
    return "Files attached to this message that you do NOT have (say so if they matter):\n" + (
        "\n".join(lines)
    )


def uploaded_file(
    raw: Mapping[str, Any], file_id: str, name: str, url_private: str
) -> SlackUploadedFile:
    """A Slack ``file`` object as the downloader takes it."""
    download = raw.get("url_private_download")
    return SlackUploadedFile(
        file_id=file_id,
        name=name,
        mime=str(raw.get("mimetype") or "application/octet-stream"),
        size=int(raw.get("size") or 0),
        url_private=url_private,
        url_private_download=str(download) if download else None,
        external=is_external(raw),
    )


def is_external(raw: Mapping[str, Any]) -> bool:
    return bool(raw.get("is_external")) or raw.get("mode") == "external"


def download_problem(file: SlackUploadedFile, max_bytes: int) -> str | None:
    """Why ``file`` is not downloaded, decided before any request."""
    if file.external:
        return "it is hosted outside Slack; upload the file itself"
    if file.size > max_bytes:
        return f"it is over {max_bytes // (1024 * 1024)} MB"
    return None


class FileDownloader(Protocol):
    """Downloads the bytes of one Slack file (bearer-authenticated)."""

    async def download(self, file: SlackUploadedFile) -> bytes: ...


@dataclass
class IngestionResult:
    """Outcome of one turn's file ingestion, including the bounded-overflow count."""

    attachments: list[AttachmentRef] = field(default_factory=list)
    ignored: int = 0
    failures: list[str] = field(default_factory=list)


class SlackHttpFileDownloader:
    """Fetches Slack-hosted files with the token, over the SSRF-safe client: from Slack's file
    hosts only, with a deadline and a size cap."""

    def __init__(
        self,
        bot_token: str,
        timeout_seconds: float = 30.0,
        max_bytes: int = MAX_ATTACHMENT_BYTES,
    ) -> None:
        self._bot_token = bot_token
        self._timeout_seconds = timeout_seconds
        self._max_bytes = max_bytes

    async def download(self, file: SlackUploadedFile) -> bytes:
        return await safe_download(
            file.url_private_download or file.url_private,
            allowed_hosts=SLACK_FILE_HOSTS,
            headers={"Authorization": f"Bearer {self._bot_token}"},
            max_bytes=self._max_bytes,
            timeout_seconds=self._timeout_seconds,
        )


IngestAttachmentFn = Callable[..., Awaitable[AttachmentRef] | AttachmentRef]


async def ingest_slack_files(
    *,
    files: Sequence[SlackUploadedFile],
    session_id: str,
    org_id: str,
    user_id: str,
    max_attachments: int,
    downloader: FileDownloader,
    ingest_attachment_fn: IngestAttachmentFn,
) -> IngestionResult:
    """Download up to ``max_attachments`` files and hand each to the shared service.

    Attachments beyond the per-turn cap are counted as ``ignored`` rather than silently
    dropped, so the assistant can tell the user why some files were not read. A single
    failed download never aborts the others.
    """
    bounded = max(0, max_attachments)
    selected = list(files[:bounded])
    result = IngestionResult(ignored=max(0, len(files) - len(selected)))
    for file in selected:
        if problem := download_problem(file, MAX_ATTACHMENT_BYTES):
            result.failures.append(f"{file.name}: {problem}")
            continue
        try:
            content = await downloader.download(file)
            outcome = ingest_attachment_fn(
                session_id=session_id,
                org_id=org_id,
                user_id=user_id,
                name=file.name,
                mime=file.mime,
                content=content,
            )
            if inspect.isawaitable(outcome):
                outcome = await outcome
            result.attachments.append(outcome)
        except Exception as err:  # one bad file must not sink the turn
            result.failures.append(f"{file.name}: {err}")
    return result
