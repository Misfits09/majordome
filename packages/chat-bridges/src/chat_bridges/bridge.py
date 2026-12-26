"""One bridge for every chat platform: a message addressed to the bot becomes a turn of the
thread's session, run by the shared turn pipeline, and the turn is rendered back as messages.

The bridge holds a placeholder message per turn and edits it with the step the turn is on (at
most every ``PROGRESS_INTERVAL_SECONDS``), then with the answer; a question or an approval is a
message the requester answers in the thread ("approve", "reject", an option's number or their own
words). Nothing about a pending gate is kept here: it is read back from the session, so any
replica can take the answer. A turn no message of the thread started (a wait that ended, a
reviewer's comment, a message queued behind another) is followed and its answer posted too
(``follow``). The platform calls back into the API only through ``BridgeCallbacks``, so this package
never imports it.

A person is a guest until they link their account (``connect <code>``, the code made in the
cockpit). A guest's turn cannot publish or change a forge. A linked member's direct chat is their
own session; in a shared thread they publish under their own git identity, each time after
approving it, like a linked Slack member.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from specifications.interfaces.agent import AnswerNotTakenError, TurnOverlay
from specifications.interfaces.chat import (
    CHAT_LABELS,
    ChatMember,
    ChatPlatformProtocol,
    IncomingChatMessage,
)
from specifications.interfaces.events import EventBusProtocol, EventType, SessionEvent
from specifications.interfaces.session import PUBLIC_THREAD_KEY, SPEAKER_PREFIX

logger = logging.getLogger(__name__)

PROGRESS_INTERVAL_SECONDS = 3.0
# A turn that sends no event for this long is reported as still running and no longer watched.
WATCH_TIMEOUT_SECONDS = 3600.0
# Turns a person may start per minute (a bucket per platform user).
TURNS_PER_MINUTE = 6
MAX_PROMPT_CHARS = 20_000
# The message id of a turn this bridge runs and shows itself; ``follow`` shows the others.
OWN_TURN_PREFIX = "chat-run-"
_CONNECT = re.compile(r"^\s*/?connect(?:\s+(\S+))?\s*$", re.I)
_DISCONNECT = re.compile(r"^\s*/?disconnect\s*$", re.I)
StopOutcome = Literal["running", "paused", "nothing"]
_STOP_REPLIES: dict[StopOutcome, str] = {
    "paused": "Stopped: I will not carry on with this.",
    "nothing": "You have nothing running here.",
}
_STOP = re.compile(r"^\s*/?stop\s*$", re.I)
_NEW = re.compile(r"^\s*/?new\s+(?=\S)", re.I)
# A decision is the whole message: "yes, but what does it push?" or "ok, wait" decides nothing.
_APPROVE = re.compile(r"^\s*(approve|approved|yes)\s*[.!]*\s*$", re.I)
_REJECT = re.compile(r"^\s*(reject|rejected|no|deny)\s*[.!]*\s*$", re.I)
# How much of the call to approve a thread shows.
APPROVAL_SHOWN_CHARS = 500


def turn_overlay(platform: str, member: ChatMember | None, owner: str) -> TurnOverlay:
    """What a turn of a chat session may do for the person who asked; ``owner`` is the member the
    session belongs to (the platform's guest, in a shared thread)."""
    label = CHAT_LABELS.get(platform, platform)
    about = (
        f"You are answering in a {label} thread. Each message is prefixed "
        "'[Speaker: <name>]'. Your final answer is posted in the thread by the platform: write "
        "it in Markdown, concise."
    )
    if member is None or not member.may_publish:
        return TurnOverlay(stable_suffix=about).for_guest()
    if owner == member.member_id:
        return TurnOverlay(stable_suffix=about)
    return TurnOverlay(
        stable_suffix=(
            f"{about} Others read this thread: each publication waits for the approval of the "
            "person who asked."
        )
    ).publishing_as(member.member_id)


@dataclass(frozen=True)
class PendingGate:
    """What a session is waiting for from the person who asked."""

    kind: str  # approval or question
    gate_id: str
    options: tuple[str, ...] = ()


@dataclass(frozen=True)
class BridgeCallbacks:
    """What the platform does for the bridge (wired by ``api/bootstrap/chat.py``)."""

    # (platform, tenant, user id, user name) -> the guest member that owns what they start.
    guest: Callable[[str, str, str, str], Awaitable[str]]
    # (platform, user id) -> the member they are linked to, or None.
    member: Callable[[str, str], Awaitable[ChatMember | None]]
    # (platform, user id, user name, code) -> why it failed, or None once linked.
    link: Callable[[str, str, str, str], Awaitable[str | None]]
    # A code posted where others read it: spent, so nobody else can use it.
    discard_code: Callable[[str], Awaitable[None]]
    # (platform, member id): forget the link.
    unlink: Callable[[str, str], Awaitable[None]]
    # (platform, conversation, a new session id, start over) -> the session a direct chat
    # without threads continues.
    direct_session: Callable[[str, str, str, bool], Awaitable[str]]
    # (session id, owner, title, metadata, member taking part): create the session when it does
    # not exist, and let the linked member who wrote in it take part; its owner.
    ensure_session: Callable[[str, str, str, dict[str, Any], str | None], Awaitable[str]]
    # (session id, message): what the session waits for, when its sender is the one to answer.
    pending_gate: Callable[[str, IncomingChatMessage], Awaitable[PendingGate | None]]
    # (session id, platform): whether the person the turn is for can answer on this platform.
    asked_here: Callable[[str, str], Awaitable[bool]]
    run_turn: Callable[..., Coroutine[Any, Any, None]]
    # Falsy when no turn runs. Otherwise the message was kept for the running turn, or, with
    # why as a string, for a turn of its own.
    hold_message: Callable[..., Awaitable[str | bool]]
    # (session id, approval id, yes or no, platform, the platform user who said it)
    submit_approval: Callable[[str, str, bool, str, str], Awaitable[None]]
    # (session id, question id, options, own words): None once answered, or the prompt of the
    # turn that carries on when the one that asked ended with its server.
    submit_answer: Callable[[str, str, list[str], str | None], Awaitable[str | None]]
    # (session id, message): stop the turn that runs, or what would resume a paused one, when
    # it is its sender's; whether there was any.
    stop_turn: Callable[[str, IncomingChatMessage], Awaitable[StopOutcome]]
    stored_answer: Callable[[str], Awaitable[str | None]]
    event_bus: EventBusProtocol
    org_id: str
    web_base_url: str = ""


@dataclass
class _Turn:
    message: IncomingChatMessage
    session_id: str
    # The message edited as the turn moves on; "" when what comes next is a new message.
    placeholder: str
    chunks: list[str] = field(default_factory=list)
    last_progress: float = 0.0
    error: str = ""
    # The turn paused for something (CI, a timer): it carries on by itself in a later turn.
    waiting: bool = False
    # A person stopped it: what it had written is no answer, and the stored one is older.
    stopped: bool = False
    # Started by no message here: its steps are not shown, only how it ends.
    followed: bool = False


class ChatBridge:
    def __init__(
        self,
        platform: ChatPlatformProtocol,
        callbacks: BridgeCallbacks,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.platform = platform
        self.callbacks = callbacks
        self._clock = clock
        self._buckets: dict[str, tuple[float, float]] = {}

    def session_id_of(self, message: IncomingChatMessage) -> str:
        """The thread's session (Docker-name safe, at most 64 characters)."""
        raw = f"{message.platform}_{message.conversation_id}_{message.thread_id}"
        clean = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw)
        if len(clean) <= 64:
            return clean
        # Teams' conversation ids alone are longer: cut, two threads of one would be one session.
        return f"{clean[:47]}_{hashlib.sha256(raw.encode()).hexdigest()[:16]}"

    async def handle(self, message: IncomingChatMessage) -> None:
        """Answer one message addressed to the bot."""
        if await self._command(message):
            return
        restart = message.direct and _NEW.match(message.text) is not None
        session_id = await self._session_for(message, restart)
        if _STOP.match(message.text):
            # A running turn's own message says how it ended; nothing else says a pause is over.
            outcome = await self.callbacks.stop_turn(session_id, message)
            if outcome != "running":
                await self._say(message, _STOP_REPLIES[outcome])
            return
        if await self._answered_gate(session_id, message):
            return
        if not self._admit(message.user_id):
            await self._say(message, "Too many requests: try again in a minute.")
            return
        member = await self.callbacks.member(message.platform, message.user_id)
        if member is None and not self.platform.admits_guest(message):
            await self._say(message, f"I only work for linked members here. {self._how_to_link()}")
            return
        text = _NEW.sub("", message.text, count=1) if restart else message.text
        prompt = f"{SPEAKER_PREFIX}{message.user_name}] {text[:MAX_PROMPT_CHARS]}"
        await self._start(message, session_id, prompt, member)

    async def _say(self, message: IncomingChatMessage, text: str) -> None:
        await self.platform.reply(message.conversation_id, message.thread_id, text)

    async def _session_for(self, message: IncomingChatMessage, restart: bool) -> str:
        own = self.session_id_of(message)
        if not message.direct or self.platform.threads_in_direct:
            return own
        fresh = self.session_id_of(replace(message, thread_id=message.message_id))
        return await self.callbacks.direct_session(
            message.platform, message.conversation_id, fresh, restart
        )

    async def _start(
        self,
        message: IncomingChatMessage,
        session_id: str,
        prompt: str,
        member: ChatMember | None,
    ) -> None:
        """Hand the message to the turn that is running, or run one."""
        guest = await self.callbacks.guest(
            message.platform, message.tenant_id, message.user_id, message.user_name
        )
        author = member.member_id if member is not None else guest
        owner = await self.callbacks.ensure_session(
            session_id,
            author if message.direct else guest,
            f"{CHAT_LABELS.get(message.platform, message.platform)}: {message.text[:40]}",
            {
                "chat_platform": message.platform,
                "chat_conversation_id": message.conversation_id,
                "chat_thread_id": message.thread_id,
                "chat_permalink": self.platform.permalink(message) or "",
                "chat_direct": message.direct,
                "chat_address": self.platform.address_of(message.conversation_id),
                "toolsets": [],
                PUBLIC_THREAD_KEY: not message.direct
                and await self.platform.is_public(message.conversation_id),
            },
            member.member_id if member is not None else None,
        )
        overlay = turn_overlay(self.platform.name, member, owner)
        held = await self.callbacks.hold_message(
            session_id=session_id,
            prompt=prompt,
            author_user_id=author,
            message_id=f"chat-{message.message_id}",
            overlay=overlay,
        )
        if held:
            if isinstance(held, str):
                await self._say(message, held)
            return
        await self._run(message, session_id, prompt, author, overlay)

    # -- commands --------------------------------------------------------------------------

    def _how_to_link(self) -> str:
        base = self.callbacks.web_base_url.rstrip("/")
        where = (
            f"[Settings > Chat accounts]({base}/settings/chat)"
            if base
            else "Settings > Chat accounts"
        )
        return (
            f"To link your Majordome account, make a code in {where} and send me "
            "`connect <code>` in a direct message."
        )

    async def _command(self, message: IncomingChatMessage) -> bool:
        """Whether the message was a command to the bridge itself."""
        if connect := _CONNECT.match(message.text):
            await self._connect(message, connect.group(1))
            return True
        if _DISCONNECT.match(message.text):
            member = await self.callbacks.member(message.platform, message.user_id)
            if member is not None:
                await self.callbacks.unlink(message.platform, member.member_id)
            await self._say(message, "Your account is not linked any more.")
            return True
        return False

    async def _connect(self, message: IncomingChatMessage, code: str | None) -> None:
        # Counted like a request, so codes cannot be guessed at speed.
        if not self._admit(message.user_id):
            await self._say(message, "Too many requests: try again in a minute.")
            return
        if code is None:
            await self._say(message, self._how_to_link())
            return
        if not message.direct:
            await self.callbacks.discard_code(code)
            await self._say(
                message,
                "Send codes to me in a direct message. I cancelled this one, since others could "
                "read it here: make another.",
            )
            return
        refused = await self.callbacks.link(
            message.platform, message.user_id, message.user_name, code
        )
        await self._say(
            message,
            refused
            or "Linked. I now work for you as your Majordome account: your agents, your keys, your "
            "Git identity. Send `disconnect` to undo it.",
        )

    # -- admission and limits --------------------------------------------------------------

    def _admit(self, user_id: str) -> bool:
        """A token bucket per user: ``TURNS_PER_MINUTE`` refilled over a minute."""
        now = self._clock()
        tokens, at = self._buckets.get(user_id, (float(TURNS_PER_MINUTE), now))
        tokens = min(float(TURNS_PER_MINUTE), tokens + (now - at) * TURNS_PER_MINUTE / 60.0)
        if tokens < 1:
            self._buckets[user_id] = (tokens, now)
            return False
        self._buckets[user_id] = (tokens - 1, now)
        if len(self._buckets) > 10_000:
            self._buckets.pop(next(iter(self._buckets)))
        return True

    async def _run(
        self,
        message: IncomingChatMessage,
        session_id: str,
        prompt: str,
        author: str,
        overlay: TurnOverlay,
    ) -> None:
        placeholder = await self.platform.reply(
            message.conversation_id, message.thread_id, "Working on it…"
        )
        turn = _Turn(message, session_id, placeholder)
        # Opened before the turn starts, so none of its events is missed.
        queue, close = self.callbacks.event_bus.open_queue(session_id, maxsize=0)
        runner: asyncio.Task[None] = asyncio.create_task(
            self.callbacks.run_turn(
                session_id=session_id,
                prompt=prompt,
                overlay=overlay,
                author_user_id=author,
                message_id=f"{OWN_TURN_PREFIX}{message.message_id}",
            )
        )
        try:
            await self._watch(turn, queue, runner)
        finally:
            close()
        await self._finish(turn)

    async def follow(self, session_id: str, metadata: dict[str, Any]) -> None:
        """Show, in the session's thread, a turn that no message of the thread started."""
        conversation = str(metadata.get("chat_conversation_id") or "")
        if not conversation:
            return
        self.platform.restore_address(conversation, str(metadata.get("chat_address") or ""))
        queue, close = self.callbacks.event_bus.open_queue(session_id, maxsize=0)
        try:
            events = _latest_turn(self.callbacks.event_bus.replay_since(session_id, 0)[0])
            if not events or str(events[0].payload.get("message_id") or "").startswith(
                OWN_TURN_PREFIX
            ):
                return
            turn = _Turn(
                IncomingChatMessage(
                    platform=self.platform.name,
                    conversation_id=conversation,
                    thread_id=str(metadata.get("chat_thread_id") or ""),
                    message_id="",
                    user_id="",
                    user_name="",
                    text="",
                ),
                session_id,
                placeholder="",
                followed=True,
            )
            seen = 0
            for event in events:
                seen = max(seen, event.seq)
                if await self._render(turn, event):
                    break
            else:
                await self._watch(turn, queue, None, after=seen)
        finally:
            close()
        await self._finish(turn)

    async def _watch(
        self,
        turn: _Turn,
        queue: asyncio.Queue[SessionEvent],
        runner: asyncio.Task[None] | None,
        after: int = 0,
    ) -> None:
        """Render the turn until it ends (``runner`` is the turn, when this process runs it)."""
        while True:
            getter = asyncio.ensure_future(queue.get())
            waited: set[asyncio.Future[Any]] = {getter, *({runner} if runner else ())}
            done, _ = await asyncio.wait(
                waited, timeout=WATCH_TIMEOUT_SECONDS, return_when=asyncio.FIRST_COMPLETED
            )
            if getter not in done:
                getter.cancel()
                if runner is not None and runner in done and runner.exception() is not None:
                    turn.error = str(runner.exception())
                return
            event = getter.result()
            if event.seq > after and await self._render(turn, event):
                return

    async def _render(self, turn: _Turn, event: SessionEvent) -> bool:
        """Render one event; True once the turn's closing status arrived."""
        payload = event.payload
        kind = event.event_type
        if kind == EventType.TOKEN:
            turn.chunks.append(str(payload.get("delta") or ""))
        elif kind == EventType.TOOL_STARTED and not payload.get("subagent_id"):
            turn.chunks.clear()
            await self._progress(turn, str(payload.get("name") or "a tool"))
        elif kind == EventType.ERROR:
            turn.error = str(payload.get("error") or "the turn failed")
        elif kind == EventType.DECISION_REQUIRED:
            await self._ask(turn, payload)
        elif (
            kind == EventType.APPROVAL_REQUIRED
            and payload.get("policy_decision", "require_human") == "require_human"
        ):
            await self._ask_approval(turn, payload)
        elif kind == EventType.STATUS_CHANGED and payload.get("final"):
            turn.waiting = payload.get("status") == "waiting"
            turn.stopped = payload.get("status") == "cancelled"
            return True
        return False

    async def _progress(self, turn: _Turn, tool: str) -> None:
        now = self._clock()
        if turn.followed or now - turn.last_progress < PROGRESS_INTERVAL_SECONDS:
            return
        turn.last_progress = now
        working = f"Working on it… ({tool.replace('_', ' ')})"
        if turn.placeholder:
            await self._safely_edit(turn, working)
        else:
            turn.placeholder = await self.platform.reply(
                turn.message.conversation_id, turn.message.thread_id, working
            )

    async def _need(self, turn: _Turn, text: str) -> None:
        """Ask the person. What follows is posted below their reply: written into the message
        above the question, the answer went unseen and notified nobody."""
        if turn.placeholder:
            await self._safely_edit(turn, "I need you for the next step, below.")
            turn.placeholder = ""
        if not turn.message.direct and self.platform.thread_note:
            text += f" {self.platform.thread_note}"
        await self._say(turn.message, text)

    async def _waits_elsewhere(self, turn: _Turn, what: str) -> bool:
        """Say where the turn is answered when the person it is for is nobody this platform
        knows; whether that was so. A turn a message here started is its sender's."""
        if not turn.followed or await self.callbacks.asked_here(
            turn.session_id, self.platform.name
        ):
            return False
        await self._say(
            turn.message,
            f"This work waits for {what[:APPROVAL_SHOWN_CHARS]}\n\nIt was not asked from here: "
            f"the person who asked answers {self._in_the_session(turn.session_id)}.",
        )
        return True

    async def _ask(self, turn: _Turn, payload: dict[str, Any]) -> None:
        if await self._waits_elsewhere(turn, f"a question: {payload.get('question_text')}"):
            return
        options = [str(o) for o in payload.get("options") or []]
        listed = "\n".join(f"{i}. {o}" for i, o in enumerate(options, 1))
        how = "the number of your choice, or your own answer" if options else "your answer"
        text = f"**{payload.get('question_text')}**\n{listed}\n\nReply with {how}."
        await self._need(turn, text)

    async def _ask_approval(self, turn: _Turn, payload: dict[str, Any]) -> None:
        if await self._waits_elsewhere(turn, f"an approval ({payload.get('action_type')})."):
            return
        what = str(payload.get("command_or_path") or payload.get("action_type") or "an action")
        risk = payload.get("risk_level", "medium")
        cut = ""
        if len(what) > APPROVAL_SHOWN_CHARS:
            cut = (
                f"\n\nOnly the first {APPROVAL_SHOWN_CHARS} of {len(what)} characters are shown: "
                f"read all of it {self._in_the_session(turn.session_id)} before you approve."
            )
        await self._need(
            turn,
            f"**Approval needed** ({risk} risk): `{what[:APPROVAL_SHOWN_CHARS]}`{cut}\n\n"
            "Reply **approve** or **reject**.",
        )

    def _in_the_session(self, session_id: str) -> str:
        base = self.callbacks.web_base_url.rstrip("/")
        return f"[in Majordome]({base}/chat/{session_id})" if base else "in the Majordome session"

    async def _answered_gate(self, session_id: str, message: IncomingChatMessage) -> bool:
        """Whether the message answered what the session waits for."""
        gate = await self.callbacks.pending_gate(session_id, message)
        if gate is None:
            return False
        try:
            if gate.kind == "approval":
                return await self._answer_approval(session_id, gate, message)
            return await self._answer_question(session_id, gate, message)
        except KeyError:
            await self._say(message, "That was already answered or expired.")
        except AnswerNotTakenError as err:
            await self._say(message, str(err))
        return True

    async def _answer_approval(
        self, session_id: str, gate: PendingGate, message: IncomingChatMessage
    ) -> bool:
        yes, no = _APPROVE.match(message.text), _REJECT.match(message.text)
        if not (yes or no):
            # Kept for the agent, which cannot read it before the approval is settled.
            await self._say(
                message,
                "First reply **approve** or **reject**, that word alone, to the step above.",
            )
            return False
        await self.callbacks.submit_approval(
            session_id, gate.gate_id, bool(yes), message.platform, message.user_id
        )
        return True

    async def _answer_question(
        self, session_id: str, gate: PendingGate, message: IncomingChatMessage
    ) -> bool:
        """An option by its number, else the person's own words."""
        text = message.text.strip()
        chosen: list[str] = []
        if gate.options and text.isdigit():
            if not 1 <= _number(text) <= len(gate.options):
                await self._say(
                    message,
                    f"Reply with a number from 1 to {len(gate.options)}, or your own answer.",
                )
                return True
            chosen = [gate.options[_number(text) - 1]]
        carry_on = await self.callbacks.submit_answer(
            session_id, gate.gate_id, chosen, None if chosen else text[:MAX_PROMPT_CHARS]
        )
        if carry_on is not None:
            member = await self.callbacks.member(message.platform, message.user_id)
            await self._start(message, session_id, carry_on, member)
        return True

    async def _answer_text(self, turn: _Turn) -> str:
        streamed = "".join(turn.chunks).strip()
        if turn.stopped:
            return f"{streamed}\n\nStopped.".strip()
        # A turn no message started may have said nothing: the stored answer is then an older one.
        stored = None if turn.followed else await self.callbacks.stored_answer(turn.session_id)
        text = (stored or streamed).strip()
        if turn.waiting:
            return f"{text}\n\n⏳ Paused: I will carry on here when it is over.".strip()
        return text or ("" if turn.followed else "Done.")

    async def _finish(self, turn: _Turn) -> None:
        if turn.error:
            text = "Something went wrong while I was working on this. Ask again, or open the session for the details."
        else:
            text = await self._answer_text(turn)
        if not text:
            return
        base = self.callbacks.web_base_url.rstrip("/")
        if base:
            text += f"\n\n[Open in Majordome]({base}/chat/{turn.session_id})"
        first, *rest = _split(text, self.platform.max_message_chars)
        if turn.placeholder:
            await self._safely_edit(turn, first)
        else:
            await self._say(turn.message, first)
        for part in rest:
            await self._say(turn.message, part)

    async def _safely_edit(self, turn: _Turn, text: str) -> None:
        try:
            await self.platform.edit(turn.message.conversation_id, turn.placeholder, text)
        except Exception as err:
            logger.info(
                "Could not edit the %s message; posting instead: %s", self.platform.name, err
            )
            await self.platform.reply(turn.message.conversation_id, turn.message.thread_id, text)


def _latest_turn(events: list[SessionEvent]) -> list[SessionEvent]:
    """The events of the session's latest turn, from the status that began it."""
    starts = [
        index
        for index, event in enumerate(events)
        if event.event_type is EventType.STATUS_CHANGED and event.payload.get("turn_start")
    ]
    return events[starts[-1] :] if starts else []


def _number(text: str) -> int:
    return int(text) if text.isdigit() and len(text) < 6 else 0


def _split(text: str, limit: int) -> list[str]:
    """``text`` in messages of at most ``limit`` characters, cut at line ends when possible."""
    parts: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        cut = cut if cut > limit // 2 else limit
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return [*parts, text]
