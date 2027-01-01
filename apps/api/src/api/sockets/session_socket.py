"""One live connection to a session: authentication, the connect snapshot, frame handling."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict, replace
from typing import Any, ClassVar

from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.tools.registry import ToolRegistry
from fastapi import HTTPException, WebSocket, WebSocketDisconnect
from starlette.websockets import WebSocketState

from api.auth.access import _check_session_access, administers_session, require_shareable
from api.auth.api_tokens import GUEST_TOKEN_SOURCE
from api.auth.context import RequestContext
from api.auth.identity import (
    attach_api_token_identity,
    resolve_identity,
    resolve_token_identity,
)
from api.auth.roles import with_live_roles
from api.bootstrap.runtime import cluster_bus_enabled
from api.db.session import current_tenant_org_id
from api.db.store import TurnTraceStore
from api.models import MESSAGE_ID_PATTERN, message_text
from api.services.accepted_turns import AcceptedTurnStore, TurnChoices
from api.services.audit import AuditService
from api.services.goals import active_goal
from api.services.metrics import (
    websocket_connection_closed,
    websocket_connection_opened,
)
from api.services.open_pages import keep_page_open
from api.services.pending_gates import (
    PendingGates,
    gates_of,
    keeps_gates,
    pending_gates,
    read_pending_gates,
)
from api.services.queued_messages import QueuedMessageStore, hold_for_running_turn
from api.services.session_metadata import shown_metadata
from api.services.session_support import (
    MAX_TAIL_TOOL_CALLS,
    SYNC_HISTORY_TAIL,
    apply_sharing,
    slice_history_tail,
    user_turns_in,
)
from api.services.session_updates import publish_sharing_change
from api.services.shutdown import until_draining
from api.services.teams import bind_caller_teams
from api.services.turn_resume import turn_to_resume
from api.services.turn_trace import session_running_turn
from api.sockets.live_access import (
    ACCESS_DENIED,
    SESSION_NOT_FOUND,
    SIGN_IN_NEEDED,
    current_access,
    read_only_reason,
    refusal_reason,
    refuse,
    until_withdrawn,
)
from api.turns.context import TurnSelection
from api.turns.gates import (
    NotTheirsError,
    _forget_pending_decisions,
    answer_approval,
    answer_question,
)
from api.turns.running import running_turn_snapshot
from api.turns.shared import admit_turn
from api.turns.stop import stop_turn
from api.turns.tasks import start_turn
from specifications.interfaces.agent import AnswerNotTakenError
from specifications.interfaces.event_payloads import GoalUpdatedPayload
from specifications.interfaces.events import (
    EventBusProtocol,
    EventType,
    SessionEvent,
    SubscriberQueue,
)
from specifications.interfaces.sandbox import SandboxDriverProtocol
from specifications.interfaces.session import SessionRecord, SessionStoreProtocol
from specifications.interfaces.turn_marks import latest_turn

logger = logging.getLogger(__name__)

# Client frames that change the session or its turn: each is checked like a REST write.
WRITE_FRAMES = frozenset(
    {
        "turn",
        "action",
        "cancel",
        "interrupt",
        "abort",
        "answer_question",
        "approval",
        "share",
        "cancel_message",
    }
)
_TURN_FRAMES = frozenset({"turn", "action"})
_CANCEL_FRAMES = frozenset({"cancel", "interrupt", "abort"})

FrameHandler = Callable[[dict[str, Any]], Awaitable[None]]


class SessionSocket:
    """Serves one WebSocket for one session.

    The connect snapshot must lose nothing. The live queue is opened *before* the session
    record is read, so no event published afterwards can be missed. The sequence number is
    noted before that read: events published since then (and those of a turn still in
    flight, whose answer the record does not hold yet) travel in the ``sync`` frame as a
    ``catch_up``, which the client folds in idempotently. ``_snapshot`` itself is
    synchronous so the gates, the catch-up and ``last_seq`` are one consistent read.
    """

    _FRAME_HANDLERS: ClassVar[dict[str, str]] = {
        **dict.fromkeys(_TURN_FRAMES, "_on_turn"),
        **dict.fromkeys(_CANCEL_FRAMES, "_on_cancel"),
        "resume": "_on_resume",
        "answer_question": "_on_answer_question",
        "approval": "_on_approval",
        "share": "_on_share",
        "cancel_message": "_on_cancel_message",
        "ping": "_on_ping",
    }

    def __init__(self, websocket: WebSocket, session_id: str, token: str = "") -> None:
        self._ws = websocket
        self._session_id = session_id
        self._token = token
        state = websocket.app.state
        self._store: SessionStoreProtocol = state.session_store
        self._event_bus: EventBusProtocol = state.event_bus
        self._orchestrator: AsyncReActOrchestrator = state.orchestrator
        self._driver: SandboxDriverProtocol | None = getattr(state, "sandbox_driver", None)
        self._registry: ToolRegistry | None = getattr(state, "tool_registry", None)
        self._db = getattr(state, "db_manager", None)
        self._user_id = ""
        self._org_id = ""
        self._caller: RequestContext | None = None
        self._stored_decision: dict[str, Any] | None = None
        self._running_turn: dict[str, Any] | None = None
        # The snapshot held the answer of a turn whose closing event was still to come.
        self._is_answer_recorded = False
        self._goals = getattr(state, "goal_store", None)
        self._goal: GoalUpdatedPayload | None = None
        self._session: Any = None
        # Why this reader may not write, for their composer; None when they may.
        self._read_only: str | None = None
        self._handlers: dict[str, FrameHandler] = {
            frame: getattr(self, method) for frame, method in self._FRAME_HANDLERS.items()
        }

    @classmethod
    def accepted_frames(cls) -> frozenset[str]:
        return frozenset(cls._FRAME_HANDLERS)

    async def serve(self) -> None:
        if not await self._authorise():
            return
        await self._ws.accept()
        websocket_connection_opened()
        if getattr(self._ws.app.state, "draining", False):
            await self._reject_draining()
            websocket_connection_closed()
            return
        await self._event_bus.attach(self._session_id)
        queue, close_queue = self._event_bus.open_queue(self._session_id)
        tasks: list[asyncio.Task[None]] = []
        try:
            seq_before_read = self._event_bus.latest_seq(self._session_id)
            await self._load_baseline()
            snapshot, floor_seq = self._snapshot(seq_before_read)
            # After the snapshot, so nothing slow sits inside that read, and a withdrawal it
            # already counts, whose event the stream skips, is seen here.
            if await self._closed_to_reader():
                return
            await self._ws.send_json({**snapshot, "read_only": self._read_only})
            tasks = [
                asyncio.create_task(self._stream_events(queue, floor_seq)),
                asyncio.create_task(self._close_when_withdrawn()),
                asyncio.create_task(self._leave_when_draining()),
                asyncio.create_task(keep_page_open(self._db, self._caller)),
            ]
            await self._receive_frames()
        except WebSocketDisconnect:
            logger.debug("WebSocket client disconnected for session %s", self._session_id)
        finally:
            close_queue()
            websocket_connection_closed()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _authorise(self) -> bool:
        # Identity comes only from the shared resolver (cookie, bearer header, or the `token`
        # query parameter browsers use because WebSockets cannot set headers). The session
        # ACL is always enforced, however the deployment authenticates.
        await attach_api_token_identity(self._ws, self._db, self._token)
        caller = resolve_identity(self._ws) or resolve_token_identity(self._token)
        if caller is not None:
            caller = await with_live_roles(caller, self._db)
        if caller is None:
            await refuse(self._ws, SIGN_IN_NEEDED)
            return False
        # The tenant middleware does not run for WebSockets; without this, row-level
        # security hides every session from the socket.
        current_tenant_org_id.set(caller.org_id)
        await bind_caller_teams(self._db, caller.org_id, caller.user_id)
        self._caller = caller
        self._user_id = caller.user_id
        self._org_id = caller.org_id

        session = await self._store.get_session(self._session_id, include_history=False)
        if not session or session.tenant_org_id != caller.org_id:
            await refuse(self._ws, SESSION_NOT_FOUND)
            return False
        try:
            _check_session_access(session, self._user_id, list(caller.roles))
        except HTTPException:
            await refuse(self._ws, ACCESS_DENIED)
            return False
        self._session = session
        return True

    async def _current_access(self) -> tuple[list[str], SessionRecord]:
        if self._caller is None:
            raise HTTPException(status_code=404, detail="Session not found")
        return await current_access(self._ws, self._caller, self._token, self._session_id)

    async def _require_reader(self) -> None:
        roles, record = await self._current_access()
        _check_session_access(record, self._user_id, roles)
        self._read_only = read_only_reason(record, self._user_id, roles)

    async def _closed_to_reader(self) -> bool:
        """Close the socket when the person may no longer read the session; whether it is."""
        try:
            await self._require_reader()
        except HTTPException as err:
            await self._close(1008, refusal_reason(err))
        except Exception as err:
            # Not a refusal: the client reconnects on this code, and is checked and caught up then.
            logger.warning("Could not check access to %s again: %s", self._session_id, err)
            await self._close(1011, "Access could not be checked")
        return self._is_closed

    async def _close_when_withdrawn(self) -> None:
        await self._close(1008, await until_withdrawn(self._require_reader))

    @property
    def _is_closed(self) -> bool:
        return self._ws.application_state is WebSocketState.DISCONNECTED

    async def _close(self, code: int, reason: str) -> None:
        """Close once: the stream, the periodic check and a frame may all find access withdrawn."""
        if not self._is_closed:
            await self._ws.close(code=code, reason=reason)

    async def _answer(self, frame: dict[str, Any]) -> None:
        """Answer a frame, unless access was withdrawn and the socket closed meanwhile."""
        if not self._is_closed:
            await self._ws.send_json(frame)

    async def _read_stored_decision(self) -> dict[str, Any] | None:
        """The question a turn was waiting on; the event history does not survive a restart."""
        if self._db is None:
            return None
        try:
            return await TurnTraceStore(self._db).latest_pending_decision(
                self._session_id, self._org_id
            )
        except Exception as err:
            logger.warning("Could not read the stored question of %s: %s", self._session_id, err)
            return None

    async def _reject_draining(self) -> None:
        # Graceful drain: tell the client the pod is going away so it can
        # reconnect elsewhere, then close with the "going away" code.
        try:
            await self._ws.send_json({"type": "draining"})
        except Exception:
            pass
        await self._ws.close(code=1001, reason="server draining")

    async def _leave_when_draining(self) -> None:
        """Send an open client to another replica as soon as this one takes no more work. Alone,
        this one keeps it: its turns go on, and there is nowhere else to follow them."""
        if not cluster_bus_enabled():
            return
        await until_draining()
        if not self._is_closed:
            await self._reject_draining()

    async def _load_baseline(self) -> None:
        """Read what the sync frame reports, after the live queue is already collecting."""
        self._stored_decision = await self._read_stored_decision()
        if goals := getattr(self, "_goals", None):
            self._goal = await active_goal(goals, self._session_id, self._org_id)
        record = await self._store.get_session(self._session_id)
        if record is not None:
            self._session = record
        self._running_turn = await self._read_running_turn()

    async def _read_running_turn(self) -> dict[str, Any] | None:
        local = await running_turn_snapshot(self._session_id)
        if local is not None or self._db is None:
            return local
        # Run by another replica: its steps are stored as they complete, and what it streamed
        # since the last one is asked of it, so this tab does not wait for the turn to end.
        trace = await session_running_turn(self._db, self._session_id, self._org_id)
        if trace is None:
            return await self._read_interrupted_turn()
        relay = self._orchestrator.cluster_relay
        live = await relay.fetch_running_turn(self._session_id) if relay is not None else None
        if live is not None and not set(live["step_ids"]) <= _step_ids(trace.tool_calls):
            # A step completed on that replica just before it answered and is not stored yet.
            await asyncio.sleep(_STEP_STORE_GRACE_SECONDS)
            trace = await session_running_turn(self._db, self._session_id, self._org_id) or trace
        snapshot: dict[str, Any] = {
            "turn_index": trace.turn_index,
            "started_at": trace.started_at,
            "model": trace.tokens.get("model") or "",
            "status": trace.status,
            "steps": list(trace.tool_calls or []),
            "current_reasoning": live["current_reasoning"] if live else "",
            "current_text": live["current_text"] if live else "",
        }
        if live is not None:
            snapshot["seq"] = live["seq"]
        return snapshot

    async def _read_interrupted_turn(self) -> dict[str, Any] | None:
        """A turn its server left that the platform will carry on: what it had done, so that the
        page keeps showing it (``status``: ``interrupted``) until the work goes on."""
        trace = await turn_to_resume(self._db, self._org_id, self._session_id)
        if trace is None:
            return None
        return {
            "turn_index": trace.turn_index,
            "started_at": trace.started_at,
            "model": trace.tokens.get("model") or "",
            "status": trace.status,
            "steps": list(trace.tool_calls or []),
            "current_reasoning": "",
            "current_text": "",
        }

    def _is_turn_live(self) -> bool:
        return self._running_turn is not None and self._running_turn.get("status") == "running"

    def _snapshot(self, seq_before_read: int) -> tuple[dict[str, Any], int]:
        """The sync frame and the sequence the live stream must continue after.

        Synchronous on purpose: see the class docstring.
        """
        bus, session_id = self._event_bus, self._session_id
        history, _ = bus.replay_since(session_id, 0)
        gates = self._pending_gates(history, seq_before_read)
        latest = bus.latest_seq(session_id)
        in_flight_cursor = _in_flight_turn_cursor(history, latest)
        running_turn = getattr(self, "_running_turn", None)
        recorded = _recorded_through(self._session, history, latest)
        self._is_answer_recorded = recorded == latest
        catch_up_from = max(min(seq_before_read, in_flight_cursor), recorded)
        catch_up, continuous = bus.replay_since(session_id, catch_up_from)
        session_dict = asdict(self._session)
        session_dict.pop("history_read", None)
        session_dict["metadata"] = shown_metadata(session_dict.get("metadata"))
        is_next_running = recorded <= in_flight_cursor < latest
        if _ended_before(history, seq_before_read) or (recorded and not is_next_running):
            # The turn marks its record idle just after its closing event: a record read in
            # between says it still runs, and no event is left to tell this client otherwise.
            session_dict["is_processing"] = False
            running_turn = None
        full_history = session_dict.get("conversation_history") or []
        total_tools = sum(
            len(m.get("tool_calls") or []) for m in full_history if isinstance(m, dict)
        )
        if total_tools > MAX_TAIL_TOOL_CALLS:
            sliced_history, has_older = slice_history_tail(full_history, SYNC_HISTORY_TAIL)
            session_dict["conversation_history"] = sliced_history
            session_dict["has_older_history"] = has_older
            session_dict["total_messages"] = len(full_history)
            session_dict["user_turns_before"] = user_turns_in(
                full_history[: len(full_history) - len(sliced_history)]
            )
        decisions = gates.decisions or tuple(d for d in (self._stored_decision,) if d)
        frame: dict[str, Any] = {
            "type": "sync",
            "session_id": session_id,
            "session": session_dict,
            # A turn paused on a person before this client connected would otherwise
            # never show its card.
            "pending_approvals": list(gates.approvals),
            "pending_decisions": list(decisions),
            # The newest of each, for a client that shows one.
            "pending_approval": gates.approval,
            "pending_decision": decisions[-1] if decisions else None,
            "running_turn": running_turn,
            # The long task that is continuing by itself, for the budget it shows.
            "goal": getattr(self, "_goal", None),
            # Sent back as `resume` after a reconnect so nothing published in the gap is lost.
            "last_seq": latest,
            "catch_up": (
                {
                    "from_seq": catch_up_from,
                    # The record was read after this event: the choices it made are in it.
                    "record_seq": seq_before_read,
                    "events": [_event_frame(e) for e in catch_up],
                }
                if continuous and catch_up
                else None
            ),
        }
        return frame, latest

    def _pending_gates(self, history: list[SessionEvent], seq_before_read: int) -> PendingGates:
        if not keeps_gates(self._session):
            return pending_gates(history)
        if not self._is_turn_live():
            # Its turn ended, or stopped with its server: nobody waits for what the record lists.
            return gates_of(replace(self._session, metadata={}), history, seq_before_read)
        return gates_of(self._session, history, seq_before_read)

    async def _stream_events(self, queue: SubscriberQueue, floor_seq: int) -> None:
        while True:
            event = await queue.get()
            if queue.overflowed:
                # Events were lost for this client: it reconnects and resumes from the last
                # one it applied.
                await self._close(FELL_BEHIND_CODE, "fell behind the event stream")
                break
            if event.seq <= floor_seq:
                continue
            if self._is_answer_recorded:
                if event.event_type in (EventType.TOKEN, EventType.REASONING_TOKEN):
                    continue  # another replica's, still on its way when the record was read
                self._is_answer_recorded = not _ends_or_starts_turn(event)
            if event.event_type is EventType.SESSION_UPDATED and await self._closed_to_reader():
                break
            try:
                await self._ws.send_json(_event_frame(event))
            except Exception:
                break

    async def _receive_frames(self) -> None:
        while True:
            try:
                data = json.loads(await self._ws.receive_text())
            except WebSocketDisconnect:
                raise
            except Exception:
                if self._is_closed:
                    return  # closed on this side when the person lost access
                continue
            if isinstance(data, dict):
                await self._dispatch(data)

    async def _dispatch(self, data: dict[str, Any]) -> None:
        frame = data.get("type")
        if not isinstance(frame, str) or frame not in self._handlers:
            return
        if frame in WRITE_FRAMES and (refusal := await self._write_refusal(frame)):
            await self._error(refusal, **_refused(data))
            return
        try:
            await self._handlers[frame](data)
        except WebSocketDisconnect:
            raise
        except Exception:
            # The socket stays open: the person is told, and may send the same thing again.
            logger.exception("Could not handle a %s frame of %s", frame, self._session_id)
            await self._error(_NOT_HANDLED, **_refused(data))

    async def _write_refusal(self, frame: str) -> str | None:
        """Why the person may not send this frame, by the rule of the matching REST route."""
        steers = frame not in _CANCEL_FRAMES and frame != "approval"
        try:
            roles, record = await self._current_access()
            _check_session_access(record, self._user_id, roles, require_write=True, steers=steers)
            if frame == "share":
                self._require_may_share(record, roles)
        except HTTPException as err:
            return str(err.detail)
        except Exception as err:
            logger.warning("Could not check a write to %s: %s", self._session_id, err)
            return "Your access could not be checked, so nothing was done. Try again."
        return None

    def _require_may_share(self, record: SessionRecord, roles: list[str]) -> None:
        # A guest token holds its conversations but does not share them.
        is_guest = self._caller is not None and self._caller.source == GUEST_TOKEN_SOURCE
        owns = record.tenant_user_id == self._user_id and not is_guest
        if not owns and not administers_session(record, self._user_id, roles):
            raise HTTPException(
                status_code=403, detail="Forbidden: only the owner or an admin can share"
            )
        require_shareable(record)

    async def _error(self, detail: str, **about: Any) -> None:
        """Refuse out loud. ``about`` says what was refused, so the client can offer it again."""
        await self._answer({"type": "error", "detail": detail, **about})

    async def _approval_unanswered(self, action_id: str, detail: str | None = None) -> None:
        # Only a request the turn still waits on can be answered again: one that was decided
        # elsewhere (another tab) or whose turn ended must not come back as a card.
        gates = await read_pending_gates(
            self._store, self._event_bus, self._org_id, self._session_id
        )
        retry = any(waiting.get("action_id") == action_id for waiting in gates.approvals)
        if retry and self._db is not None:
            # Still listed by a turn whose server stopped: nobody waits for it any more.
            self._running_turn = await self._read_running_turn()
            retry = self._is_turn_live()
        await self._error(
            (detail or _APPROVAL_NOT_TAKEN) if retry else _APPROVAL_GONE,
            code="approval_unanswered",
            action_id=action_id,
            retry=retry,
        )

    async def _forget_decisions(self) -> None:
        await _forget_pending_decisions(self._db, self._session_id, self._session.tenant_org_id)

    async def _start_turn(self, prompt: str, **choices: Any) -> None:
        await start_turn(
            self._ws.app.state,
            self._session_id,
            prompt,
            author_user_id=self._user_id,
            **choices,
        )

    async def _on_turn(self, data: dict[str, Any]) -> None:
        written = str(data.get("content") or data.get("prompt") or "").strip()
        prompt = message_text(written, data.get("attachment_ids") or [])
        if not prompt:
            await self._error(
                "Write a message or attach a file.", **{**_refused(data), "code": "empty_message"}
            )
            return
        message_id = _message_id_of(data)
        if message_id is None:
            if await self._within_turn_rate(data):
                await self._take_turn(prompt, data, None)
            return
        known = await AcceptedTurnStore(self._db).knows(self._org_id, self._session_id, message_id)
        # A frame sent again for a message already taken asks for no new turn.
        if not known:
            if not await self._within_turn_rate(data):
                return
            await self._take_turn(prompt, data, message_id)
        # Sent again or not, the client may now forget it.
        await self._answer({"type": "ack", "message_id": message_id, "known": known})

    async def _within_turn_rate(self, data: dict[str, Any]) -> bool:
        """The REST route's rate limit; a refused frame is told so and never acknowledged."""
        try:
            admit_turn(self._org_id, self._user_id)
        except HTTPException as err:
            await self._error(str(err.detail), **{**_refused(data), "code": "rate_limited"})
            return False
        return True

    async def _take_turn(self, prompt: str, data: dict[str, Any], message_id: str | None) -> None:
        # While a turn of this session runs (here or on another replica), the message is kept
        # until a turn takes it: steering joins the running turn at its next step rather than
        # waiting for the end of a turn that may run for an hour, a queued one runs after it.
        if await self._keep_for_running_turn(prompt, data):
            return
        await self._forget_decisions()
        await self._start_turn(
            prompt,
            model=data.get("model"),
            selection=_selection_of(data),
            # The submitter's identity and optimistic message id, so a collaborator's
            # instruction is attributed to them and deduped against their local entry.
            message_id=message_id,
            attachment_ids=data.get("attachment_ids") or [],
            reasoning_effort=data.get("reasoning_effort"),
        )

    async def _keep_for_running_turn(self, prompt: str, data: dict[str, Any]) -> bool:
        """Store a message sent while a turn runs; whether one did (else a turn starts now)."""
        held = await hold_for_running_turn(
            session_store=self._store,
            orchestrator=self._orchestrator,
            event_bus=self._event_bus,
            db_mgr=self._db,
            org_id=self._org_id,
            session_id=self._session_id,
            prompt=prompt,
            delivery="queue" if data.get("delivery") == "queue" else "steer",
            message_id=_message_id_of(data),
            author_user_id=self._user_id,
            overlay=None,
            choices=TurnChoices.of(
                model=data.get("model"),
                selection=_selection_of(data),
                reasoning_effort=data.get("reasoning_effort"),
                attachment_ids=data.get("attachment_ids") or [],
            ),
        )
        return held is not None

    async def _on_cancel_message(self, data: dict[str, Any]) -> None:
        """Withdraw a message no turn has taken yet."""
        message_id = str(data.get("message_id") or "")
        if not message_id:
            return
        if await QueuedMessageStore(self._db).cancel(self._org_id, self._session_id, message_id):
            self._orchestrator.withdraw_steering(self._session_id, message_id)
            await self._event_bus.publish(
                SessionEvent(
                    session_id=self._session_id,
                    event_type=EventType.MESSAGE_CANCELLED,
                    payload={"message_id": message_id},
                )
            )

    async def _on_cancel(self, data: dict[str, Any]) -> None:
        await self._forget_decisions()
        await stop_turn(self._ws.app.state, self._org_id, self._session_id)

    async def _on_resume(self, data: dict[str, Any]) -> None:
        # Replay what was published after the client's last applied event, then continue
        # live. A gap older than the retained history is reported as discontinuous so the
        # client refetches the snapshot instead of trusting an incomplete transcript.
        last_seq = int(data.get("last_seq") or 0)
        await self._event_bus.attach(self._session_id)
        if await self._closed_to_reader():
            return
        replayed, continuous = self._event_bus.replay_since(self._session_id, last_seq)
        await self._answer(
            {
                "type": "replay",
                "session_id": self._session_id,
                "continuous": continuous,
                "last_seq": self._event_bus.latest_seq(self._session_id),
                "events": [_event_frame(event) for event in replayed],
            }
        )

    async def _on_answer_question(self, data: dict[str, Any]) -> None:
        question_id = data.get("question_id", "")
        if not question_id:
            return
        options, text = data.get("selected_options", []), data.get("custom_text")
        try:
            await answer_question(
                self._ws.app.state,
                self._org_id,
                self._session_id,
                question_id,
                options,
                text,
                self._user_id,
            )
        except (NotTheirsError, AnswerNotTakenError) as err:
            await self._error(str(err), code="question_unanswered", question_id=question_id)
        except KeyError as err:
            logger.info("Nothing waits on question %s: %s", question_id, err)
            await self._error(_QUESTION_GONE, code="question_unanswered", question_id=question_id)

    async def _on_approval(self, data: dict[str, Any]) -> None:
        action_id = data.get("action_id", "")
        if not action_id:
            return
        try:
            await answer_approval(
                orchestrator=self._orchestrator,
                session_store=self._store,
                event_bus=self._event_bus,
                db_mgr=self._db,
                org_id=self._org_id,
                session_id=self._session_id,
                action_id=action_id,
                approved=bool(data.get("approved", True)),
                decided_by=self._user_id,
                remember=data.get("remember"),
            )
        except (NotTheirsError, AnswerNotTakenError) as err:
            await self._approval_unanswered(action_id, str(err))
        except KeyError as err:
            logger.warning("Pending approval %s not found: %s", action_id, err)
            await self._approval_unanswered(action_id)

    async def _on_share(self, data: dict[str, Any]) -> None:
        is_shared = bool(data.get("is_shared", False))
        collaborators = data.get("collaborators", [])
        updated = await self._store.mutate_session(
            self._session_id,
            self._org_id,
            lambda current: apply_sharing(current, is_shared, collaborators),
        )
        if updated is None:
            return
        # The audit trail follows requests, not frames.
        await AuditService(self._db).record(
            "session.shared",
            org_id=self._org_id,
            actor_user_id=self._user_id,
            session_id=self._session_id,
            result_summary="session sharing changed",
            metadata={"fields": sorted({"is_shared", "collaborators"} & data.keys())},
        )
        await publish_sharing_change(self._event_bus, updated)

    async def _on_ping(self, data: dict[str, Any]) -> None:
        await self._answer({"type": "pong"})


