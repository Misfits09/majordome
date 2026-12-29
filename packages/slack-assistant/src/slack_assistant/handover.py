"""One post each, whichever replica holds the bot's connection.

The replica that connects a bot posts for it, and that replica changes: at every deployment, or
when its database connection drops. The one before may still be finishing a request, or be gone
in the middle of a post. So each post (a turn's result, a question, a document) is recorded on
the session before and after it is made, and the replica that takes over posts what it finds
missing: what the running turn waits for, and the results nobody posted.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from slack_assistant.turn_stream import SlackTurnStreamMixin, TurnView
from specifications.interfaces.session import SessionArtifact, SessionRecord, SessionSource
from specifications.interfaces.turn_marks import LatestTurn, latest_turn, open_gates

logger = logging.getLogger(__name__)

POSTS_KEY = "slack_posts"
MAX_POSTS_KEPT = 60
# Longer than any post takes: a claim this old was left by a replica that is gone.
CLAIM_SECONDS = 90.0
# How far back a new leader looks for results nobody posted.
CATCH_UP_SECONDS = 3600
MAX_CAUGHT_UP = 200

Post = Callable[[TurnView], Awaitable[None]]
Verdict = Literal["ours", "done", "busy", "unsure"]


@dataclass(frozen=True)
class _Claim:
    verdict: Verdict
    # When whoever has it, or left it, claimed it.
    since: float = 0.0


def posts_of(record: SessionRecord) -> dict[str, Any] | None:
    """The session's record of posts; None for a session from before there was one."""
    posts = (record.metadata or {}).get(POSTS_KEY)
    return posts if isinstance(posts, dict) else None


def start_posts(record: SessionRecord) -> None:
    if posts_of(record) is None:
        record.metadata = {**(record.metadata or {}), POSTS_KEY: {}}


def _write(record: SessionRecord, key: str, entry: dict[str, Any] | None) -> None:
    posts = {k: v for k, v in (posts_of(record) or {}).items() if k != key}
    if entry is not None:
        posts[key] = entry
    kept = dict(list(posts.items())[-MAX_POSTS_KEPT:])
    record.metadata = {**(record.metadata or {}), POSTS_KEY: kept}


def answer_key(turn_id: str) -> str:
    return f"answer:{turn_id}" if turn_id else ""


def request_id(*parts: str | None) -> str:
    """The id of a request's turn, the same on every replica: Slack may deliver a message to the
    next leader after the one before took it, and an accepted turn is run once."""
    return f"slack-{hashlib.sha256(':'.join(p or '' for p in parts).encode()).hexdigest()[:40]}"


def post_marker(session_id: str, key: str) -> str:
    """The ``block_id`` that tells a post in its thread."""
    return f"mj-{hashlib.sha256(f'{session_id}:{key}'.encode()).hexdigest()[:24]}"


def _marked(say: Callable[..., Any], marker: str) -> Callable[..., Awaitable[Any]]:
    async def say_marked(**message: Any) -> Any:
        blocks = message.get("blocks")
        if blocks:
            free = next((i for i, b in enumerate(blocks) if not b.get("block_id")), None)
            if free is not None:
                blocks = [*blocks]
                blocks[free] = {**blocks[free], "block_id": marker}
                message["blocks"] = blocks
        return await say(**message)

    return say_marked


