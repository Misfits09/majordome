"""A repository's instructions reach the agent whole, and a subfolder's when it goes there."""

from __future__ import annotations

from typing import Any

import pytest
from agent_core.tools.folder_instructions import _folders
from agent_core.turn_context import (
    added_note,
    folder_part,
    last_said,
    standing_parts,
    without_superseded_parts,
)
from api.services.session_support import ACTIVE_REPOSITORY_KEY
from api.services.settings import save_org_config
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.sandbox import SandboxStatus, WorkspaceSpec
from specifications.interfaces.session import SessionRecord
from tests.turn_harness import InMemorySessionStore, run_turn

ROOT = "/workspace/mono"
MIDDLE_RULE = "Payments are never logged."


async def _workspace(org: str, files: dict[str, str]) -> tuple[FakeSandboxDriver, Any]:
    """A running session whose active repository holds ``files``."""
    driver, store = FakeSandboxDriver(), InMemorySessionStore()
    session_id = f"session_{org}"
    await driver.ensure_workspace(WorkspaceSpec(session_id, org, "u1", "majordome-sandbox:dev"))
    await driver.start_sandbox(session_id)
    for path, content in files.items():
        await driver.write_file(session_id, f"{ROOT}/{path}", content)
    await store.create_session(
        SessionRecord(
            session_id=session_id,
            tenant_org_id=org,
            tenant_user_id="u1",
            title="mono",
            sandbox_status=SandboxStatus.RUNNING,
            metadata={ACTIVE_REPOSITORY_KEY: ROOT},
        )
    )
    return driver, store


def _sent(request: Any) -> str:
    return "\n".join(str(m.content) for m in request.messages)


