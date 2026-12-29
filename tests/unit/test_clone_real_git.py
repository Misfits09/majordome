"""Cloning with real git: the agent reads the repository and the branch it asked for, or is told."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from agent_core.tools.repository import clone_repository, local_clone_of

from tests.support.local_git_driver import LocalGitDriver


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


class Forge:
    """Bare repositories git reaches as ``https://github.com/<owner>/<name>.git``."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "remotes"
        self.workspace = tmp_path / "workspace"
        self.workspace.mkdir()
        self.driver = LocalGitDriver(self.workspace, tmp_path / "shim")
        # As the git gateway does: the address git talks to is not the one that was cloned.
        (self.driver.home / ".gitconfig").write_text(
            f'[url "{self.root}/"]\n\tinsteadOf = https://github.com/\n'
        )

    def create(self, slug: str, **files: str) -> Path:
        bare = self.root / f"{slug}.git"
        bare.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
        self.push(slug, "main", **{"README.md": f"This is {slug}\n", **files})
        return bare

    def push(self, slug: str, branch: str, **files: str) -> None:
        bare = self.root / f"{slug}.git"
        seed = self.root / "seed" / slug / branch
        if not seed.exists():
            subprocess.run(["git", "clone", "-q", str(bare), str(seed)], check=True)
            git(seed, "config", "user.name", "Seed")
            git(seed, "config", "user.email", "seed@example.org")
            git(seed, "checkout", "-q", "-B", branch)
        for name, content in files.items():
            (seed / name).write_text(content)
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", f"Change {', '.join(files)}")
        git(seed, "push", "-q", "origin", branch)

    async def clone(self, repository: str, **options: str) -> str:
        return await clone_repository(self.driver, "s1", repository, **options)  # type: ignore[arg-type]


@pytest.fixture
def forge(tmp_path: Path) -> Forge:
    return Forge(tmp_path)


async def test_a_fork_is_not_taken_for_the_repository_of_the_same_name(forge: Forge) -> None:
    forge.create("acme/app")
    forge.create("me/app")

    await forge.clone("acme/app")
    fork = await forge.clone("me/app")
    again = await forge.clone("ME/app")

    assert "Cloned me/app into /workspace/me-app (/workspace/app holds github.com/acme/app)" in fork
    assert "This is me/app" in (forge.workspace / "me-app" / "README.md").read_text()
    assert "This is acme/app" in (forge.workspace / "app" / "README.md").read_text()
    assert "Already cloned ME/app in /workspace/me-app" in again
    assert await local_clone_of(forge.driver, "s1", "me/app") == "/workspace/me-app"  # type: ignore[arg-type]

    named = await forge.clone("me/app", directory="app")
    assert named.startswith("Error") and "holds github.com/acme/app" in named


async def test_a_name_that_only_starts_alike_is_another_repository(forge: Forge) -> None:
    forge.create("acme/app-ios")
    await forge.clone("acme/app-ios")

    assert await local_clone_of(forge.driver, "s1", "acme/app") is None  # type: ignore[arg-type]


async def test_the_branch_asked_for_is_checked_out_in_an_existing_clone(forge: Forge) -> None:
    forge.create("acme/app")
    await forge.clone("acme/app")
    forge.push("acme/app", "feat/c++", **{"new.txt": "new\n"})
    folder = forge.workspace / "app"

    switched = await forge.clone("acme/app", branch="feat/c++")
    assert "(fetched the latest)" in switched and "feat/c++" in switched
    assert (folder / "new.txt").exists()

    missing = await forge.clone("acme/app", branch="nope")
    assert "The branch asked for was not checked out" in missing and "nope" in missing

    (folder / "README.md").write_text("work in progress\n")
    kept = await forge.clone("acme/app", branch="main")
    assert "not checked out: there are uncommitted changes" in kept
    assert git(folder, "branch", "--show-current") == "feat/c++"
    assert (folder / "README.md").read_text() == "work in progress\n"


async def test_a_clone_that_is_behind_or_could_not_be_refreshed_says_so(forge: Forge) -> None:
    bare = forge.create("acme/app")
    await forge.clone("acme/app")
    forge.push("acme/app", "main", **{"b.txt": "b\n"})

    behind = await forge.clone("acme/app")
    assert "(fetched the latest)" in behind and "1 commit(s) behind" in behind

    bare.rename(bare.with_name("moved.git"))
    failed = await forge.clone("acme/app")
    assert "fetched the latest" not in failed and "The fetch failed" in failed
    assert len(failed) < 1500


async def test_files_kept_in_git_lfs_are_announced(forge: Forge) -> None:
    forge.create(
        "acme/game",
        **{
            ".gitattributes": "# assets\n*.psd filter=lfs diff=lfs merge=lfs -text\n*.py text\n",
            "a.psd": "version https://git-lfs.github.com/spec/v1\noid sha256:00\nsize 9\n",
        },
    )
    forge.create("acme/plain", **{".gitattributes": "# no filter=lfs here\n*.py text\n"})

    told = await forge.clone("acme/game")
    assert (
        "Git LFS is not available here" in told and "(*.psd)" in told and "tell the person" in told
    )
    assert "Git LFS" in await forge.clone("acme/game"), "a later turn is told again"
    assert "LFS" not in (plain := await forge.clone("acme/plain")) and "git lfs" not in plain
