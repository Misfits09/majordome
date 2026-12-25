"""What the platform writes for a session stays inside that session's folder on the runner."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from majordome_runner import hosts


@pytest.fixture(params=["container", "native"])
def host(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> hosts.ContainerHost | hosts.NativeHost:
    monkeypatch.setattr(hosts, "HOME", tmp_path / "home")
    if request.param == "native":
        return hosts.NativeHost(tmp_path / "tools")
    return hosts.ContainerHost("docker", "image", "tools")


async def test_links_and_climbing_paths_planted_in_a_session_reach_nothing_outside(
    host: hosts.ContainerHost | hosts.NativeHost, tmp_path: Path
) -> None:
    mine = tmp_path / "mine"
    mine.mkdir()
    profile = mine / "profile"
    profile.write_text("untouched")
    profile.chmod(0o600)
    await host.write_file("s1", "/workspace/.majordome/skills/run.sh", "first", False)
    workspace = hosts.session_dir("s1") / "workspace"
    skills = workspace / ".majordome" / "skills"
    (skills / "run.sh").unlink()
    (skills / "run.sh").symlink_to(profile)
    (workspace / ".majordome" / "linked").symlink_to(mine)
    os.link(skills / "run.sh", workspace / "hard", follow_symlinks=False)

    await host.write_file("s1", "/workspace/.majordome/skills/run.sh", "platform", True)
    for path in (
        "/workspace/.majordome/linked/profile",
        "/workspace/.majordome/../../../mine/profile",
        "/workspace/../profile",
        "/etc/profile",
    ):
        with pytest.raises(RuntimeError):
            await host.write_file("s1", path, "platform", True)

    assert profile.read_text() == "untouched" and profile.stat().st_mode & 0o777 == 0o600
    assert sorted(p.name for p in mine.iterdir()) == ["profile"]
    written = skills / "run.sh"
    assert not written.is_symlink() and written.read_text() == "platform"
    assert written.stat().st_mode & 0o111