_NOT_HANDLED = "The server could not do this. Try again."
_QUESTION_GONE = "This question is no longer waiting for an answer, so yours was not used."
_APPROVAL_NOT_TAKEN = (
    "Your decision did not reach the waiting turn. The request is still open: try again."
)
_APPROVAL_GONE = (
    "This request is no longer waiting for a decision (it was already decided, or its turn has "
    "ended), so yours was not used. Send a message such as “continue” if the agent has stopped."
)
# "Try again later": the client reconnects and resumes.
FELL_BEHIND_CODE = 1013
# How long a step another replica reported as done may take to reach the store.
_STEP_STORE_GRACE_SECONDS = 0.25


def _message_id_of(data: dict[str, Any]) -> str | None:
    """The client's id for its message, when it is one it may use."""
    value = data.get("message_id")
    return value if isinstance(value, str) and re.match(MESSAGE_ID_PATTERN, value) else None


def _refused(data: dict[str, Any]) -> dict[str, Any]:
    """What a refusal is about, for the client."""
    about: dict[str, Any] = {"code": "not_handled", "frame": data.get("type")}
    if message_id := _message_id_of(data):
        about["message_id"] = message_id
    return about


def _step_ids(steps: list[dict[str, Any]] | None) -> set[str]:
    return {str(step["id"]) for step in steps or [] if step.get("id")}


