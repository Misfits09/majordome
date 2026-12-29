"""One renderer per Slack session: every turn of a Slack thread reaches it, whatever started it.

A turn used to be shown only while the Slack request that started it waited on it, so a wake
(CI, a review, a timer), a goal continuation, a turn a GitHub event started, a resumed turn or
a message sent from the web app on a Slack session never reached its thread. Here each Slack
session has one watcher on its event topic. A turn begins with the runner's ``turn_start``
status: a Slack request that started it registered how to show it (its ``say``, its streamed
reply, who asked) under the message id it sent, and gets the rendered outcome back to post;
any other turn is shown in the session's stored thread and posted here.

Watchers run where the bot's Socket Mode connection runs, the elected leader, so a turn is
posted once however many replicas run; the shared event bus brings them every replica's events.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from slack_assistant.handover import SlackHandoverMixin, answer_key
from slack_assistant.policy import SlackOrgPolicy
from slack_assistant.private_threads import PrivateThread
from slack_assistant.refusals import failure_notice
from slack_assistant.turn_stream import TurnOutcome, TurnView
from specifications.interfaces.agent import TurnOverlay
from specifications.interfaces.events import EventType, SessionEvent, organization_channel
from specifications.interfaces.session import SessionRecord
from specifications.interfaces.turn_marks import (
    LAST_TURN_ERROR_KEY,
    LatestTurn,
    latest_turn,
    open_gates,
)

logger = logging.getLogger(__name__)

# A watcher waiting for a registered turn that never begins gives up after this long.
IDLE_CLOSE_SECONDS = 600.0
# The runner returns right after publishing a turn's closing event; its watcher may still be
# rendering it.
FINAL_GRACE_SECONDS = 5.0
# The loader's text while the running turn has the message and has not reached it yet.
STEERED_STATUS = "Got your message, taking it into account..."


@dataclass
class _Registration:
    """How a Slack request wants its own turn shown, and the signal that it was."""

    view: TurnView
    done: asyncio.Future[None]


class SlackDeliveryMixin(SlackHandoverMixin):
    """Session watchers that render every turn of a Slack session into its thread."""

    _watchers: dict[str, asyncio.Task[None]]
    _registrations: dict[str, _Registration]
    _org_watchers: dict[str, asyncio.Task[None]]
    _catch_ups: set[asyncio.Task[None]]

    def _init_delivery(self) -> None:
        self._watchers = {}
        self._registrations = {}
        self._org_watchers = {}
        self._catch_ups = set()

    # Provided by the assistant's other mixins.
    async def _load_org_policy(self, org_id: str) -> SlackOrgPolicy:
        raise NotImplementedError

    def _session_link(self, org_policy: SlackOrgPolicy, session_id: str) -> str | None:
        raise NotImplementedError

    async def _private_thread_for(
        self,
        *,
        session_id: str,
        org_id: str,
        origin_channel_id: str,
        origin_thread_ts: str,
        origin_channel_type: str,
        user_id: str,
        request_text: str,
        request_ts: str,
        announce: bool,
    ) -> PrivateThread | None:
        raise NotImplementedError

    def _private_thread_say(self, thread: PrivateThread) -> Callable[..., Awaitable[Any]]:
        raise NotImplementedError

    # -- a turn a Slack request starts -------------------------------------------------------

    async def _hold_if_busy(
        self, view: TurnView, prompt: str, author_user_id: str, overlay: TurnOverlay
    ) -> bool:
        """Hand a message sent while its session works to the running turn; whether it was.

        The turn takes it at its next step, so the thread gets one answer that already accounts
        for it. It is stored first (a restart or another replica loses nothing); a turn that
        ends before taking it starts it as the next one. Nothing is posted: the loader says the
        message arrived, and the running turn's own progress carries on from there.
        """
        if self._hold_message_fn is None:
            return False
        try:
            held = await self._hold_message_fn(
                session_id=view.session_id,
                prompt=prompt,
                author_user_id=author_user_id,
                message_id=view.message_id,
                overlay=overlay,
            )
        except Exception as err:
            logger.warning("Could not hand a Slack message to %s: %s", view.session_id, err)
            return False
        if isinstance(held, str):
            await self._safely_update_status(view.status_fn, "")
            await view.say_fn(text=held, thread_ts=view.thread_ts)
        elif held:
            await self._safely_update_status(view.status_fn, STEERED_STATUS)
        return bool(held)

    async def _run_shared_turn(
        self,
        view: TurnView,
        *,
        prompt: str,
        overlay: TurnOverlay,
        author_user_id: str,
        reasoning_effort: str | None = None,
        agent_id: str | None = None,
    ) -> TurnOutcome:
        """Start the shared turn and wait until the session's watcher has rendered it.

        ``reasoning_effort`` and ``agent_id`` come from shortcuts; the platform resolves and
        checks them like a choice made in the web app."""
        if self._run_turn_fn is None or self.event_bus is None:
            raise RuntimeError("Slack is not wired to the shared turn pipeline")
        done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._registrations[view.message_id] = _Registration(view, done)
        self._ensure_watcher(view.session_id, view.org_id)
        run_turn = self._run_turn_fn

        async def _run() -> None:
            choices: dict[str, str] = {}
            if reasoning_effort:
                choices["reasoning_effort"] = reasoning_effort
            if agent_id:
                choices["agent_id"] = agent_id
            await run_turn(
                session_id=view.session_id,
                prompt=prompt,
                overlay=overlay,
                author_user_id=author_user_id,
                message_id=view.message_id,
                **choices,
            )

        runner: asyncio.Task[None] = asyncio.create_task(_run())
        runner.add_done_callback(self._log_runner_failure)
        self._background.add(runner)
        runner.add_done_callback(self._background.discard)
        try:
            await asyncio.wait({done, runner}, return_when=asyncio.FIRST_COMPLETED)
            if not done.done():
                await asyncio.wait({done}, timeout=FINAL_GRACE_SECONDS)
        finally:
            self._registrations.pop(view.message_id, None)
        failure = runner.exception() if runner.done() and not runner.cancelled() else None
        if failure is not None:
            raise failure
        if not done.done():
            # The turn ended without this view seeing it: refused before it began, its events
            # dropped, or shown by the replica that took the connection over.
            await self._read_unseen_end(view)
        return view.outcome

    @staticmethod
    def _log_runner_failure(task: asyncio.Task[Any]) -> None:
        if not task.cancelled() and task.exception() is not None:
            logger.error("Shared turn task failed: %s", task.exception(), exc_info=task.exception())

    # -- session watchers --------------------------------------------------------------------

    def _ensure_watcher(
        self, session_id: str, org_id: str, *, running: bool = False, late: bool = False
    ) -> None:
        """Watch ``session_id`` unless already watched; ``running`` shows a turn under way now,
        ``late`` one another replica began to show."""
        if self.event_bus is None or session_id in self._watchers:
            return
        # The queue is open before this returns, so a turn started next misses nothing.
        queue, close = self.event_bus.open_queue(session_id, maxsize=0)
        task = asyncio.create_task(
            self._watch_session(session_id, org_id, queue, close, running, late)
        )
        self._watchers[session_id] = task
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _watch_session(
        self,
        session_id: str,
        org_id: str,
        queue: asyncio.Queue[SessionEvent],
        close: Callable[[], None],
        running: bool,
        late: bool,
    ) -> None:
        view = None
        try:
            if running:
                view = await self._view_of_running(session_id, org_id, late)
            # A watcher lives while it shows a turn or a request waits for one; a later turn
            # opens another (the organization follower sees the session start working).
            while view is not None or self._awaited(session_id):
                try:
                    event = await asyncio.wait_for(
                        queue.get(), timeout=None if view is not None else IDLE_CLOSE_SECONDS
                    )
                except TimeoutError:
                    continue
                view = await self._deliver(event, view, session_id, org_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Slack delivery for session %s stopped", session_id)
        finally:
            # No await between the loop's last check and here: a request registering
            # meanwhile finds no watcher and opens its own.
            close()
            self._watchers.pop(session_id, None)

    async def _view_of_running(self, session_id: str, org_id: str, late: bool) -> TurnView | None:
        """The view of a turn under way, once what it waits for is shown; None when it is over.

        The queue is open: what the record does not say yet will be heard."""
        own = [
            r.view
            for r in self._registrations.values()
            if r.view.session_id == session_id and r.view.own_turn_started
        ]
        view = own[0] if own else await self._thread_view(session_id, org_id)
        if view is None or self.session_store is None:
            return view
        record = await self.session_store.get_session(session_id, org_id, include_history=False)
        if record is None or await self._post_missed_result(record):
            return None
        view.took_over = late
        for gate in open_gates(record).values():
            show = (
                self._render_question if gate.get("kind") == "question" else self._render_approval
            )
            await self._render_safely(show(dict(gate.get("payload") or {}), view), session_id)
        return view

    def _awaited(self, session_id: str) -> bool:
        """Whether a Slack request waits for a turn of ``session_id`` to be shown."""
        return any(r.view.session_id == session_id for r in self._registrations.values())

    def _awaiting_requesters(self, session_id: str) -> set[str | None]:
        """Who made the Slack requests that wait for a turn of ``session_id``, or run as it."""
        views = [r.view for r in self._registrations.values() if r.view.session_id == session_id]
        return {view.requester_slack_id for view in views}

    async def _deliver(
        self, event: SessionEvent, view: TurnView | None, session_id: str, org_id: str
    ) -> TurnView | None:
        """Render one event; return the view of the turn still being shown, if any."""
        if event.event_type == EventType.STATUS_CHANGED and event.payload.get("turn_start"):
            view = await self._begin_view(
                str(event.payload.get("message_id") or ""), session_id, org_id
            )
            if view is not None:
                view.turn_id = str(event.payload.get("turn_id") or "")
        if view is None:
            return None
        await self._render_safely(self._render_event(event, view), session_id)
        if not self._is_terminal(event):
            return view
        await self._read_stored_answer(view)
        registration = self._registrations.get(view.message_id)
        if registration is not None and registration.view is view:
            # Removed here, not by the request when it resumes: until then this watcher
            # would think a turn was still awaited.
            del self._registrations[view.message_id]
            if not registration.done.done():
                registration.done.set_result(None)
        else:
            await self._render_safely(self._post_ended(view), session_id)
        return None

    @staticmethod
    async def _render_safely(render: Awaitable[None], session_id: str) -> None:
        """One event Slack refused must not end the watch: the turn goes on, and so does what
        the thread is told of it."""
        try:
            await render
        except Exception:
            logger.exception("Slack could not show a step of %s", session_id)

    async def _begin_view(self, message_id: str, session_id: str, org_id: str) -> TurnView | None:
        registration = self._registrations.get(message_id) if message_id else None
        if registration is not None:
            registration.view.own_turn_started = True
            await self._own_turn_started(registration.view)
            return registration.view
        return await self._thread_view(session_id, org_id)

    # -- turns no Slack request is waiting on ------------------------------------------------

    async def _thread_view(self, session_id: str, org_id: str) -> TurnView | None:
        """A view posting into the session's stored thread: a private session's DM thread."""
        if self.session_store is None or not self._slack_api_ready:
            return None
        try:
            record = await self.session_store.get_session(
                session_id, org_id or None, include_history=False
            )
        except Exception as err:
            logger.warning("Could not read Slack session %s: %s", session_id, err)
            return None
        metadata = record.metadata if record and isinstance(record.metadata, dict) else {}
        turn = latest_turn(record) if record is not None else None
        channel_id = str(metadata.get("slack_channel_id") or "")
        thread_ts = str(metadata.get("slack_thread_ts") or "")
        if not channel_id or not thread_ts:
            return None
        # Whose request this turn is, not who last wrote in the thread: they alone answer it.
        requester = await self._asker_of(record) if record is not None else None
        private = None
        if metadata.get("slack_private"):
            request = metadata.get("slack_last_request")
            request = request if isinstance(request, dict) else {}
            # A private session from before DM threads gets one now, for this turn.
            private = await self._private_thread_for(
                session_id=session_id,
                org_id=org_id or (record.tenant_org_id if record else ""),
                origin_channel_id=channel_id,
                origin_thread_ts=thread_ts,
                origin_channel_type="channel",
                user_id=str(metadata.get("slack_user_id") or ""),
                request_text=str(request.get("text") or ""),
                request_ts=str(request.get("ts") or ""),
                announce=False,
            )
            if private is None:
                return None
        client = self.app.client

        async def in_thread(**kwargs: Any) -> Any:
            return await client.chat_postMessage(channel=channel_id, **kwargs)

        return TurnView(
            session_id=session_id,
            channel_id=private.dm_channel_id if private else channel_id,
            thread_ts=private.dm_thread_ts if private else thread_ts,
            # In a private thread's direct messages nobody else sees the buttons.
            requester_slack_id=requester
            if private is None or requester == private.slack_user_id
            else None,
            say_fn=self._private_thread_say(private) if private else in_thread,
            status_fn=None,
            outcome=TurnOutcome(),
            private=private is not None,
            org_id=org_id or (record.tenant_org_id if record else ""),
            own_turn_started=True,
            turn_id=turn.id if turn is not None else "",
        )

    async def _read_unseen_end(self, view: TurnView) -> None:
        """How the view's turn ended, from the session's record."""
        record = None
        if self.session_store is not None:
            record = await self.session_store.get_session(
                view.session_id, view.org_id or None, include_history=False
            )
        turn = latest_turn(record) if record is not None else None
        if record is None or turn is None:
            await self._read_stored_answer(view)
        elif not turn.ended or view.message_id not in ("", turn.message_id):
            # It is resumed elsewhere, or another delivery of the message started it.
            view.carried_on = True
        else:
            await self._read_ended_turn(view, record, turn)

    async def _read_ended_turn(
        self, view: TurnView, record: SessionRecord, turn: LatestTurn
    ) -> None:
        view.turn_id = turn.id
        view.outcome.final_status = turn.ended
        view.outcome.cancelled = turn.ended == "cancelled"
        if turn.ended == "failed":
            failure = (record.metadata or {}).get(LAST_TURN_ERROR_KEY)
            failure = failure if isinstance(failure, dict) else {}
            view.outcome.error = str(failure.get("error") or "The turn failed")
            view.outcome.error_kind = str(failure.get("kind") or "")
        await self._read_stored_answer(view)

    async def _post_ended_turn(
        self, view: TurnView, record: SessionRecord, turn: LatestTurn
    ) -> None:
        view.took_over = True
        await self._read_ended_turn(view, record, turn)
        await self._post_ended(view)

    async def _post_ended(self, view: TurnView) -> None:
        """Post the result of a turn no request waits for here."""
        if view.took_over:
            await self._share_missed_artifacts(view)
        await self._post_once(view, answer_key(view.turn_id), self._post_unrequested)
        if view.took_over:
            # The replica before may have left Slack's working indicator on.
            await self._set_session_status(view.channel_id, view.thread_ts, "active")

    async def _post_unrequested(self, view: TurnView) -> None:
        """Post the answer of a turn no Slack request waited on: a wake, a web message, a resume."""
        if await self._report_stop(view):
            return
        policy = await self._load_org_policy(view.org_id)
        view.link_url = self._session_link(policy, view.session_id)
        if view.outcome.refusal or view.outcome.error:
            await view.say_fn(
                text=view.outcome.refusal
                or failure_notice(view.outcome.error, shared=not view.private),
                thread_ts=view.thread_ts,
            )
            return
        await self._post_result(view, policy)

    # -- turns started anywhere -------------------------------------------------------------

    def _start_delivery(self, org_ids: set[str]) -> None:
        """Follow the organizations' session updates, to watch a Slack session once it works."""
        if self.event_bus is None:
            return
        for org_id in org_ids:
            if org_id and org_id not in self._org_watchers:
                queue, close = self.event_bus.open_queue(organization_channel(org_id), maxsize=0)
                self._org_watchers[org_id] = asyncio.create_task(
                    self._watch_organization(org_id, queue, close)
                )
                # Once the queue is open: a turn is found at work here, or heard starting.
                catch_up = self._in_background(self._catch_up(org_id), "catch up with its threads")
                self._catch_ups.add(catch_up)
                catch_up.add_done_callback(self._catch_ups.discard)

    def _stop_delivery(self) -> None:
        for task in [*self._org_watchers.values(), *self._watchers.values(), *self._catch_ups]:
            task.cancel()
        self._org_watchers.clear()
        self._watchers.clear()

    async def _watch_organization(
        self, org_id: str, queue: asyncio.Queue[SessionEvent], close: Callable[[], None]
    ) -> None:
        try:
            while True:
                event = await queue.get()
                payload = event.payload
                if event.event_type != EventType.SESSION_UPDATED or not payload.get(
                    "is_processing"
                ):
                    continue
                session_id = str(payload.get("session_id") or "")
                if (
                    session_id
                    and session_id not in self._watchers
                    and await self._is_ours(session_id, org_id)
                ):
                    self._ensure_watcher(session_id, org_id, running=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Slack delivery stopped following organization %s", org_id)
        finally:
            close()
            self._org_watchers.pop(org_id, None)

    async def _is_ours(self, session_id: str, org_id: str) -> bool:
        """Whether this bot owns ``session_id``: a Slack thread it started."""
        if self.session_store is None:
            return False
        try:
            record = await self.session_store.get_session(session_id, org_id, include_history=False)
        except Exception:
            return False
        metadata = record.metadata if record and isinstance(record.metadata, dict) else {}
        if not metadata.get("slack_channel_id"):
            return False
        bot = getattr(self, "bot", None)
        return str(metadata.get("slack_bot_id") or "") == (bot.id if bot is not None else "")
