"""A long turn compacts more than once and still has the person's first request, word for word."""

from __future__ import annotations

from typing import Any

from api.services.settings import save_org_config
from api.services.transcript import InMemoryTranscriptStore
from api.store import InMemorySessionStore

from specifications.interfaces.llm import ChatMessage
from tests.turn_harness import SCRIPTED_SUMMARY, run_turn

REQUEST = "Implement SVC-21926, and never re-consume an event twice"


async def test_a_turn_that_compacts_twice_keeps_the_request_and_a_checked_summary() -> None:
    org = "long_turn_compaction"
    await save_org_config(None, org, "models", {"context_windows": {"*": 8_000}}, [])
    script = [("bash_exec", {"command": f"echo step {n}", "cwd": "/workspace"}) for n in range(60)]

    outcome = await run_turn(org, prompt=REQUEST, script=script)

    compactions = outcome.events_of("context_compacted")
    assert len(compactions) >= 2, "the window forces more than one compaction"
    assert all(e.payload["summary_status"] == "model" for e in compactions)
    assert outcome.model.summary_requests >= 2
    steps = [r for r in outcome.model.requests if r.tools and r.tool_choice != "none"]
    last = steps[-1]
    assert any(REQUEST in (m.content or "") for m in last.messages), "the request survives"
    assert sum(SCRIPTED_SUMMARY in (m.content or "") for m in last.messages) == 1, "one checkpoint"


async def test_by_default_the_turns_model_summarises_the_conversation_as_it_was_sent() -> None:
    org = "compaction_summary_model"
    await save_org_config(None, org, "models", {"context_windows": {"*": 12_000}}, [])
    script = [("bash_exec", {"command": f"echo step {n}", "cwd": "/workspace"}) for n in range(90)]

    outcome = await run_turn(org, prompt=REQUEST, script=script)

    requests = [r for r in outcome.model.requests if r.tools]
    asked = next(n for n, r in enumerate(requests) if r.tool_choice == "none")
    step, summary = requests[asked - 1], requests[asked]
    assert (summary.model, summary.tools) == (step.model, step.tools)

    def said(messages: list[ChatMessage]) -> list[Any]:
        return [(m.role, m.content, m.tool_calls, m.tool_call_id) for m in messages]

    assert said(summary.messages)[: len(step.messages)] == said(step.messages)


def _checklist(status: str) -> tuple[str, dict[str, Any]]:
    tasks = [
        {"id": "1", "title": "Move the ledger table", "status": status},
        {"id": "2", "title": "Announce it", "status": "pending"},
    ]
    return "update_task_checklist", {"tasks": tasks}


async def test_a_task_finished_after_a_compaction_is_not_shown_as_in_progress_again() -> None:
    org = "compaction_checklist"
    await save_org_config(None, org, "models", {"context_windows": {"*": 12_000}}, [])
    steps = [("bash_exec", {"command": f"echo step {n}", "cwd": "/workspace"}) for n in range(90)]
    transcripts, store = InMemoryTranscriptStore(), InMemorySessionStore()

    first = await run_turn(
        org,
        prompt=REQUEST,
        script=[_checklist("in_progress"), *steps, _checklist("completed")],
        store=store,
        transcript_store=transcripts,
    )
    assert first.events_of("context_compacted")
    second = await run_turn(org, prompt="What is left?", store=store, transcript_store=transcripts)

    request = next(r for r in second.model.requests if r.tools and r.tool_choice != "none")
    sent = [m.content or "" for m in request.messages]
    shown = [text for text in sent if "[Context: checklist]" in text]
    assert "- [x] Move the ledger table" in shown[-1], "the new turn says how things are now"
    (bridge,) = [text for text in sent if "[Compacted " in text]
    assert "ledger table" not in bridge, "nor does the compaction keep the list of its time"
