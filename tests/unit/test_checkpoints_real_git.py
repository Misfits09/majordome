"""Checkpoints on real git: what is saved, what a restore brings back, and what it leaves alone."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from agent_core.tools import git_tools

from specifications.interfaces.agent import TurnMark
from tests.support.local_git_driver import LocalGitDriver

REPO = "/workspace/repo"


class Repo:
    def __init__(self, tmp_path: Path) -> None:
        self.path = tmp_path / "workspace" / "repo"
        self.path.mkdir(parents=True)
        self.driver = LocalGitDriver(tmp_path / "workspace", tmp_path / "shims")
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Dev")
        self.git("config", "user.email", "dev@example.com")

    def git(self, *args: str) -> str:
        done = subprocess.run(
            ["git", *args], cwd=self.path, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    def write(self, **files: str) -> None:
        for name, content in files.items():
            (self.path / name).write_text(content)

    def files(self) -> dict[str, str]:
        return {p.name: p.read_text() for p in self.path.iterdir() if p.is_file()}

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    async def checkpoint(self, label: str = "turn", turn: TurnMark | None = None) -> str:
        said = await git_tools.git_checkpoint(self.driver, "s", label, REPO, turn)  # type: ignore[arg-type]
        assert said.startswith("Checkpoint '"), said
        return said.split("'")[1]

    async def names(self) -> list[str]:
        found = await git_tools.list_checkpoints(self.driver, "s", REPO)  # type: ignore[arg-type]
        return [c.name for c in found]

    async def restore(self, reference: str, mode: git_tools.RestoreMode) -> tuple[bool, str]:
        return await git_tools.restore_checkpoint(self.driver, "s", reference, REPO, mode)  # type: ignore[arg-type]


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    made = Repo(tmp_path)
    made.write(kept="base\n")
    made.commit("base")
    return made


async def test_past_the_limit_the_newest_checkpoints_stay_distinct(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(git_tools, "MAX_CHECKPOINTS", 4)
    for turn in range(1, 13):
        repo.write(work=f"turn {turn}\n")
        await repo.checkpoint(turn=TurnMark(turn))

    kept = await git_tools.list_checkpoints(repo.driver, "s", REPO)  # type: ignore[arg-type]
    assert [c.name for c in kept] == [f"majordome-checkpoint-{n}-turn" for n in (12, 11, 10, 9)]
    assert [c.turn for c in kept] == [TurnMark(n) for n in (12, 11, 10, 9)]
    assert [repo.git("show", f"{c.name}:work") for c in kept] == [
        f"turn {n}" for n in (12, 11, 10, 9)
    ]


async def test_checkpoints_taken_at_once_never_replace_each_other(repo: Repo) -> None:
    await asyncio.gather(*(repo.checkpoint() for _ in range(6)))
    assert len(await repo.names()) == 6


async def test_a_hard_revert_goes_back_to_the_commit_and_leaves_earlier_work_uncommitted(
    repo: Repo,
) -> None:
    before = repo.git("rev-parse", "HEAD")
    repo.write(kept="edited\n", draft="mine\n")
    repo.git("add", "kept")
    staged = repo.git("status", "--porcelain")
    saved = await repo.checkpoint()
    assert repo.git("status", "--porcelain") == staged, "taking one touches nothing"
    repo.write(kept="later\n", extra="later\n")
    later = repo.commit("later work")
    repo.write(unsaved="never committed\n")

    said = await git_tools.git_revert(repo.driver, "s", saved, "hard", REPO)  # type: ignore[arg-type]

    assert repo.git("rev-parse", "HEAD") == before, "never the platform's own commit"
    assert repo.git("branch", "--show-current") == "main"
    assert repo.files() == {"kept": "edited\n", "draft": "mine\n"}
    assert repo.git("status", "--porcelain").splitlines() == ["M kept", "?? draft"]
    # What the revert removed is one restore away.
    undo = (await repo.names())[0]
    assert undo in said
    assert repo.git("rev-parse", f"{undo}^") == later
    await repo.restore(undo, "hard")
    assert repo.git("rev-parse", "HEAD") == later
    assert repo.files()["unsaved"] == "never committed\n"


async def test_a_hard_revert_to_an_ordinary_commit_resets_the_branch_to_it(repo: Repo) -> None:
    first = repo.git("rev-parse", "HEAD")
    repo.write(kept="second\n")
    repo.commit("second")
    repo.write(kept="dirty\n", new="untracked\n")

    await git_tools.git_revert(repo.driver, "s", first, "hard", REPO)  # type: ignore[arg-type]

    assert repo.git("rev-parse", "HEAD") == first
    assert repo.files() == {"kept": "base\n", "new": "untracked\n"}
    assert repo.git("show", f"{(await repo.names())[0]}:kept") == "dirty"


async def test_restoring_files_keeps_new_ones_and_stages_nothing(repo: Repo) -> None:
    repo.write(kept="edited\n", draft="mine\n")
    saved = await repo.checkpoint()
    repo.write(kept="later\n", extra="later\n")
    repo.git("add", "-A")
    (repo.path / "draft").unlink()

    assert (await repo.restore(saved, "files"))[0]

    assert repo.files() == {"kept": "edited\n", "draft": "mine\n", "extra": "later\n"}
    assert repo.git("diff", "--cached", "--name-only") == ""


async def test_an_exact_restore_saves_even_the_ignored_file_it_overwrites(repo: Repo) -> None:
    repo.write(notes="old notes\n")
    saved = await repo.checkpoint()
    repo.write(**{".gitignore": "notes\ncache\n", "notes": "new notes\n", "cache": "local\n"})
    (repo.path / "deep dir").mkdir()
    (repo.path / "deep dir" / "é.txt").write_text("later\n")

    restored, undo = await repo.restore(saved, "exact")

    assert restored, undo
    assert repo.files() == {"kept": "base\n", "notes": "old notes\n", "cache": "local\n"}
    assert not (repo.path / "deep dir").exists()
    assert repo.git("show", f"{undo}:notes") == "new notes"
    assert (await repo.restore(undo, "exact"))[0]
    assert repo.files()["notes"] == "new notes\n"
    assert (repo.path / "deep dir" / "é.txt").read_text() == "later\n"


@pytest.mark.parametrize("mode", ["files", "exact", "hard"])
@pytest.mark.parametrize("now_a_file", [True, False])
async def test_a_restore_saves_the_ignored_file_or_folder_in_the_place_of_the_other(
    repo: Repo, now_a_file: bool, mode: git_tools.RestoreMode
) -> None:
    data = repo.path / "data"
    folder, file = {"data/f": "old\n", "data/sub/g": "old\n"}, {"data": "old\n"}

    def lay(files: dict[str, str]) -> None:
        for name, content in files.items():
            (repo.path / name).parent.mkdir(parents=True, exist_ok=True)
            (repo.path / name).write_text(content)

    lay(folder if now_a_file else file)
    saved = await repo.checkpoint()
    shutil.rmtree(data) if now_a_file else data.unlink()
    repo.write(**{".gitignore": "data\n"})
    now = {n: "invented-secret\n" for n in (file if now_a_file else {"data/f": "", "data/x/y": ""})}
    lay(now)

    restored, undo = await repo.restore(saved, mode)

    if restored:
        for name, content in (folder if now_a_file else file).items():
            assert (repo.path / name).read_text() == content
        for name in now:
            assert repo.git("show", f"{undo}:{name}") == "invented-secret"
        assert (await repo.restore(undo, "exact"))[0]
    for name, content in now.items():
        assert (repo.path / name).read_text() == content
    assert restored, undo


async def test_the_oldest_checkpoint_is_restored_though_saving_prunes_it(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(git_tools, "MAX_CHECKPOINTS", 2)
    repo.write(work="first\n")
    oldest = await repo.checkpoint()
    repo.write(work="second\n")
    await repo.checkpoint()

    assert (await repo.restore(oldest, "exact"))[0]
    assert repo.files()["work"] == "first\n"
    assert oldest not in await repo.names()


async def test_nothing_changes_when_the_current_state_cannot_be_saved(repo: Repo) -> None:
    saved = await repo.checkpoint()
    repo.write(kept="later\n", extra="later\n")
    objects = repo.path / ".git" / "objects"
    objects.chmod(0o500)
    for folder in objects.iterdir():
        folder.chmod(0o500)
    try:
        restored, why = await repo.restore(saved, "exact")
    finally:
        objects.chmod(0o700)
        for folder in objects.iterdir():
            folder.chmod(0o700)

    assert not restored and why
    assert repo.files() == {"kept": "later\n", "extra": "later\n"}


async def test_a_repository_without_a_commit_can_be_saved_and_restored(tmp_path: Path) -> None:
    fresh = Repo(tmp_path)
    fresh.write(a="one\n")
    saved = await fresh.checkpoint()
    fresh.write(a="two\n", b="later\n")
    fresh.commit("first commit")

    assert (await fresh.restore(saved, "hard"))[0]

    assert fresh.files() == {"a": "one\n"}
    assert fresh.git("status", "--porcelain") == "?? a"
    assert fresh.git("rev-list", "--all", "--grep=first commit", "--count") == "1", "still saved"


async def test_a_restore_that_fails_half_way_names_the_state_saved_before_it(repo: Repo) -> None:
    (repo.path / "d").mkdir()
    (repo.path / "d" / "x").write_text("old\n")
    saved = await repo.checkpoint()
    repo.write(kept="later\n", new="later\n")
    (repo.path / "d" / "x").write_text("later\n")
    (repo.path / "d").chmod(0o500)
    try:
        restored, why = await repo.restore(saved, "exact")
    finally:
        (repo.path / "d").chmod(0o700)

    assert not restored and repo.files() != {"kept": "later\n", "new": "later\n"}
    undo = (await repo.names())[0]
    assert undo != saved and undo in why and "may have been changed" in why, why
    assert repo.git("show", f"{undo}:new") == "later"


async def test_restoring_files_during_a_conflicted_merge_keeps_the_merge(repo: Repo) -> None:
    repo.git("checkout", "-q", "-b", "other")
    repo.write(kept="theirs\n")
    other = repo.commit("theirs")
    repo.git("checkout", "-q", "main")
    repo.write(kept="ours\n")
    repo.commit("ours")
    saved = await repo.checkpoint()
    with pytest.raises(subprocess.CalledProcessError):
        repo.git("merge", "-q", "other")

    assert (await repo.restore(saved, "files"))[0]

    assert repo.git("rev-parse", "MERGE_HEAD") == other
    repo.git("add", "-A")
    repo.git("commit", "-qm", "merged")
    assert repo.git("rev-parse", "HEAD^2") == other


async def test_an_exact_restore_keeps_a_file_that_was_ignored_when_the_snapshot_was_taken(
    repo: Repo,
) -> None:
    repo.write(**{".gitignore": ".env\ndeps/\n", ".env": "TOKEN=not-a-real-token\n"})
    (repo.path / "deps").mkdir()
    (repo.path / "deps" / "lib").write_text("installed\n")
    saved = await repo.checkpoint()
    repo.write(**{".gitignore": "", "since": "new\n"})

    assert (await repo.restore(saved, "exact"))[0]

    assert repo.files() == {
        "kept": "base\n",
        ".gitignore": ".env\ndeps/\n",
        ".env": "TOKEN=not-a-real-token\n",
    }
    assert (repo.path / "deps" / "lib").read_text() == "installed\n"


async def test_a_checkpoint_reads_only_the_files_that_changed(repo: Repo) -> None:
    """A large repository is not read again for every turn, and nothing that changed is missed."""
    read = repo.path.parent / "read"
    repo.git("config", "filter.seen.clean", f"echo %f >> '{read}'; cat")
    repo.write(**{f"f{n}": f"{n}\n" for n in range(50)})
    repo.write(**{".gitattributes": "f* filter=seen\n", "frozen": "as committed\n"})
    repo.commit("many files")
    long_ago = time.time() - 100
    for file in repo.path.glob("f*"):
        os.utime(file, (long_ago, long_ago))
    repo.git("status")  # records the files' dates, as a clone does
    read.unlink()
    repo.write(kept="made\n", f7="x\n", new="untracked\n")  # f7 keeps its size

    tag = await repo.checkpoint()

    assert sorted(set(read.read_text().split())) == ["f7"]
    saved = {name: repo.git("show", f"{tag}:{name}") for name in ("kept", "f7", "new", "f8")}
    assert saved == {"kept": "made", "f7": "x", "new": "untracked", "f8": "8"}

    # Where git was told to assume a file is unchanged, the checkpoint still saves its change.
    repo.git("update-index", "--assume-unchanged", "frozen")
    repo.write(frozen="edited\n")
    assert repo.git("show", f"{await repo.checkpoint()}:frozen") == "edited"
    assert repo.git("ls-files", "-v", "frozen") == "h frozen", "the person's own index is left"


async def test_a_checkpoint_holds_the_files_and_leaves_the_persons_index(repo: Repo) -> None:
    repo.write(kept="staged\n")
    repo.git("add", "kept")
    repo.write(kept="edited after\n", other="not staged\n")
    before = repo.git("status", "--porcelain")

    tag = await repo.checkpoint()

    assert repo.git("show", f"{tag}:kept") == "edited after"
    assert repo.git("show", f"{tag}:other") == "not staged"
    assert repo.git("status", "--porcelain") == before


async def test_a_checkpoint_of_a_conflicted_merge_holds_the_files_as_they_are(repo: Repo) -> None:
    repo.git("checkout", "-q", "-b", "side")
    repo.write(kept="theirs\n")
    repo.commit("theirs")
    repo.git("checkout", "-q", "main")
    repo.write(kept="ours\n")
    repo.commit("ours")
    with pytest.raises(subprocess.CalledProcessError):
        repo.git("merge", "side")

    tag = await repo.checkpoint()

    assert "<<<<<<<" in repo.git("show", f"{tag}:kept")
    assert repo.git("status", "--porcelain") == "UU kept"