class SlackHandoverMixin(SlackTurnStreamMixin):
    _list_artifacts_fn: Callable[[str, str], Awaitable[Sequence[SessionArtifact]]] | None

    # Provided by the delivery mixin.
    def _ensure_watcher(
        self, session_id: str, org_id: str, *, running: bool = False, late: bool = False
    ) -> None:
        raise NotImplementedError

    async def _thread_view(self, session_id: str, org_id: str) -> TurnView | None:
        raise NotImplementedError

    async def _post_ended_turn(
        self, view: TurnView, record: SessionRecord, turn: LatestTurn
    ) -> None:
        raise NotImplementedError

    # -- one post ----------------------------------------------------------------------------

    async def _post_once(self, view: TurnView, key: str, post: Post) -> bool:
        """Make ``post`` unless another replica did; whether this call made it.

        ``key`` names the post in its session; without one it is simply made. A post that fails
        is not recorded, so the next leader makes it."""
        claim = await self._claim(view, key) if key else None
        if claim is None:
            await post(view)
            return True
        if claim.verdict == "done":
            return False
        if claim.verdict == "busy":
            self._check_later(view, key, post, claim.since)
            return False
        if claim.verdict == "unsure" and await self._is_in_thread(view, key, claim.since):
            await self._settle(view, key, done=True)
            return False
        try:
            await post(
                replace(view, say_fn=_marked(view.say_fn, post_marker(view.session_id, key)))
            )
        except Exception:
            await self._settle(view, key, done=False)
            raise
        await self._settle(view, key, done=True)
        return True

    async def _claim(self, view: TurnView, key: str) -> _Claim | None:
        """Take the post, atomically; None when the session keeps no record of them."""
        if self.session_store is None or not view.org_id:
            return None
        found: list[_Claim] = []

        def take(record: SessionRecord) -> None:
            now = time.time()
            entry = (posts_of(record) or {}).get(key)
            if not isinstance(entry, dict):
                found.append(_Claim("ours"))
            elif entry.get("done"):
                found.append(_Claim("done"))
                return
            elif now - float(entry.get("at") or 0) < CLAIM_SECONDS:
                found.append(_Claim("busy", float(entry["at"])))
                return
            else:
                found.append(_Claim("unsure", float(entry.get("at") or 0)))
            _write(record, key, {"at": now})

        try:
            await self.session_store.mutate_session(view.session_id, view.org_id, take)
        except Exception as err:
            # Said twice at worst; not said at all is what nobody notices.
            logger.warning("Could not record a post of %s: %s", view.session_id, err)
            return None
        return found[-1] if found else None

    async def _settle(self, view: TurnView, key: str, *, done: bool) -> None:
        if self.session_store is None:
            return
        entry = {"at": time.time(), "done": True} if done else None
        try:
            await self.session_store.mutate_session(
                view.session_id, view.org_id, lambda record: _write(record, key, entry)
            )
        except Exception as err:
            logger.warning("Could not record a post of %s: %s", view.session_id, err)

    def _check_later(self, view: TurnView, key: str, post: Post, since: float) -> None:
        """Another replica is making this post: make it here if that one stops before it has."""

        async def check() -> None:
            await asyncio.sleep(max(0.0, since + CLAIM_SECONDS - time.time()) + 1)
            self._bind_tenant(view.org_id)
            if await self._is_wanted(view, key):
                await self._post_once(view, key, post)

        self._in_background(check(), f"check a post of {view.session_id}")

    async def _is_wanted(self, view: TurnView, key: str) -> bool:
        """Whether a delayed post still says something: not a question answered meanwhile."""
        if not key.startswith("gate:") or self.session_store is None:
            return True
        record = await self.session_store.get_session(
            view.session_id, view.org_id, include_history=False
        )
        return record is not None and key.removeprefix("gate:") in open_gates(record)

    def _in_background(self, work: Any, what: str) -> asyncio.Task[None]:
        async def run() -> None:
            try:
                await work
            except Exception:
                logger.exception("Slack could not %s", what)

        task = asyncio.create_task(run())
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    async def _is_in_thread(self, view: TurnView, key: str, since: float) -> bool:
        """Whether a post whose replica stopped before recording it reached Slack."""
        marker = post_marker(view.session_id, key)
        cursor = ""
        try:
            for _ in range(5):
                page = await self.app.client.conversations_replies(
                    channel=view.channel_id,
                    ts=view.thread_ts,
                    oldest=f"{since - 60:.6f}",
                    limit=200,
                    cursor=cursor or None,
                )
                messages = page.get("messages") or []
                if any(
                    block.get("block_id") == marker
                    for message in messages
                    for block in message.get("blocks") or []
                ):
                    return True
                cursor = str((page.get("response_metadata") or {}).get("next_cursor") or "")
                if not cursor:
                    break
        except Exception as err:
            logger.warning("Could not look for a post of %s: %s", view.session_id, err)
        return False

    # -- taking over ---------------------------------------------------------------------------

    async def _catch_up(self, org_id: str) -> None:
        """Show what this bot's sessions are doing, and post the results nobody posted."""
        if self.session_store is None:
            return
        self._bind_tenant(org_id)
        mine = {"slack_bot_id": self.bot.id if self.bot is not None else ""}
        running = await self.session_store.find_sessions(
            org_id, SessionSource.SLACK, mine, is_processing=True, limit=MAX_CAUGHT_UP
        )
        for record in running:
            self._ensure_watcher(record.session_id, org_id, running=True, late=True)
        recent = await self.session_store.find_sessions(
            org_id,
            SessionSource.SLACK,
            mine,
            updated_since=int(time.time()) - CATCH_UP_SECONDS,
            limit=MAX_CAUGHT_UP,
        )
        for record in recent:
            try:
                await self._post_missed_result(record)
            except Exception as err:
                logger.warning("Could not catch up with %s: %s", record.session_id, err)

    async def _post_missed_result(self, record: SessionRecord) -> bool:
        """Post the result of the session's latest turn when it ended and nobody did; whether
        that turn is over."""
        turn, posts = latest_turn(record), posts_of(record)
        if turn is None or not turn.ended:
            return False
        entry = (posts or {}).get(answer_key(turn.id)) or {}
        recent = turn.ended_at >= time.time() - CATCH_UP_SECONDS
        if posts is None or entry.get("done") or not recent:
            return True
        view = await self._thread_view(record.session_id, record.tenant_org_id)
        if view is not None and view.turn_id == turn.id:
            await self._post_ended_turn(view, record, turn)
        return True

    async def _share_missed_artifacts(self, view: TurnView) -> None:
        """The documents the turn made while nobody showed it."""
        if self._list_artifacts_fn is None or self.session_store is None:
            return
        try:
            record = await self.session_store.get_session(
                view.session_id, view.org_id, include_history=False
            )
            turn = latest_turn(record) if record is not None else None
            if turn is None or turn.id != view.turn_id:
                return
            artifacts = await self._list_artifacts_fn(view.session_id, view.org_id)
        except Exception as err:
            logger.warning("Could not list the documents of %s: %s", view.session_id, err)
            return
        for artifact in artifacts:
            if artifact.updated_at < turn.started_at:
                continue
            payload = {
                "id": artifact.id,
                "title": artifact.title,
                "filename": artifact.filename,
                "content": artifact.content,
                "version": artifact.version,
            }
            await self._share_artifact(payload, view, "📄 *Artifact*")
