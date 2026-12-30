"""Every request a turn waits on is shown to whoever looks, until it is answered anywhere."""

from __future__ import annotations

import asyncio
import time

import pytest
from api.db.models import TurnTraceModel
from api.db.store import TurnTraceStore
from api.main import app
from api.services.pending_gates import read_pending_gates
from api.services.turn_trace import (
    INTERRUPTED_TURN_ERROR,
    TurnTraceAccumulator,
    begin_turn_trace,
)
from api.turns.tasks import start_turn
from sqlalchemy import update

from specifications.interfaces.events import EventType, SessionEvent
from specifications.interfaces.llm import ToolDefinition
from specifications.interfaces.session import SessionRecord
from specifications.interfaces.turn_marks import MAX_GATE_TEXT, keep_gate, mark_turn_begun
from tests.integration.test_rewind import HEADERS, ORG, Platform, platform
from tests.support.live_tab import live_tab

__all__ = ["platform"]


async def _waiting(platform: Platform, *approvals: str, question: str = "") -> asyncio.Task[None]:
    """A running turn that waits on all of these at once, as its subagents' requests do."""
    registry = app.state.tool_registry

    async def ask_side_by_side() -> str:
        approve, ask = registry._turn_callback("approval"), registry._turn_callback("question")
        asked = [approve("deploy", what, "high") for what in approvals]
        if question:
            asked.append(ask(question, ["a", "b"], False, None))
        return "\n".join(str(answer) for answer in await asyncio.gather(*asked))

    registry.register_dynamic_tool(
        ToolDefinition("ask_side_by_side", "Asks.", {"type": "object", "properties": {}}),
        ask_side_by_side,
    )
    platform.model.steps = [("call", "ask_side_by_side", {})]
    platform.model.final_text = "Done."
    turn = await start_turn(
        app.state, platform.session_id, "go", message_id="msg-go", author_user_id="dev_user"
    )
    assert turn is not None
    return turn


@pytest.mark.parametrize("first", [0, 1], ids=["the older first", "the newer first"])
async def test_two_requests_at_once_are_both_shown_and_the_turn_ends_once_both_are_answered(
    platform: Platform, first: int
) -> None:
    turn = await _waiting(platform, "deploy api", "deploy web")
    async with live_tab(app, platform.session_id, HEADERS) as watching:
        ids = [
            (await watching.event("approval_required", command_or_path=what))["action_id"]
            for what in ("deploy api", "deploy web")
        ]
        async with live_tab(app, platform.session_id, HEADERS) as reloaded:
            shown = (await reloaded.snapshot())["pending_approvals"]
            assert sorted(g["action_id"] for g in shown) == sorted(ids)

            reloaded.send(type="approval", action_id=ids[first], approved=True)
            # The other tab hears it, so its card leaves too.
            decided = await watching.event("approval_decided", action_id=ids[first])
            assert decided["approved"] is True

        async with live_tab(app, platform.session_id, HEADERS) as again:
            left = (await again.snapshot())["pending_approvals"]
            assert [g["action_id"] for g in left] == [ids[1 - first]]
            again.send(type="approval", action_id=ids[1 - first], approved=False)
            no = await watching.event("approval_decided", action_id=ids[1 - first])
            assert no["approved"] is False
            await asyncio.wait_for(turn, 20)

    async with live_tab(app, platform.session_id, HEADERS) as after:
        frame = await after.snapshot()
        assert (frame["pending_approvals"], frame["pending_approval"]) == ([], None)


async def test_a_request_outlives_the_events_and_the_output_of_the_call_beside_it(
    platform: Platform,
) -> None:
    turn = await _waiting(platform, "deploy")
    async with live_tab(app, platform.session_id, HEADERS) as tab:
        gate = await tab.event("approval_required")
        bus = app.state.event_bus
        for _ in range(3):  # what a long command beside it says while it runs
            await bus.publish(
                SessionEvent(
                    platform.session_id,
                    EventType.STATUS_CHANGED,
                    {"status": "running", "message": "Running a command..."},
                )
            )
        bus._history.drop(platform.session_id)  # the retained events wrapped

        async with live_tab(app, platform.session_id, HEADERS) as late:
            shown = (await late.snapshot())["pending_approvals"]
            assert [g["action_id"] for g in shown] == [gate["action_id"]]
            late.send(type="approval", action_id=gate["action_id"], approved=True)
            await asyncio.wait_for(turn, 20)


