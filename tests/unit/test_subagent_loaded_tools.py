"""What a subagent loads is its own: the parent's next request sends the tools it had."""

from __future__ import annotations

from api.services.settings import save_org_config

from tests.turn_harness import run_turn


async def test_a_subagents_tools_do_not_join_its_parents_requests() -> None:
    org = "org_child_tools"
    # Small enough that only the core tools are sent and the others are loaded when called.
    await save_org_config(None, org, "models", {"context_windows": {"*": 16_000}}, [])

    outcome = await run_turn(
        org,
        steps=[
            ("call", "delegate_subagent", {"role": "explorer", "task": "look around"}),
            ("call", "list_dir", {"path": "."}),
            ("say", "The child's report."),
            ("say", "Done."),
        ],
    )

    sent = [{t.name for t in r.tools} for r in outcome.model.requests if r.tools]
    parents = [names for names in sent if "delegate_subagent" in names]
    assert any("list_dir" in names for names in sent), "the child loaded it"
    assert parents and all("list_dir" not in names for names in parents)
