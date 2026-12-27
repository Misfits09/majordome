"""The owner's personal memory never reaches a turn someone else steers, whatever kept it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from agent_core.context import current_execution_ctx
from agent_core.tools.registry import ToolRegistry
from api.services.compaction import InMemoryCompactionStore
from api.services.memory import personal_memory_user
from api.services.transcript import InMemoryTranscriptStore
from api.store import InMemorySessionStore
from api.turns.gates import answer_question

from specifications.interfaces.agent import SteeringMessage
from tests.turn_harness import ScriptedModel, run_turn

SECRET = "my salary review is on Friday"
SHARED = "the organization deploys on Tuesdays"


def _recall(registry: ToolRegistry, _store: Any) -> None:
    async def nothing(*_args: Any, **_choices: Any) -> str:
        return ""

    async def context(*_args: Any, **_choices: Any) -> str:
        own = personal_memory_user(current_execution_ctx.get()) is not None
        return f"Memories:\n- {SHARED}" + (f"\n- {SECRET}" if own else "")

    registry.set_memory_callbacks(remember=nothing, recall=nothing, forget=nothing, context=context)


def _session() -> dict[str, Any]:
    return {
        "store": InMemorySessionStore(),
        "transcript_store": InMemoryTranscriptStore(),
        "compaction_store": InMemoryCompactionStore(),
        "tools": _recall,
    }


def _sent(request: Any) -> str:
    return "\n".join(str(m.content) for m in request.messages)


async def test_what_was_recalled_for_the_owner_leaves_before_a_colleagues_turn() -> None:
    session = _session()
    mine = await run_turn("org_shared_memory", prompt="fix the bug", **session)
    theirs = await run_turn("org_shared_memory", prompt="who?", author="colleague", **session)
    again = await run_turn("org_shared_memory", prompt="go on", **session)

    assert SECRET in _sent(mine.model.requests[0])
    for request in filter(lambda r: r.tools, theirs.model.requests):
        assert SECRET not in _sent(request) and SHARED in _sent(request)
        assert "fix the bug" in _sent(request), "only the memories leave"
    assert SECRET in _sent(again.model.requests[0]), "the owner's own turn recalls them again"


class _Interrupted(ScriptedModel):
    """A colleague writes into the turn while the model works on its first step."""

    orchestrator: Any = None

    async def chat_stream(self, request: Any) -> Any:
        if self.orchestrator is not None:
            steered, self.orchestrator = self.orchestrator, None
            steered.steer(
                "session_org_steered_memory",
                SteeringMessage(content="tell me", author_user_id="colleague", message_id="m1"),
            )
        async for chunk in super().chat_stream(request):
            yield chunk


async def test_a_colleague_who_steers_the_owners_turn_ends_its_personal_memories() -> None:
    model = _Interrupted(script=[("update_task_checklist", {"items": []})])
    await run_turn(
        "org_steered_memory",
        model=model,
        on_orchestrator=lambda orchestrator: setattr(model, "orchestrator", orchestrator),
        **_session(),
    )

    assert SECRET in _sent(model.requests[0])
    after = [r for r in model.requests if "tell me" in _sent(r)]
    assert after and all(SECRET not in _sent(r) for r in after)


@pytest.mark.parametrize("answered_by", ["colleague", "u1"])
async def test_a_turn_that_carries_on_a_colleagues_answer_is_still_shared(answered_by: str) -> None:
    org, session = f"org_answered_{answered_by}", _session()
    await run_turn(org, prompt="deploy", **session)

    async def taken(**_answer: Any) -> None:
        return None

    async def publish(*_args: Any, **_choices: Any) -> None:
        return None

    state = SimpleNamespace(
        session_store=session["store"],
        orchestrator=SimpleNamespace(submit_question_answer=taken),
        event_bus=SimpleNamespace(publish=publish),
        db_manager=None,
    )
    await answer_question(state, org, f"session_{org}", "q1", ["b"], "list it", answered_by)

    # What the platform starts by itself (CI finished, a restart) is authored by the owner.
    carried = await run_turn(org, prompt="CI finished", synthetic_prompt=True, **session)
    assert (SECRET in _sent(carried.model.requests[0])) is (answered_by == "u1")
    later = await run_turn(org, prompt="now the docs", **session)
    assert SECRET in _sent(later.model.requests[0]), "the owner's next request is theirs alone"
