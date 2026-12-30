"""Workspace browser: confined, size-limited file access for the session's person."""

from __future__ import annotations

import asyncio
import base64
import pathlib

import pytest
from api.main import app
from api.routers.workspace import MAX_FILE_BYTES, confine
from fastapi import HTTPException
from fastapi.testclient import TestClient
from httpx import Response
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.sandbox import ExecResult, WorkspaceSpec
from tests.support.local_git_driver import LocalShellDriver

OWNER = {"X-Tenant-Org-Id": "test_org", "X-Tenant-User-Id": "ws_owner", "X-User-Role": "developer"}
VIEWER = {**OWNER, "X-Tenant-User-Id": "ws_viewer", "X-User-Role": "readonly"}
OUTSIDER = {**OWNER, "X-Tenant-User-Id": "ws_outsider"}


@pytest.mark.parametrize(
    "raw, expected",
    [
        (".", "/workspace"),
        ("", "/workspace"),
        ("src/app.py", "/workspace/src/app.py"),
        ("/workspace/src", "/workspace/src"),
        ("src/../README.md", "/workspace/README.md"),
    ],
)
def test_paths_resolve_inside_the_workspace(raw: str, expected: str) -> None:
    assert confine(raw) == expected


@pytest.mark.parametrize(
    "raw", ["..", "../etc/passwd", "/etc/passwd", "/workspace/../etc", "src/../../x"]
)
def test_paths_that_leave_the_workspace_are_refused(raw: str) -> None:
    with pytest.raises(HTTPException) as err:
        confine(raw)
    assert err.value.status_code == 400


@pytest.fixture
def session_id(client: TestClient) -> str:
    return str(
        client.post("/v1/sessions", json={"title": "ws", "is_shared": True}, headers=OWNER).json()[
            "session_id"
        ]
    )


@pytest.fixture
def driver(session_id: str) -> FakeSandboxDriver:
    fake = FakeSandboxDriver(
        seed_files={
            "README.md": "# Hello\n",
            "src/app.py": "print('hi')\n",
            "src/util/helpers.py": "x = 1\n",
            ".git/config": "[core]\n",
            "assets/logo.svg": "<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
            "bin/blob": "abc\x00def",
            "big.txt": "x" * (MAX_FILE_BYTES + 1),
        }
    )

    async def start() -> None:
        await fake.ensure_workspace(
            WorkspaceSpec(
                session_id=session_id, tenant_org_id="o", tenant_user_id="u", container_image="i"
            )
        )
        await fake.start_sandbox(session_id)

    asyncio.run(start())
    app.state.sandbox_driver = fake
    return fake


def test_a_directory_lists_folders_first_and_hides_git(
    client: TestClient, session_id: str, driver: FakeSandboxDriver
) -> None:
    root = client.get(f"/v1/sessions/{session_id}/workspace/tree", headers=OWNER).json()
    assert root["path"] == "/workspace"
    assert [(e["name"], e["is_dir"]) for e in root["entries"]] == [
        ("assets", True),
        ("bin", True),
        ("src", True),
        ("big.txt", False),
        ("README.md", False),
    ]
    inside = client.get(
        f"/v1/sessions/{session_id}/workspace/tree", params={"path": "src"}, headers=OWNER
    ).json()
    assert [(e["name"], e["is_dir"]) for e in inside["entries"]] == [
        ("util", True),
        ("app.py", False),
    ]


def test_a_file_is_read_and_unsafe_files_are_not(
    client: TestClient, session_id: str, driver: FakeSandboxDriver
) -> None:
    url = f"/v1/sessions/{session_id}/workspace/file"
    ok = client.get(url, params={"path": "src/app.py"}, headers=OWNER)
    assert ok.status_code == 200 and ok.json()["content"] == "print('hi')\n"

    assert client.get(url, params={"path": "bin/blob"}, headers=OWNER).status_code == 415
    assert client.get(url, params={"path": "big.txt"}, headers=OWNER).status_code == 413
    assert client.get(url, params={"path": "src"}, headers=OWNER).status_code == 400
    assert client.get(url, params={"path": "missing.txt"}, headers=OWNER).status_code == 404
    assert client.get(url, params={"path": "../etc/passwd"}, headers=OWNER).status_code == 400


