"""An approval or a question of a session no Slack thread shows, sent to the one person it waits
for in a direct message: posted, answered and closed there.

The platform decides when to send one and keeps where it is (``DirectRequests``), so a click is
understood by any replica and long after a restart.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any, Protocol

from slack_assistant.artifacts import upload_file
from slack_assistant.block_kit import (
    build_decision_blocks,
    build_question_blocks,
    open_in_majordome_context,
)
from slack_assistant.gate_posts import GateFile, approval_card, approval_view, question_of
from slack_assistant.state import SlackAssistantState
from slack_assistant.text_limits import without_broadcasts
from specifications.interfaces.agent import AnswerNotTakenError

logger = logging.getLogger(__name__)

NOTICE_CHARS = 200
_VERDICTS = {
    "approved": "✅ *Approved*",
    "rejected": "❌ *Rejected*",
    "answered": "☑️ *Answered*",
}
NO_LONGER_WAITS = "⏹️ *No longer waiting for you*"


class DirectRequests(Protocol):
    """What the platform knows of the direct messages it had sent."""

    async def may_answer(self, session_id: str, gate_id: str, member_id: str | None) -> bool | None:
        """Whether the request sent directly is this member's to answer now; ``None`` when it
        was not sent directly."""
        ...

    async def answer_question(
        self,
        session_id: str,
        question_id: str,
        options: Sequence[str],
        text: str | None,
        member_id: str,
    ) -> None:
        """Answer in the session that asked. ``KeyError`` when nothing waits for it."""
        ...


class SlackDirectRequestsMixin(SlackAssistantState):
    direct_requests: DirectRequests | None = None

    @property
    def can_post(self) -> bool:
        return self._slack_api_ready

    async def post_request_card(
        self,
        *,
        slack_user_id: str,
        session_id: str,
        conversation: str,
        kind: str,
        payload: dict[str, Any],
    ) -> tuple[str, str] | None:
        """Send the card to the person; the (channel, message) it became, None when Slack took
        none."""
        if not self._slack_api_ready or not slack_user_id:
            return None
        policy = await self._load_org_policy(self.bot.org_id if self.bot is not None else "")
        link = self._session_link(policy, session_id)
        where = f"<{link}|in Majordome>" if link else "in Majordome"
        files: tuple[GateFile, ...] = ()
        if kind == "question":
            question = question_of(payload)
            blocks = build_question_blocks(question, session_id=session_id)
            text = question.question_text
        else:
            gate = approval_view(payload, attach=policy.long_output_to_file, where=where)
            blocks, files = approval_card(payload, gate, session_id=session_id), gate.files
            text = f"Approval required for {payload.get('action_type') or 'action'}"
        title = without_broadcasts(conversation[:NOTICE_CHARS]).replace("\n", " ")
        about = f"“{title}” waits for you, and you have no page of it open."
        blocks.append(open_in_majordome_context(link, about) or {})
        try:
            posted = await self.app.client.chat_postMessage(
                channel=slack_user_id, text=without_broadcasts(text[:NOTICE_CHARS]), blocks=blocks
            )
        except Exception as err:
            logger.warning("Request of %s not sent to %s: %s", session_id, slack_user_id, err)
            return None
        channel, ts = str(posted.get("channel") or ""), str(posted.get("ts") or "")
        await self._attach_to_request(channel, ts, files, where)
        return channel, ts

    async def _attach_to_request(
        self, channel: str, ts: str, files: tuple[GateFile, ...], where: str
    ) -> None:
        for file in files:
            sent = await upload_file(
                self.app.client,
                channel_id=channel,
                thread_ts=ts,
                filename=file.filename,
                content=file.content,
                title=file.title,
            )
            if not sent:
                note = f"I could not attach `{file.filename}`: read it {where} before you approve."
                try:
                    await self.app.client.chat_postMessage(channel=channel, thread_ts=ts, text=note)
                except Exception as err:
                    logger.warning("Missing file of %s not said: %s", ts, err)

    async def close_request_card(
        self, *, channel: str, message_ts: str, title: str, outcome: str
    ) -> bool:
        """The request is over: its message says how and loses its buttons."""
        if not self._slack_api_ready:
            return False
        verdict = _VERDICTS.get(outcome, NO_LONGER_WAITS)
        text = f"{verdict}: {without_broadcasts(title)}"
        try:
            await self.app.client.chat_update(
                channel=channel, ts=message_ts, text=text, blocks=build_decision_blocks(text)
            )
        except Exception as err:
            logger.warning("Request message %s not closed: %s", message_ts, err)
            return False
        return True

    async def _member_clicking(self, slack_user: str, team_id: str) -> str | None:
        org_id = await self._workspace_org(team_id or self.team_id or "")
        policy = await self._load_org_policy(org_id)
        member = await self._linked_member(slack_user, org_id, policy)
        return member[0] if member is not None else None

    async def _may_answer_directly(
        self, gate_id: str, session_id: str, slack_user: str, team_id: str
    ) -> bool | None:
        """Whether a request sent by direct message is this person's to answer; None for one
        that a thread shows."""
        if self.direct_requests is None or not (session_id and slack_user):
            return None
        member = await self._member_clicking(slack_user, team_id)
        return await self.direct_requests.may_answer(session_id, gate_id, member)

    async def _answer_directly(
        self,
        session_id: str,
        question_id: str,
        options: list[str],
        custom_text: str | None,
        body: dict[str, Any],
    ) -> bool | None:
        """Answer a question that was sent by direct message: in its own session, which goes on
        there. False when nothing waits for it any more, None when a thread shows it."""
        slack_user = str((body.get("user") or {}).get("id") or "")
        team_id = str((body.get("team") or {}).get("id") or "")
        if self.direct_requests is None or not slack_user:
            return None
        member = await self._member_clicking(slack_user, team_id)
        may = await self.direct_requests.may_answer(session_id, question_id, member)
        if may is None:
            return None
        if member is None or not may:
            raise AnswerNotTakenError("Only the person this question was sent to can answer it.")
        try:
            await self.direct_requests.answer_question(
                session_id, question_id, options, custom_text, member
            )
        except KeyError:
            return False
        except PermissionError as err:
            raise AnswerNotTakenError(str(err)) from err
        return True