async def test_a_long_request_is_shown_whole_after_a_reload(platform: Platform) -> None:
    command = "echo " + "x" * MAX_GATE_TEXT + " && rm -rf build"
    turn = await _waiting(platform, command)
    async with live_tab(app, platform.session_id, HEADERS) as tab:
        gate = await tab.event("approval_required")
        assert gate["command_or_path"] == command
        async with live_tab(app, platform.session_id, HEADERS) as late:
            assert (await late.snapshot())["pending_approvals"] == [gate]
        tab.send(type="approval", action_id=gate["action_id"], approved=True)
        await asyncio.wait_for(turn, 20)


async def test_a_question_answered_a_moment_ago_is_not_asked_again(platform: Platform) -> None:
    turn = await _waiting(platform, "deploy", question="Which?")
    async with live_tab(app, platform.session_id, HEADERS) as tab:
        question = await tab.event("decision_required")
        approval = await tab.event("approval_required")
        frame = {"type": "answer_question", "question_id": question["question_id"]}
        tab.send(**frame, selected_options=["a"])
        await tab.event("decision_submitted")
        gates = await read_pending_gates(
            app.state.session_store, app.state.event_bus, ORG, platform.session_id
        )
        assert gates.decisions == ()
        assert [g["action_id"] for g in gates.approvals] == [approval["action_id"]]
        # Clicked twice, or by two people: the second is told, and the card does not come back.
        tab.send(**frame, selected_options=["b"])
        await tab.until(lambda f: f.get("code") == "question_unanswered")
        tab.send(type="approval", action_id=approval["action_id"], approved=True)
        await asyncio.wait_for(turn, 20)


async def test_a_stop_withdraws_the_request_everywhere(platform: Platform) -> None:
    turn = await _waiting(platform, "deploy")
    async with live_tab(app, platform.session_id, HEADERS) as tab:
        gate = await tab.event("approval_required")
        tab.send(type="cancel")
        await tab.until(lambda f: (f.get("payload") or {}).get("final") is True)
        await asyncio.wait_for(turn, 20)
        tab.send(type="approval", action_id=gate["action_id"], approved=True)
        refused = await tab.until(lambda f: f.get("code") == "approval_unanswered")
        assert refused["retry"] is False


async def test_a_page_opened_between_a_crash_and_the_resume_shows_what_was_done(
    platform: Platform,
) -> None:
    db = getattr(app.state, "db_manager", None)
    if db is None:
        pytest.skip("a turn is resumed from the database")
    trace = TurnTraceAccumulator(session_id=platform.session_id, org_id=ORG, turn_index=1)
    await begin_turn_trace(db, trace)
    step = {"id": "c1", "name": "bash_exec", "status": "success", "result": "built"}
    await TurnTraceStore(db).record_tool_call(trace.trace_id, ORG, step)
    gate = {"action_id": "ap_left", "policy_decision": "require_human"}

    def left_waiting(record: SessionRecord) -> None:
        mark_turn_begun(record, trace.trace_id, "msg-go")
        keep_gate(record, "ap_left", "approval", gate)

    await app.state.session_store.mutate_session(platform.session_id, ORG, left_waiting)
    async with db.session(tenant_org_id=ORG) as session:
        await session.execute(
            update(TurnTraceModel)
            .where(TurnTraceModel.id == trace.trace_id)
            .values(status="interrupted", error=INTERRUPTED_TURN_ERROR, ended_at=int(time.time()))
        )

    async with live_tab(app, platform.session_id, HEADERS) as tab:
        frame = await tab.snapshot()
        assert frame["running_turn"]["status"] == "interrupted"
        assert [s["id"] for s in frame["running_turn"]["steps"]] == ["c1"]
        # Nobody waits for the answer of a request its server took with it.
        assert frame["pending_approvals"] == []
        tab.send(type="approval", action_id="ap_left", approved=True)
        refused = await tab.until(lambda f: f.get("code") == "approval_unanswered")
        assert refused["retry"] is False