def test_a_file_that_its_folder_listing_stopped_before_still_opens(
    client: TestClient,
    session_id: str,
    driver: FakeSandboxDriver,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    complete = driver.list_files

    async def capped(session: str, directory: str = "/workspace", max_depth: int = 3) -> list:
        return (await complete(session, directory, max_depth))[:1]

    monkeypatch.setattr(driver, "list_files", capped)
    for path in ("src/app.py", "README.md"):
        opened = client.get(
            f"/v1/sessions/{session_id}/workspace/file", params={"path": path}, headers=OWNER
        )
        assert opened.status_code == 200, (path, opened.text)


def test_a_file_can_be_saved_by_someone_with_write_access(
    client: TestClient, session_id: str, driver: FakeSandboxDriver
) -> None:
    url = f"/v1/sessions/{session_id}/workspace/file"
    saved = client.put(
        url, json={"path": "src/app.py", "content": "print('edited')\n"}, headers=OWNER
    )
    assert saved.status_code == 200
    assert driver._files[session_id]["src/app.py"] == "print('edited')\n"

    assert client.put(url, json={"path": "../x", "content": "no"}, headers=OWNER).status_code == 400
    too_big = "x" * (MAX_FILE_BYTES + 1)
    assert (
        client.put(url, json={"path": "a.txt", "content": too_big}, headers=OWNER).status_code
        == 413
    )


def test_a_read_only_member_may_browse_but_not_save(
    client: TestClient, session_id: str, driver: FakeSandboxDriver
) -> None:
    assert (
        client.get(f"/v1/sessions/{session_id}/workspace/tree", headers=VIEWER).status_code == 200
    )
    put = client.put(
        f"/v1/sessions/{session_id}/workspace/file",
        json={"path": "README.md", "content": "defaced"},
        headers=VIEWER,
    )
    assert put.status_code == 403
    assert driver._files[session_id]["README.md"] == "# Hello\n"


def test_a_private_session_is_invisible_to_other_members(client: TestClient) -> None:
    private = client.post("/v1/sessions", json={"title": "mine"}, headers=OWNER).json()[
        "session_id"
    ]
    assert client.get(f"/v1/sessions/{private}/workspace/tree", headers=OUTSIDER).status_code == 403


def test_without_a_running_sandbox_the_answer_is_a_clear_conflict(
    client: TestClient, session_id: str
) -> None:
    app.state.sandbox_driver = FakeSandboxDriver()
    response = client.get(f"/v1/sessions/{session_id}/workspace/tree", headers=OWNER)
    assert response.status_code == 409
    assert "send a message" in response.json()["detail"]


def test_images_are_served_raw_but_sandboxed_and_nothing_else_is(
    client: TestClient, session_id: str, driver: FakeSandboxDriver
) -> None:
    url = f"/v1/sessions/{session_id}/workspace/raw"
    svg = client.get(url, params={"path": "assets/logo.svg"}, headers=OWNER)
    assert svg.status_code == 200 and svg.headers["content-type"] == "image/svg+xml"
    assert svg.headers["content-security-policy"] == "sandbox", "an SVG can carry script"
    assert svg.headers["x-content-type-options"] == "nosniff"

    assert client.get(url, params={"path": "src/app.py"}, headers=OWNER).status_code == 415
    assert client.get(url, params={"path": "assets/missing.svg"}, headers=OWNER).status_code == 404
    assert client.get(url, params={"path": "../etc/x.png"}, headers=OWNER).status_code == 400


def test_the_editor_never_opens_a_file_it_would_save_back_damaged(
    client: TestClient, session_id: str, driver: FakeSandboxDriver
) -> None:
    content = "name = café\n".encode("latin-1")
    listed = "src/latin1.properties"
    driver._files[session_id][listed] = "x" * len(content)
    # The driver's text reader would hand back a replacement character for the é.
    answer = f"{len(content)}\n{base64.b64encode(content).decode()}"
    driver.script_command(f"p=/workspace/{listed}; [ -d ", ExecResult(0, answer, "", 1))

    refused = client.get(
        f"/v1/sessions/{session_id}/workspace/file", params={"path": listed}, headers=OWNER
    )

    assert refused.status_code == 415 and "UTF-8" in refused.json()["detail"]


@pytest.fixture
def workspace(session_id: str, tmp_path: pathlib.Path) -> pathlib.Path:
    """The files of a sandbox on a real shell, with its user's home beside the workspace."""
    root = tmp_path / "ws"
    home = tmp_path / "home"
    (root / "docs").mkdir(parents=True)
    home.mkdir()
    (root / "docs" / "AGENTS.md").write_text("old\n")
    (root / "docs" / "logo.png").write_bytes(b"\x89PNG")
    (home / "private.txt").write_text("private\n")
    (home / "private.png").write_text("private\n")
    app.state.sandbox_driver = LocalShellDriver(root, tmp_path / "shim")
    return root


def test_the_editor_follows_a_link_inside_the_workspace(
    client: TestClient, session_id: str, workspace: pathlib.Path
) -> None:
    (workspace / "CLAUDE.md").symlink_to("docs/AGENTS.md")
    (workspace / "logo.png").symlink_to("docs/logo.png")
    (workspace / "nowhere.md").symlink_to("docs/missing.md")
    (workspace / "large.md").symlink_to("docs/large.md")
    (workspace / "docs" / "large.md").write_text("x" * (MAX_FILE_BYTES + 1))
    base = f"/v1/sessions/{session_id}/workspace"

    def read(route: str, path: str) -> Response:
        return client.get(f"{base}/{route}", params={"path": path}, headers=OWNER)

    assert read("file", "CLAUDE.md").json()["content"] == "old\n"
    assert read("raw", "logo.png").content == b"\x89PNG"
    assert read("file", "nowhere.md").status_code == 404
    assert read("file", "large.md").status_code == 413

    saved = client.put(
        f"{base}/file", json={"path": "CLAUDE.md", "content": "new\n"}, headers=OWNER
    )
    assert saved.status_code == 200, saved.text
    assert (workspace / "CLAUDE.md").is_symlink()
    assert (workspace / "docs" / "AGENTS.md").read_text() == "new\n"

    created = client.put(
        f"{base}/file", json={"path": "new/deep/a.md", "content": "a\n"}, headers=OWNER
    )
    assert created.status_code == 200, created.text


def test_no_link_leads_a_person_out_of_the_workspace(
    client: TestClient, session_id: str, workspace: pathlib.Path
) -> None:
    """What the sandbox user can read outside the project (its home, the environment of its
    processes) is not shown to someone who may only view the session."""
    home = workspace.parent / "home"
    (workspace / "note.txt").symlink_to(home / "private.txt")
    (workspace / "shot.png").symlink_to(home / "private.png")
    (workspace / "home").symlink_to(home)
    (workspace / "end\n").symlink_to(home)
    base = f"/v1/sessions/{session_id}/workspace"

    for route, path in (
        ("file", "note.txt"),
        ("file", "home/private.txt"),
        ("raw", "shot.png"),
        ("raw", "home/private.png"),
        ("tree", "home"),
        ("tree", "home/sub"),
    ):
        answer = client.get(f"{base}/{route}", params={"path": path}, headers=VIEWER)
        assert answer.status_code == 404, (route, path, answer.text)
        assert "private\n" not in answer.text

    for path in ("note.txt", "home/new.txt", "end\n/new.txt"):
        saved = client.put(f"{base}/file", json={"path": path, "content": "x"}, headers=OWNER)
        assert saved.status_code == 404, (path, saved.text)
    assert (home / "private.txt").read_text() == "private\n"
    assert not (home / "new.txt").exists()


def test_a_save_never_replaces_what_changed_since_the_file_was_read(
    client: TestClient, session_id: str, driver: FakeSandboxDriver
) -> None:
    url = f"/v1/sessions/{session_id}/workspace/file"

    def read() -> dict[str, str]:
        return dict(client.get(url, params={"path": "src/app.py"}, headers=OWNER).json())

    def save(content: str, version: str | None) -> Response:
        body = {"path": "src/app.py", "content": content, "base_version": version}
        return client.put(url, json=body, headers=OWNER)

    opened = read()
    # The agent writes the file while the person has it open.
    asyncio.run(driver.write_file(session_id, "/workspace/src/app.py", "agent's work\n"))
    assert save("mine\n", opened["version"]).status_code == 409
    assert read()["content"] == "agent's work\n"

    saved = save("merged\n", read()["version"])
    assert saved.status_code == 200
    # The version a save answers with is good for the next one.
    assert save("again\n", saved.json()["version"]).status_code == 200

    version = read()["version"]
    del driver._files[session_id]["src/app.py"]
    assert save("back again\n", version).status_code == 409
    # Without a version the save replaces whatever is there, as before.
    assert save("forced\n", None).status_code == 200