def _in_flight_turn_cursor(history: list[SessionEvent], latest: int) -> int:
    """The sequence just before the running turn's first event, or ``latest`` when idle.

    A turn persists its answer only when it ends, so a client connecting mid-turn needs the
    turn's events from the start to show the text streamed so far.
    """
    start: int | None = None
    for event in history:
        if event.event_type is not EventType.STATUS_CHANGED:
            continue
        status = event.payload.get("status")
        if status == "running" and start is None:
            # A turn reports "running" many times (provisioning, every step); its first
            # report after the previous turn ended is where it began.
            start = event.seq - 1
        elif event.payload.get("final"):
            # Only the runner's own closing event counts: the orchestrator reports
            # "completed" before the answer is stored, and a client that connects in
            # between still needs the whole turn.
            start = None
    return latest if start is None else start


def _ends_or_starts_turn(event: SessionEvent) -> bool:
    return event.event_type is EventType.STATUS_CHANGED and bool(
        event.payload.get("final") or event.payload.get("turn_start")
    )


def _recorded_through(record: SessionRecord, history: list[SessionEvent], latest: int) -> int:
    """The last event whose content the record holds with the answer of a turn that ended.

    A turn stores its answer just before its closing event: replaying what it published until
    then, over a record read in between, would show the answer twice.
    """
    turn = latest_turn(record)
    if turn is None or not turn.ended:
        return 0
    is_its_turn = False
    for event in history:
        if not _ends_or_starts_turn(event):
            continue
        if is_its_turn:
            return event.seq - 1
        is_its_turn = event.payload.get("turn_id") == turn.id
    return latest if is_its_turn else 0


def _ended_before(history: list[SessionEvent], seq: int) -> bool:
    """Whether the latest turn published its closing event by ``seq``, and none began since."""
    for event in reversed(history):
        if event.event_type is not EventType.STATUS_CHANGED:
            continue
        status = event.payload.get("status")
        if status == "running":
            return False
        if event.payload.get("final"):
            return event.seq <= seq
    return False


def _event_frame(event: SessionEvent) -> dict[str, Any]:
    return {
        "event_type": event.event_type.value,
        "session_id": event.session_id,
        "payload": event.payload,
        "timestamp_ms": event.timestamp_ms,
        # Clients track this to resume after a reconnect.
        "seq": event.seq,
    }


def _selection_of(data: dict[str, Any]) -> TurnSelection | None:
    """The composer's choice sent with the turn (an agent, or a raw model), if any."""
    mode, agent_id = data.get("mode"), data.get("agent_id")
    if mode is None and not agent_id:
        return None
    return TurnSelection(agent_id=str(agent_id) if agent_id else None, raw=mode == "direct")
