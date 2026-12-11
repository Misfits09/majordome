"""Slack files the agent reads into its workspace, and files it posts with a message.

A file is read with the token the session reads with (the member's own, or the bot's), and only
when it was shared in a conversation the session may read. Posting goes through the same
confinement as any message (``_outbound_channel_allowed``): a file is a message.
"""

from __future__ import annotations

import inspect
import logging
import posixpath
from typing import Any

from agent_core.context import current_execution_ctx

from slack_assistant.access import SlackReadAccessMixin, _data
from slack_assistant.file_ingestion import SlackHttpFileDownloader, SlackUploadedFile

logger = logging.getLogger(__name__)

# What one read may download: what ``blobs.write_bytes`` copies into a sandbox.
MAX_READ_FILE_BYTES = 10 * 1024 * 1024
# Files one message may carry, each read from the sandbox (``read_bytes`` caps a file at 10 MB).
MAX_POSTED_FILES = 10


def _shared_in(file: dict[str, Any]) -> list[str]:
    """Every conversation the file was shared in, as Slack reports it."""
    channels: list[str] = []
    for key in ("channels", "groups", "ims"):
        channels.extend(str(c) for c in file.get(key) or [])
    shares = file.get("shares")
    if isinstance(shares, dict):
        for kind in ("public", "private"):
            channels.extend(str(c) for c in (shares.get(kind) or {}))
    return list(dict.fromkeys(channels))


def _size(count: int) -> str:
    if count < 1024:
        return f"{count} bytes"
    return f"{count / 1024:.0f} KB" if count < 1024 * 1024 else f"{count / 1024 / 1024:.1f} MB"


class SlackFilesMixin(SlackReadAccessMixin):
    """``slack_read_file`` and the files ``slack_send_message`` attaches."""

    def _slack_file_specs(self) -> list[tuple[str, str, dict[str, Any], Any]]:
        return [
            (
                "slack_read_file",
                "Download a Slack file (its id, F…, is listed under the message in a transcript) "
                "into your workspace, then read it with your file tools. Only files shared in a "
                "conversation you may read.",
                {
                    "type": "object",
                    "properties": {"file_id": {"type": "string", "description": "Slack file id."}},
                    "required": ["file_id"],
                },
                self._tool_read_file,
            )
        ]

    async def _tool_read_file(self, file_id: str) -> str:
        ctx = current_execution_ctx.get()
        if ctx is None or self._ingest_attachment_fn is None:
            return "Error: files cannot be saved in this session."
        if not self._slack_api_ready:
            return "Error: Slack API client is not connected."
        client = await self._read_client()
        try:
            file = _data(await client.files_info(file=file_id.strip())).get("file") or {}
        except Exception as err:
            return f"Error: Slack could not find file {file_id} ({err})."
        problem = await self._file_problem(file)
        if problem:
            return problem
        name, mime = str(file.get("name") or file_id), str(file.get("mimetype") or "")
        if not await self._workspace_ready(ctx):
            return "Error: this agent runs without a workspace, so a file cannot be saved."
        token = getattr(client, "token", None) or self.settings.slack_bot_token
        downloader = SlackHttpFileDownloader(
            token, self.settings.slack_file_download_timeout_seconds
        )
        try:
            content = await downloader.download(
                SlackUploadedFile(
                    file_id=str(file.get("id") or file_id),
                    name=name,
                    mime=mime or "application/octet-stream",
                    size=int(file.get("size") or 0),
                    url_private=str(file.get("url_private") or ""),
                    url_private_download=file.get("url_private_download"),
                )
            )
            stored = self._ingest_attachment_fn(
                session_id=ctx.session_id,
                org_id=ctx.tenant_org_id,
                user_id=ctx.tenant_user_id,
                name=name,
                mime=mime or "application/octet-stream",
                content=content,
            )
            ref = await stored if inspect.isawaitable(stored) else stored
        except Exception as err:
            logger.warning("slack_read_file %s failed: %s", file_id, err)
            return f"Error: unable to save {name} ({err})."
        return f"Saved {name} ({ref.mime}, {_size(ref.size)}) to {ref.workspace_path}."

    async def _workspace_ready(self, ctx: Any) -> bool:
        """Start the session's sandbox, as a file tool would: the stored file is copied into a
        running sandbox only."""
        if not ctx.policy.sandbox_enabled:
            return False
        ensure = getattr(ctx.callbacks, "ensure_sandbox", None)
        if ensure is not None:
            await ensure(ctx.session_id)
        return True

    async def _file_problem(self, file: dict[str, Any]) -> str | None:
        """Why the file may not be read here, or ``None``."""
        if not file.get("url_private"):
            return "Error: this file has no downloadable content (external or deleted)."
        if int(file.get("size") or 0) > MAX_READ_FILE_BYTES:
            return f"Error: the file is {_size(int(file['size']))}; at most {_size(MAX_READ_FILE_BYTES)}."
        if self._current_slack_context() is None and await self._member_token():
            return None  # Slack answered files.info with the member's token: they may see it.
        for channel in _shared_in(file):
            if await self._readable_channel(channel):
                return None
        return "Blocked: the file was not shared in a conversation this session may read."

    async def _post_files(
        self, channel: str, text: str, thread_ts: str | None, paths: list[str]
    ) -> str:
        """Upload the workspace files ``paths`` as one message with ``text``."""
        ctx = current_execution_ctx.get()
        if ctx is None or self._read_file_bytes_fn is None:
            return "Error: files cannot be read from this session's workspace."
        if len(paths) > MAX_POSTED_FILES:
            return f"Error: at most {MAX_POSTED_FILES} files per message."
        uploads: list[dict[str, Any]] = []
        for path in paths:
            try:
                content = await self._read_file_bytes_fn(ctx.session_id, path)
            except Exception as err:
                return f"Error: unable to read {path} ({err})."
            name = posixpath.basename(path) or "file"
            uploads.append({"file": content, "filename": name, "title": name})
        await self.app.client.files_upload_v2(
            channel=channel,
            thread_ts=thread_ts,
            initial_comment=text,
            file_uploads=uploads,
        )
        return f"Message with {len(uploads)} file(s) posted to {channel}."
