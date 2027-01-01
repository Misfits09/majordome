"""What the platform records of a completed tool call, whoever made it: the turn's agent, one of
its subagents or a client of the sandbox MCP."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from agent_core.tools.git_tools import (
    PUBLISHED_WITHOUT_PULL_REQUEST,
    PULL_REQUEST_CREATED,
    parse_pull_request_url,
)

from api.services import outbound_webhooks
from api.services.audit import AuditService
from api.services.metrics import record_tool_call
from api.services.mission_records import RUN_ID_KEY, note_pull_request
from api.services.pull_request_results import record_opened
from specifications.interfaces.session import SessionStoreProtocol

PUBLISHING_TOOLS = frozenset({"git_push", "git_open_pr"})


def published_result(result: object) -> bool:
    """Whether a publishing tool's result says a branch or pull request left the sandbox."""
    text = str(result or "")
    return text.startswith(
        ("Published ", "Pushed ", "Pull request opened", PUBLISHED_WITHOUT_PULL_REQUEST)
    )


@dataclass(frozen=True)
class CallRecorder:
    """Where one session's tool calls are recorded."""

    db_mgr: Any
    store: SessionStoreProtocol
    audit: AuditService
    org_id: str
    actor_user_id: str | None
    session_id: str
    metadata: Mapping[str, Any] | None
    agent_id: str | None = None
    team_id: str | None = None

    async def record(
        self,
        name: str,
        result: object,
        *,
        status: str,
        duration_ms: int,
        redaction_count: int = 0,
        subagent_id: str | None = None,
    ) -> None:
        """The metric and the audit row of the call and, for a publication, the audit row, the
        webhook, the pull request's result and its mission run. ``result`` is already redacted."""
        record_tool_call(name, duration_ms / 1000.0 or None)
        await self.audit.record_tool_call(
            org_id=self.org_id,
            actor_user_id=self.actor_user_id,
            session_id=self.session_id,
            tool_name=name,
            status=status,
            duration_ms=duration_ms,
            redacted=redaction_count > 0,
            redaction_count=redaction_count,
            subagent_id=subagent_id,
        )
        if name not in PUBLISHING_TOOLS or not published_result(result):
            return
        await self.audit.record_git_publish(
            org_id=self.org_id,
            actor_user_id=self.actor_user_id,
            session_id=self.session_id,
            tool_name=name,
            outcome=str(result).splitlines()[0],
            subagent_id=subagent_id,
        )
        if name == "git_open_pr" and (pull := parse_pull_request_url(str(result))):
            await self._pull_request_opened(pull, str(result))

    async def _pull_request_opened(self, pull: tuple[str, int], result: str) -> None:
        """Report the pull request to the organization's webhooks, and to the mission run it
        belongs to (its ``pull_request`` delivery checks it was opened)."""
        url = result.split(": ", 1)[-1].split()[0]
        await outbound_webhooks.emit(
            self.db_mgr,
            self.org_id,
            "pr.opened",
            {"session_id": self.session_id, "repository": pull[0], "number": pull[1], "url": url},
        )
        if result.startswith(PULL_REQUEST_CREATED):
            await record_opened(
                self.db_mgr, self.org_id, self.session_id, self.metadata, pull, url,
                agent_id=self.agent_id, team_id=self.team_id,
            )  # fmt: skip
        if isinstance(self.metadata, Mapping) and self.metadata.get(RUN_ID_KEY):
            await self.store.mutate_session(self.session_id, self.org_id, note_pull_request(url))