def _long(size: int) -> str:
    lines = ["# Rules"] + ["Keep functions small and tested." for _ in range(size // 66)]
    return "\n".join([*lines, MIDDLE_RULE, *lines[1:]])


@pytest.mark.asyncio
async def test_a_folders_rules_join_the_request_once_when_the_agent_works_there() -> None:
    org = "org_folder_rules"
    driver, store = await _workspace(
        org,
        {
            "AGENTS.md": "Root rule: use make.",
            "services/payments/AGENTS.md": "Amounts are integers of cents.",
            "services/payments/api.py": "amount = 1\n",
            "services/payments/db.py": "table = 'p'\n",
        },
    )

    outcome = await run_turn(
        org,
        driver=driver,
        store=store,
        script=[
            (
                "file_edit",
                {
                    "path": "services/payments/api.py",
                    "target_block": "amount = 1",
                    "replacement_block": "amount = 100",
                },
            ),
            ("file_read", {"path": "services/payments/db.py"}),
        ],
    )

    assert "Amounts are integers" not in _sent(outcome.model.requests[0])
    for request in outcome.model.requests[1:3]:
        assert _sent(request).count("Amounts are integers of cents.") == 1
        assert _sent(request).count("Root rule: use make.") == 1

    # A folder's rules add to the repository's: pruning what a later note replaced loses neither,
    # and a later turn that reads the same rules again does not repeat them.
    conversation = outcome.model.requests[2].messages
    latest = last_said(conversation)
    pruned = [without_superseded_parts(m, latest, i) for i, m in enumerate(conversation)]
    said = "\n".join(str(m.content) for m in pruned)
    assert "Root rule: use make." in said and "Amounts are integers of cents." in said
    held = {n: t for n, t in standing_parts(conversation).items() if "integers of cents" in t}
    assert added_note(held, conversation) is None
    changed = added_note({name: "Amounts are decimals." for name in held}, conversation)
    assert changed is not None and "decimals" in str(changed.content)


@pytest.mark.asyncio
@pytest.mark.setting("general.project_instructions_max_bytes")
async def test_a_long_root_file_is_whole_and_a_cut_one_is_said_in_the_session() -> None:
    org = "org_long_rules"
    driver, store = await _workspace(org, {"AGENTS.md": _long(27_000)})

    whole = await run_turn(org, driver=driver, store=store, prompt="Hello.")

    assert MIDDLE_RULE in _sent(whole.model.requests[0])
    assert whole.events_of("instructions_cut") == []

    org = "org_cut_rules"
    await save_org_config(None, org, "general", {"project_instructions_max_bytes": 8192}, [])
    driver, store = await _workspace(org, {"AGENTS.md": _long(27_000)})

    cut = await run_turn(org, driver=driver, store=store, prompt="Hello.")

    sent = _sent(cut.model.requests[0])
    assert MIDDLE_RULE not in sent and "left out" in sent
    [notice] = cut.events_of("instructions_cut")
    assert notice.payload["path"] == f"{ROOT}/AGENTS.md" and notice.payload["limit"] == 8192


@pytest.mark.asyncio
async def test_a_huge_folder_file_is_cut_and_the_person_is_told() -> None:
    org = "org_huge_folder"
    driver, store = await _workspace(org, {"lib/AGENTS.md": _long(200_000), "lib/a.py": "x = 1\n"})

    outcome = await run_turn(
        org, driver=driver, store=store, script=[("file_read", {"path": "lib/a.py"})]
    )

    assert len(_sent(outcome.model.requests[1])) - len(_sent(outcome.model.requests[0])) < 12_000
    [notice] = outcome.events_of("instructions_cut")
    assert notice.payload["path"] == f"{ROOT}/lib/AGENTS.md"


@pytest.mark.asyncio
async def test_folder_rules_stop_at_the_turns_budget_and_never_come_from_a_dependency() -> None:
    org = "org_many_folders"
    files = {f"m{n}/AGENTS.md": f"Module {n} rule.\n" + _long(7_000) for n in range(12)}
    files |= {f"m{n}/a.py": "x = 1\n" for n in range(12)}
    files |= {"node_modules/pkg/AGENTS.md": "Package rule.", "node_modules/pkg/i.js": "1\n"}
    driver, store = await _workspace(org, files)

    reads = [("file_read", {"path": "node_modules/pkg/i.js"})]
    reads += [("file_read", {"path": f"m{n}/a.py"}) for n in range(12)]
    outcome = await run_turn(org, driver=driver, store=store, script=reads)

    requests = [r for r in outcome.model.requests if r.tools]
    sent = _sent(requests[-1])
    assert "Package rule." not in sent
    assert sent.count("Other folders you work in may have their own") == 1
    assert "Module 0 rule." in sent and "Module 11 rule." not in sent
    assert len(sent) - len(_sent(requests[0])) < 60_000


def test_a_subagents_own_tree_is_read_like_the_repository_it_stands_for() -> None:
    tree = "/workspace/.majordome/worktrees/sub_1"

    assert _folders(f"{tree}/services/pay/a.py", tree) == [
        f"{tree}/services",
        f"{tree}/services/pay",
    ]
    assert _folders("/workspace/other/lib/a.py", f"{ROOT}") == [
        "/workspace/other",
        "/workspace/other/lib",
    ]
    assert _folders("/workspace/.majordome/outputs/a.txt", ROOT) == []
    assert _folders("/etc/passwd", ROOT) == []


@pytest.mark.asyncio
async def test_switching_repository_adds_its_rules_and_keeps_those_of_the_first() -> None:
    org = "org_switch_rules"
    driver, store = await _workspace(org, {"AGENTS.md": "Mono rule.", ".git/HEAD": "ref"})
    web = {"AGENTS.md": "Web rule.", ".git/HEAD": "ref", "a.ts": "let a = 1\n"}
    for path, content in web.items():
        await driver.write_file(f"session_{org}", f"/workspace/web/{path}", content)

    outcome = await run_turn(
        org,
        driver=driver,
        store=store,
        script=[
            ("set_active_repository", {"path": "/workspace/web"}),
            ("file_read", {"path": "a.ts"}),
            ("set_active_repository", {"path": ROOT}),
        ],
    )

    for request in outcome.model.requests[1:4]:
        latest = last_said(request.messages)
        kept = [without_superseded_parts(m, latest, i) for i, m in enumerate(request.messages)]
        said = "\n".join(str(m.content) for m in kept)
        assert (said.count("Web rule."), said.count("Mono rule.")) == (1, 1)


@pytest.mark.asyncio
async def test_a_spent_budget_never_replaces_rules_given_whole() -> None:
    org = "org_spent_rules"
    folders = {f"p{n}/AGENTS.md": _long(7_000) for n in range(6)}
    driver, store = await _workspace(org, {**folders, **{f"p{n}/a.py": "a" for n in range(6)}})
    outcome = await run_turn(
        org,
        driver=driver,
        store=store,
        script=[("file_read", {"path": f"p{n}/a.py"}) for n in range(6)],
    )
    notices = {
        name
        for name, text in standing_parts(outcome.model.requests[6].messages).items()
        if "may have their own AGENTS.md" in text
    }
    assert notices == {folder_part("*")}
