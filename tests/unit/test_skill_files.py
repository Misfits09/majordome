"""The files a skill carries: from its repository or attached where it was written. Loading the
skill puts them in the sandbox, its instructions say where, a change to one of them marks the skill
as edited, and an unchanged skill is not reported as edited at the next turn."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from agent_core.standing import MAX_SKILL_CHARS
from api.services.compaction import InMemoryCompactionStore
from api.services.external_sources import external_source_store
from api.services.skill_files import (
    MAX_FILE_BYTES,
    MAX_FILES,
    MAX_LISTED_FILES,
    SkillFileError,
    delete_files_of,
    files_note,
    files_of,
    put_in_sandbox,
    save_files,
    validate_files,
)
from api.services.skills_lookup import _memory_skill_files, _memory_skills
from api.services.source_sync import import_entries, synchronise
from api.services.transcript import InMemoryTranscriptStore
from api.store import InMemorySessionStore
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.external_sources import ExternalSource, LinkedFile
from specifications.interfaces.ownership import Owner
from tests.support.fake_source import FakeRepository, FakeSourceAccess, skill_md
from tests.support.sandbox import running
from tests.turn_harness import run_turn

FOLDER = "/workspace/.majordome/skills/bq-envs"


async def _imported(org: str) -> None:
    repo = FakeRepository()
    repo.commit(
        {
            "bq-envs/SKILL.md": skill_md(
                "bq-envs", "BigQuery environments", "Run scripts/bq-envs."
            ),
            "bq-envs/scripts/bq-envs": "#!/bin/sh\necho bq",
            "bq-envs/reference.md": "# Datasets",
        },
        executable=("bq-envs/scripts/bq-envs",),
    )
    state = SimpleNamespace(db_manager=None, source_access=FakeSourceAccess(repo))
    source = ExternalSource(
        id=f"src_{org}", org_id=org, name="Skills", repository=repo.repository, ref="main"
    )
    await external_source_store(None).save_source(source)
    await synchronise(state, source, force=True)
    stored = await external_source_store(None).get_source(org, source.id)
    assert stored is not None
    await import_entries(state, stored, ["bq-envs"], Owner("org"), merge=[], actor_user_id="u1")


def _tool_results(request: Any) -> list[str]:
    return [m.content or "" for m in request.messages if m.role == "tool"]


async def test_loading_the_skill_puts_its_files_in_the_sandbox_and_says_where() -> None:
    org = f"files_{uuid.uuid4().hex[:8]}"
    await _imported(org)
    driver = running(FakeSandboxDriver(), "s1", "session_cockpit_db575e2c", "session_org_qa")

    outcome = await run_turn(
        org,
        driver=driver,
        script=[("execute_skill", {"skill_name": "bq-envs", "arguments": {}})],
    )

    written = driver.file_snapshot(f"session_{org}")
    assert any(path.endswith(".majordome/skills/bq-envs/scripts/bq-envs") for path in written)
    assert any(path.endswith(".majordome/skills/bq-envs/reference.md") for path in written)
    assert any(
        "chmod +x" in command and "scripts/bq-envs" in command for _, command in driver.exec_calls
    )
    results = [r for request in outcome.model.requests for r in _tool_results(request)]
    result = next(r for r in results if "Run scripts/bq-envs." in r)
    assert "Run scripts/bq-envs." in result
    assert f"`{FOLDER}/`" in result and "scripts/bq-envs (executable)" in result


async def test_a_skill_keeps_its_files_once_its_source_is_disconnected() -> None:
    org = f"files_{uuid.uuid4().hex[:8]}"
    await _imported(org)
    assert await external_source_store(None).delete_source(org, f"src_{org}")
    driver = running(FakeSandboxDriver(), "s1", "session_cockpit_db575e2c", "session_org_qa")

    await run_turn(
        org,
        driver=driver,
        script=[("execute_skill", {"skill_name": "bq-envs", "arguments": {}})],
    )

    written = driver.file_snapshot(f"session_{org}")
    assert any(path.endswith("skills/bq-envs/scripts/bq-envs") for path in written)
    assert any("chmod +x" in c and "scripts/bq-envs" in c for _, c in driver.exec_calls)


async def test_an_unchanged_skill_with_files_stays_in_effect_at_the_next_turn() -> None:
    org = f"files_{uuid.uuid4().hex[:8]}"
    await _imported(org)
    shared: dict[str, Any] = {
        "store": InMemorySessionStore(),
        "transcript_store": InMemoryTranscriptStore(),
        "compaction_store": InMemoryCompactionStore(),
    }
    await run_turn(
        org, script=[("execute_skill", {"skill_name": "bq-envs", "arguments": {}})], **shared
    )

    again = await run_turn(org, prompt="Carry on.", **shared)

    note = "\n".join(m.content or "" for m in again.model.requests[0].messages)
    assert "changed since" not in note and "out of date" not in note


def test_the_note_names_a_bounded_number_of_files() -> None:
    many = [LinkedFile(f"refs/{i}.md", "x") for i in range(MAX_LISTED_FILES + 5)]

    note = files_note("big", many)

    assert note.count("refs/") == MAX_LISTED_FILES
    assert "and 5 more" in note
    assert files_note("none", []) == ""


async def test_a_path_leaving_the_skill_folder_is_not_written() -> None:
    driver = running(FakeSandboxDriver(), "s1", "session_cockpit_db575e2c", "session_org_qa")

    await put_in_sandbox(
        driver, "s1", "evil", [LinkedFile("../../etc/profile", "x"), LinkedFile("ok.md", "y")]
    )

    written = driver.file_snapshot("s1")
    assert not any("etc/profile" in path for path in written)
    assert any(path.endswith(".majordome/skills/evil/ok.md") for path in written)


# -- a skill written in the cockpit ------------------------------------------------------------

COCKPIT_BODY = "# Refunds\n\nRead references/refund-policy.md before answering."
COCKPIT_FOLDER = "/workspace/.majordome/skills/refunds"
COCKPIT_FILES = [LinkedFile("references/refund-policy.md", "Refunds within 30 days.")]


@pytest.fixture
def cockpit() -> Any:
    """An organization skill written here, carrying one reference file."""
    org = f"cockpit_{uuid.uuid4().hex[:8]}"
    _memory_skills[org] = {
        "skill-refunds": {
            "name": "refunds",
            "scope": "org",
            "is_active": True,
            "runtime": "text",
            "code": "",
            "body": COCKPIT_BODY,
        }
    }
    _memory_skill_files[org] = {"skill-refunds": list(COCKPIT_FILES)}
    yield org
    _memory_skills.pop(org, None)
    _memory_skill_files.pop(org, None)


def test_a_path_leaving_the_folder_the_root_document_and_a_duplicate_are_refused() -> None:
    for files, message in (
        ([LinkedFile("../secrets.md", "x")], "leaves the skill's folder"),
        ([LinkedFile("/etc/passwd", "x")], "leaves the skill's folder"),
        ([LinkedFile("   ", "x")], "needs a path"),
        ([LinkedFile("SKILL.md", "x")], "holds the skill's instructions"),
        ([LinkedFile("notes.md", "a"), LinkedFile("./notes.md", "b")], "is twice"),
        ([LinkedFile("bad\x01name.md", "x")], "control characters"),
    ):
        with pytest.raises(SkillFileError, match=message):
            validate_files(files)


def test_a_path_in_a_subfolder_is_kept_relative() -> None:
    kept = validate_files([LinkedFile("./scripts/run.sh", "#!/bin/sh\necho hi")])

    assert kept == [LinkedFile("scripts/run.sh", "#!/bin/sh\necho hi")]


def test_the_size_the_count_and_the_total_are_refused() -> None:
    with pytest.raises(SkillFileError, match="a file carries at most"):
        validate_files([LinkedFile("big.md", "x" * (MAX_FILE_BYTES + 1))])
    with pytest.raises(SkillFileError, match=f"at most {MAX_FILES} files"):
        validate_files([LinkedFile(f"refs/{i}.md", "x") for i in range(MAX_FILES + 1)])
    heavy = "x" * 200_000
    with pytest.raises(SkillFileError, match="at most 5,000,000 bytes"):
        validate_files([LinkedFile(f"refs/{i}.md", heavy) for i in range(26)])


def test_content_that_is_not_text_is_refused() -> None:
    with pytest.raises(SkillFileError, match="only UTF-8 text files are accepted"):
        validate_files([LinkedFile("archive.bin", "\udcff")])
    with pytest.raises(SkillFileError, match="only UTF-8 text files are accepted"):
        validate_files([LinkedFile("archive.bin", "PK\x03\x04\x00")])


def test_the_note_changes_with_the_text_the_path_or_the_flag_of_a_file() -> None:
    original = files_note("refunds", [LinkedFile("a.md", "first")])

    assert files_note("refunds", [LinkedFile("a.md", "first")]) == original
    assert files_note("refunds", [LinkedFile("a.md", "second")]) != original
    assert files_note("refunds", [LinkedFile("b.md", "first")]) != original
    assert files_note("refunds", [LinkedFile("a.md", "first", executable=True)]) != original
    assert "(files " in original


async def test_saving_files_replaces_the_set_and_deleting_the_skill_removes_them() -> None:
    org = f"cockpit_{uuid.uuid4().hex[:8]}"

    await save_files(
        None, org, "skill-1", validate_files([LinkedFile("a.md", "1"), LinkedFile("b.md", "2")])
    )
    assert await files_of(None, org, "skill-1") == [
        LinkedFile("a.md", "1"),
        LinkedFile("b.md", "2"),
    ]

    await save_files(None, org, "skill-1", validate_files([LinkedFile("a.md", "1")]))
    assert await files_of(None, org, "skill-1") == [LinkedFile("a.md", "1")]

    await delete_files_of(None, org, "skill-1")
    assert await files_of(None, org, "skill-1") == []
    _memory_skill_files.pop(org, None)


async def test_a_reload_leaves_no_file_the_skill_no_longer_carries(cockpit: str) -> None:
    driver = running(FakeSandboxDriver(), "s1", "session_cockpit_db575e2c", "session_org_qa")

    await put_in_sandbox(driver, "s1", "refunds", COCKPIT_FILES)
    await put_in_sandbox(driver, "s1", "refunds", [LinkedFile("other.md", "kept")])

    written = driver.file_snapshot("s1")
    assert any(path.endswith(".majordome/skills/refunds/other.md") for path in written)
    assert not any(path.endswith("refund-policy.md") for path in written)


async def test_loading_a_skill_written_here_puts_its_files_in_the_sandbox(cockpit: str) -> None:
    driver = running(FakeSandboxDriver(), "s1", "session_cockpit_db575e2c", "session_org_qa")

    outcome = await run_turn(
        cockpit,
        driver=driver,
        script=[("execute_skill", {"skill_name": "refunds", "arguments": {}})],
    )

    written = driver.file_snapshot(f"session_{cockpit}")
    assert written[".majordome/skills/refunds/references/refund-policy.md"] == (
        "Refunds within 30 days."
    )
    results = [r for request in outcome.model.requests for r in _tool_results(request)]
    result = next(r for r in results if "Read references/refund-policy.md" in r)
    assert f"`{COCKPIT_FOLDER}/`" in result
    assert "references/refund-policy.md" in result


async def test_a_skill_written_here_with_unchanged_files_stays_in_effect(cockpit: str) -> None:
    shared: dict[str, Any] = {
        "store": InMemorySessionStore(),
        "transcript_store": InMemoryTranscriptStore(),
        "compaction_store": InMemoryCompactionStore(),
    }
    await run_turn(
        cockpit, script=[("execute_skill", {"skill_name": "refunds", "arguments": {}})], **shared
    )

    again = await run_turn(cockpit, prompt="Carry on.", **shared)

    note = "\n".join(m.content or "" for m in again.model.requests[0].messages)
    assert "changed since" not in note and "out of date" not in note


async def test_a_skill_named_like_a_path_cannot_wipe_the_workspace(cockpit: str) -> None:
    # A title is free text: loading a skill wipes its folder first, and that folder must stay
    # under the skills root whatever the title says.
    _memory_skills[cockpit]["skill-refunds"]["name"] = "../../repo"
    driver = running(FakeSandboxDriver(), f"session_{cockpit}")
    await driver.write_file(f"session_{cockpit}", "/workspace/repo/keep.txt", "the person's work")

    outcome = await run_turn(
        cockpit,
        driver=driver,
        script=[("execute_skill", {"skill_name": "../../repo", "arguments": {}})],
    )

    written = driver.file_snapshot(f"session_{cockpit}")
    assert written["repo/keep.txt"] == "the person's work"
    assert (
        written[".majordome/skills/repo/references/refund-policy.md"] == "Refunds within 30 days."
    )
    results = [r for request in outcome.model.requests for r in _tool_results(request)]
    assert any("`/workspace/.majordome/skills/repo/`" in r for r in results)


async def test_a_long_skill_says_where_its_files_are_and_how_to_read_the_rest(
    cockpit: str,
) -> None:
    _memory_skills[cockpit]["skill-refunds"]["body"] = COCKPIT_BODY + "\n" + "x" * MAX_SKILL_CHARS

    outcome = await run_turn(
        cockpit,
        driver=FakeSandboxDriver(),
        script=[("execute_skill", {"skill_name": "refunds", "arguments": {}})],
    )

    results = [r for request in outcome.model.requests for r in _tool_results(request)]
    block = next(r for r in results if r.startswith('<skill name="refunds">'))
    assert f"`{COCKPIT_FOLDER}/`" in block, "the note survives the cut"
    assert 'Call `execute_skill` for "refunds" again to read the rest.' in block
