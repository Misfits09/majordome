"""What an agent is offered matches what it may call, and what it looks for can be found."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from agent_core.tools.project_instructions import clamp_instructions
from agent_core.tools.registry import ToolRegistry
from api.services import skills_lookup
from api.services.personas import DEFAULT_AGENT_PERSONAS
from api.turns.context import TurnSelection

from tests.turn_harness import run_turn


def _skills(org: str, count: int) -> None:
    skills_lookup._memory_skills[org] = {
        f"skill-{n}": {
            "name": f"skill-{n:02d}",
            "description": "Release the billing service." if n == count - 1 else "Routine work.",
            "body": "Upgrade $ARGUMENTS now.",
            "runtime": "text",
            "is_active": True,
            "scope": "org",
        }
        for n in range(count)
    }


def _result(outcome: Any, tool: str) -> str:
    return next(
        str(e.payload["result"])
        for e in outcome.events_of("tool_completed")
        if e.payload["name"] == tool
    )


@pytest.mark.parametrize("persona", [p.id for p in DEFAULT_AGENT_PERSONAS])
@pytest.mark.asyncio
async def test_a_built_in_agent_can_get_code_and_is_told_of_no_tool_it_lacks(persona: str) -> None:
    org = f"org_builtin_{persona}"
    _skills(org, 2)

    outcome = await run_turn(
        org,
        script=[
            ("clone_repository", {"repository": "acme/app"}),
            ("execute_skill", {"skill_name": "skill-00", "arguments": {}}),
        ],
        selection=TurnSelection(agent_id=persona),
    )

    refused = [
        r
        for r in (_result(outcome, "clone_repository"), _result(outcome, "execute_skill"))
        if "tool scope" in r
    ]
    assert refused == []
    agent = next(p for p in DEFAULT_AGENT_PERSONAS if p.id == persona)
    if "*" in agent.whitelisted_tools:
        return
    prompt = str(outcome.model.requests[0].messages[0].content)
    known = {d.name for d in ToolRegistry().get_tool_definitions()}
    named = set(re.findall(r"`([a-z_]+)`", prompt))
    loadable = {"search_tools", "load_tools"}
    assert (named & known) - set(agent.whitelisted_tools) - loadable - {
        "update_task_checklist",
        "ask_question",
    } == set()


@pytest.mark.asyncio
async def test_no_prompt_section_names_skills_an_agent_cannot_load() -> None:
    org = "org_no_skills"
    _skills(org, 2)

    outcome = await run_turn(org, tools=lambda registry, _store: None, metadata={})
    assert "[Skills]" in str(outcome.model.requests[0].messages[0].content)

    narrowed = await run_turn(
        f"{org}_narrow", overlay=_without("execute_skill"), prompt="Look around."
    )
    prompt = str(narrowed.model.requests[0].messages[0].content)
    assert "[Skills]" not in prompt and "execute_skill" not in prompt


def _without(tool: str) -> Any:
    from specifications.interfaces.agent import TurnOverlay

    return TurnOverlay(denied_tools=frozenset({tool}))


@pytest.mark.asyncio
async def test_a_skill_past_the_listed_ones_is_found_and_takes_its_arguments() -> None:
    org = "org_many_skills"
    _skills(org, 31)

    outcome = await run_turn(
        org,
        script=[
            ("search_tools", {"query": "billing release"}),
            ("execute_skill", {"skill_name": "skill-30", "arguments": {"target": "lodash"}}),
        ],
    )

    prompt = str(outcome.model.requests[0].messages[0].content)
    assert "skill-30" not in prompt and "find them with `search_tools`" in prompt
    assert "skill-30: Release the billing service." in _result(outcome, "search_tools")
    sent = " ".join(str(m.content) for r in outcome.model.requests for m in r.messages)
    assert "Upgrade lodash now." in sent and "$ARGUMENTS" not in sent


@pytest.mark.parametrize(
    ("phrase", "tool"),
    [
        ("pull request review", "github_pull_request"),
        ("run in background", "process_start"),
        ("undo changes", "git_revert"),
        ("ci logs", "github_actions"),
        ("forget a memory", "forget"),
        ("search the web", "web_search"),
    ],
)
@pytest.mark.asyncio
async def test_a_tool_is_found_by_what_one_wants_to_do(phrase: str, tool: str) -> None:
    found = str(await ToolRegistry().call_tool("search_tools", {"query": phrase}))

    assert found.splitlines()[0].startswith(f"- {tool}"), found[:600]


def test_no_tool_definition_refers_to_a_dropped_definition() -> None:
    for definition in ToolRegistry().get_tool_definitions():
        assert "$ref" not in json.dumps(definition.parameters_json_schema), definition.name


def test_a_cut_instruction_file_names_parameters_file_read_has() -> None:
    marker = clamp_instructions("line\n" * 100_000, "/workspace/AGENTS.md")
    read = next(d for d in ToolRegistry().get_tool_definitions() if d.name == "file_read")

    for parameter in ("start_line", "end_line"):
        assert parameter in marker and parameter in read.parameters_json_schema["properties"]
