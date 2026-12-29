"""What a session's record says of its latest turn, for a reader that did not follow it live.

A transport that shows turns elsewhere (a Slack thread) may take over from another server in the
middle of one, or after its end. The record then tells it which turn it is, whether it ended and
which questions wait for a person; the live events say it to those who listened.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from specifications.interfaces.session import SessionRecord

CURRENT_TURN_KEY = "current_turn"
OPEN_GATES_KEY = "open_gates"
# Why the latest turn failed: ``{kind, error, at}``.
LAST_TURN_ERROR_KEY = "last_turn_error"
# A backstop: what a gate shows is bounded where it is made (``MAX_APPROVAL_DIFF_CHARS``, a plan's
# limits). Said when it cuts, since a person approves what they read here.
MAX_GATE_TEXT = 40_000
_GATE_CUT = f"\n… (cut at {MAX_GATE_TEXT} characters)"


@dataclass(frozen=True)
class LatestTurn:
    """The latest turn: ``ended`` is its outcome, empty while it runs or is to be resumed."""

    id: str
    message_id: str = ""
    started_at: int = 0
    ended: str = ""
    ended_at: int = 0
    # Whether the last assistant entry of the history is its answer; None in an older record.
    answered: bool | None = None


def _metadata(record: SessionRecord) -> dict[str, Any]:
    return dict(record.metadata) if isinstance(record.metadata, dict) else {}


def latest_turn(record: SessionRecord) -> LatestTurn | None:
    raw = _metadata(record).get(CURRENT_TURN_KEY)
    if not isinstance(raw, dict) or not raw.get("id"):
        return None
    return LatestTurn(
        id=str(raw["id"]),
        message_id=str(raw.get("message_id") or ""),
        started_at=int(raw.get("started_at") or 0),
        ended=str(raw.get("ended") or ""),
        ended_at=int(raw.get("ended_at") or 0),
        answered=bool(raw["answered"]) if "answered" in raw else None,
    )


def mark_turn_begun(record: SessionRecord, turn_id: str, message_id: str | None) -> None:
    metadata = _metadata(record)
    metadata[CURRENT_TURN_KEY] = {
        "id": turn_id,
        "message_id": message_id or "",
        "started_at": int(time.time()),
    }
    # What an earlier turn asked is nobody's to answer any more.
    metadata.pop(OPEN_GATES_KEY, None)
    record.metadata = metadata


def mark_turn_ended(
    record: SessionRecord, turn_id: str, message_id: str | None, outcome: str, *, answered: bool
) -> None:
    """Written with the turn's answer, before its closing event: who finds the turn still open
    here will hear that event. ``answered`` when the last assistant entry is its answer."""
    known = latest_turn(record)
    started_at = known.started_at if known is not None and known.id == turn_id else 0
    metadata = _metadata(record)
    metadata[CURRENT_TURN_KEY] = {
        "id": turn_id,
        "message_id": message_id or "",
        "started_at": started_at or int(time.time()),
        "ended": outcome,
        "ended_at": int(time.time()),
        "answered": answered,
    }
    metadata.pop(OPEN_GATES_KEY, None)
    record.metadata = metadata


def stored_answer(record: SessionRecord, turn_id: str = "") -> str | None:
    """The answer of the session's latest turn (of ``turn_id``, when given) as stored; ``None``
    when it left none. Never an earlier turn's: one the platform started has no message of a
    person before its answer that would tell them apart."""
    turn = latest_turn(record)
    marked = turn is not None and turn.answered is not None
    if turn is not None and turn_id and turn.id != turn_id:
        return None
    if marked and turn is not None and not turn.answered:
        return None
    for message in reversed(record.conversation_history):
        if message.role == "assistant" and (marked or not message.tool_calls):
            return message.content or None
        if message.role == "user" and not marked:
            return None
    return None


def open_gates(record: SessionRecord) -> dict[str, dict[str, Any]]:
    """The questions and approvals the running turn waits on: ``{id: {kind, payload}}``."""
    raw = _metadata(record).get(OPEN_GATES_KEY)
    return {k: v for k, v in raw.items() if isinstance(v, dict)} if isinstance(raw, dict) else {}


def keep_gate(record: SessionRecord, gate_id: str, kind: str, payload: dict[str, Any]) -> None:
    """Written before the gate's event, for the same reason."""
    shown = {
        k: v[: MAX_GATE_TEXT - len(_GATE_CUT)] + _GATE_CUT
        if isinstance(v, str) and len(v) > MAX_GATE_TEXT
        else v
        for k, v in payload.items()
    }
    gates = {**open_gates(record), gate_id: {"kind": kind, "payload": shown}}
    record.metadata = {**_metadata(record), OPEN_GATES_KEY: gates}


def drop_gate(record: SessionRecord, gate_id: str) -> None:
    gates = {k: v for k, v in open_gates(record).items() if k != gate_id}
    metadata = _metadata(record)
    metadata.pop(OPEN_GATES_KEY, None)
    record.metadata = {**metadata, **({OPEN_GATES_KEY: gates} if gates else {})}
