"""What a member does around a session, through the application as it starts in a deployment."""

from __future__ import annotations

import asyncio
import pathlib
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from api.main import app
from api.routers import github_credentials
from api.services.approval_rules import ApprovalRuleStore, StoredRule
from api.services.artifacts import get_artifact_store
from api.services.queued_messages import QueuedMessageStore
from api.services.subagent_transcripts import get_subagent_transcript_store
from fastapi.testclient import TestClient
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.agent import SubagentTranscriptRecord
from specifications.interfaces.sandbox import SandboxStatus
from specifications.interfaces.session import SessionArtifact, SessionRecord
from tests.support.local_git_driver import LocalGitDriver
from tests.support.real_app import (
    Tenant,
    anonymous_is_refused,
    client,
    database,
    stubbed_client,
    tenant,
)
from tests.support.simulated_github import SimulatedGitHub
from tests.unit.test_branch_publisher import git
from tests.unit.test_default_publish_flow import sandbox

__all__ = ["client", "sandbox", "tenant"]


class _RunningGit(LocalGitDriver):
    async def get_status(self, session_id: str) -> SandboxStatus:
        return SandboxStatus.RUNNING


def _rule(tenant: Tenant, scope: str, session_id: str | None) -> StoredRule:
    return StoredRule(
        id=tenant.user(scope),
        org_id=tenant.org,
        user_id=tenant.user("owner"),
        scope=scope,
        tool="bash_exec",
        command="make test",
        repository="acme/widgets",
        session_id=session_id,
        created_at=int(time.time()),
    )


def test_a_member_sees_and_revokes_what_was_remembered_for_them(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = tenant.session(client)
    store = ApprovalRuleStore(database())
    for_session = _rule(tenant, "session", session_id)
    for_repository = _rule(tenant, "repository", None)
    tenant.run(client, lambda: store.add(for_session))
    tenant.run(client, lambda: store.add(for_repository))
    in_session = f"/v1/sessions/{session_id}/approval-rules"
    mine = lambda: tenant.run(client, lambda: store.for_member(tenant.org, tenant.user("owner")))  # noqa: E731

    anonymous_is_refused(client, monkeypatch, ("GET", in_session), ("GET", "/v1/approval-rules"))
    assert client.get(in_session, headers=tenant.colleague).status_code == 403
    refused = client.delete(f"{in_session}/{for_session.id}", headers=tenant.colleague)
    assert refused.status_code == 403
    assert (
        client.delete(f"{in_session}/{for_session.id}", headers=tenant.demoted).status_code == 403
    )
    assert tenant.run(client, lambda: store.for_session(tenant.org, session_id))
    theirs = client.delete(f"/v1/approval-rules/{for_repository.id}", headers=tenant.colleague)
    assert theirs.status_code == 404
    assert client.get("/v1/approval-rules", headers=tenant.colleague).json()["rules"] == []
    assert {r.id for r in mine()} >= {for_repository.id}

    listed = client.get(in_session, headers=tenant.owner).json()["rules"]
    assert for_session.id in {r["id"] for r in listed}
    repository = client.get("/v1/approval-rules", headers=tenant.owner).json()["rules"]
    assert [r["id"] for r in repository] == [for_repository.id]

    assert client.delete(f"{in_session}/{for_session.id}", headers=tenant.owner).status_code == 200
    removed = client.delete(f"/v1/approval-rules/{for_repository.id}", headers=tenant.owner)
    assert removed.status_code == 200
    assert mine() == []
    assert tenant.run(client, lambda: store.for_session(tenant.org, session_id)) == []


def test_what_a_session_holds_is_listed_to_those_who_may_read_it(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = tenant.session(client)
    base = f"/v1/sessions/{session_id}"
    db = database()
    uploaded = client.post(
        f"{base}/attachments",
        files={"file": ("notes.txt", b"remember the milk", "text/plain")},
        headers=tenant.owner,
    )
    assert uploaded.status_code in (200, 201), uploaded.text
    theirs = {"file": ("theirs.txt", b"not yours", "text/plain")}
    for who in (tenant.colleague, tenant.demoted):
        assert client.post(f"{base}/attachments", files=theirs, headers=who).status_code == 403
    artifact = SessionArtifact(
        id=tenant.user("artifact"),
        session_id=session_id,
        tenant_org_id=tenant.org,
        title="Plan",
        filename="plan.md",
        content="# Plan",
    )
    tenant.run(client, lambda: get_artifact_store(db).create_artifact(artifact))
    child = SubagentTranscriptRecord(
        id=tenant.user("run"),
        session_id=session_id,
        org_id=tenant.org,
        subagent_id=tenant.user("sub"),
        role="reviewer",
        task="Read the diff",
        summary="Nothing to report",
        status="completed",
        turns_taken=1,
        tool_calls_count=0,
        duration_ms=5,
        tokens=10,
        cost_usd=0.0,
        changed_files=[],
        artefacts=[],
        messages=[{"role": "assistant", "content": "Read it all."}],
        created_at=int(time.time()),
    )
    tenant.run(client, lambda: get_subagent_transcript_store(db).save_transcript(child))
    queue = QueuedMessageStore(db)
    message_id = tenant.user("queued")
    tenant.run(
        client,
        lambda: queue.add(
            tenant.org, session_id, message_id, "and the docs", "next_turn", tenant.user("owner")
        ),
    )
    limit = client.post(
        "/v1/admin/spend-limits",
        json={"subject_kind": "org", "period": "month", "amount_usd": 25},
        headers=tenant.admin,
    )
    assert limit.status_code == 200, limit.text

    reads = {
        "attachments": lambda body: [a["name"] for a in body["attachments"]] == ["notes.txt"],
        "artifacts": lambda body: [a["title"] for a in body] == ["Plan"],
        "subagents": lambda body: [s["task"] for s in body] == ["Read the diff"],
        f"subagents/{child.subagent_id}": lambda body: "Read it all." in str(body["messages"]),
        "queued-messages": lambda body: [m["content"] for m in body] == ["and the docs"],
        "spend": lambda body: body["tightest"]["remaining"] == 25,
    }
    try:
        anonymous_is_refused(client, monkeypatch, *[("GET", f"{base}/{p}") for p in reads])
        for path, holds in reads.items():
            assert client.get(f"{base}/{path}", headers=tenant.colleague).status_code == 403, path
            seen = client.get(f"{base}/{path}", headers=tenant.owner)
            assert seen.status_code == 200 and holds(seen.json()), f"{path}: {seen.text}"
    finally:
        # A held message would be taken for a turn by a later application's sweep.
        tenant.run(client, lambda: queue.cancel(tenant.org, session_id, message_id))


def test_answers_are_rated_by_readers_and_exported_by_administrators(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = tenant.session(client)
    transcript = {
        "messages": [
            {"role": "user", "content": "Fix the build"},
            {"role": "assistant", "content": "Fixed."},
        ]
    }
    seed = f"/v1/dev/sessions/{session_id}/transcript"
    for who in (tenant.colleague, tenant.demoted):
        assert client.post(seed, json=transcript, headers=who).status_code == 403
    anonymous_is_refused(client, monkeypatch, ("POST", seed))
    seeded = client.post(seed, json=transcript, headers=tenant.owner)
    assert seeded.status_code == 200 and seeded.json() == {"messages": 2}, seeded.text

    feedback = f"/v1/sessions/{session_id}/feedback"
    rating = {"turn_number": 1, "rating": "down", "comment": "It did not build"}
    assert client.put(feedback, json=rating, headers=tenant.colleague).status_code == 403
    assert client.get(feedback, headers=tenant.colleague).status_code == 403
    assert client.put(feedback, json=rating, headers=tenant.owner).status_code == 200
    (kept,) = client.get(feedback, headers=tenant.owner).json()
    assert (kept["rating"], kept["prompt_excerpt"]) == ("down", "Fix the build")

    assert client.get("/v1/admin/feedback", headers=tenant.owner).status_code == 403
    (exported,) = client.get("/v1/admin/feedback", headers=tenant.admin).json()
    assert exported["comment"] == "It did not build"

    # Outside development the seeding route does not exist at all.
    monkeypatch.setenv("ENVIRONMENT", "production")
    assert client.post(seed, json=transcript, headers=tenant.owner).status_code in (401, 404)


class _HeldElsewhere:
    @asynccontextmanager
    async def lock_if_free(self, session_id: str) -> AsyncIterator[bool]:
        yield False


def test_a_workspace_is_saved_restored_and_forgotten_by_those_who_work_in_it(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver = FakeSandboxDriver()
    app.state.sandbox_driver = driver
    session_id = tenant.session(client)
    snapshots = f"/v1/sessions/{session_id}/snapshots"

    async def woken() -> None:
        # A restore leaves the sandbox stopped, as the real drivers do.
        await driver.start_sandbox(session_id)

    def write(content: str) -> None:
        tenant.run(client, woken)
        tenant.run(client, lambda: driver.write_file(session_id, "/workspace/a.txt", content))

    def read() -> Any:
        tenant.run(client, woken)
        return tenant.run(client, lambda: driver.read_file(session_id, "/workspace/a.txt"))

    write("first")
    anonymous_is_refused(client, monkeypatch, ("GET", snapshots), ("POST", snapshots))
    saved = client.post(snapshots, json={"label": "before"}, headers=tenant.owner)
    assert saved.status_code == 201, saved.text
    one = f"{snapshots}/{saved.json()['id']}"
    write("second")

    assert client.get(snapshots, headers=tenant.colleague).status_code == 403
    for who in (tenant.colleague, tenant.demoted):
        assert client.post(snapshots, json={"label": "theirs"}, headers=who).status_code == 403
        assert client.post(f"{one}/restore", headers=who).status_code == 403
        assert client.delete(one, headers=who).status_code == 403
    assert read() == "second"
    (listed,) = client.get(snapshots, headers=tenant.owner).json()["snapshots"]
    assert listed["label"] == "before"

    # A turn that runs, on this replica or another, holds the session: nothing is replaced.
    with monkeypatch.context() as running:
        running.setattr(app.state, "session_write_locks", _HeldElsewhere())
        assert client.post(f"{one}/restore", headers=tenant.owner).status_code == 409
    assert read() == "second"

    assert client.post(f"{one}/restore", headers=tenant.owner).status_code == 200
    assert read() == "first"
    assert client.delete(one, headers=tenant.owner).status_code == 204
    assert client.get(snapshots, headers=tenant.owner).json()["snapshots"] == []
    assert client.post(f"{one}/restore", headers=tenant.owner).status_code == 404


def test_one_hunk_of_a_change_is_put_back_and_the_other_stays(
    client: TestClient, tenant: Tenant, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    repository = workspace / "widgets"
    repository.mkdir(parents=True)
    lines = [f"line {n}\n" for n in range(1, 31)]
    git(repository, "init", "-q", "-b", "main")
    git(repository, "config", "user.name", "Test")
    git(repository, "config", "user.email", "test@example.com")
    (repository / "a.txt").write_text("".join(lines))
    git(repository, "add", "-A")
    git(repository, "commit", "-q", "-m", "base")
    (repository / "a.txt").write_text("".join(["top\n", *lines[1:-1], "bottom\n"]))
    app.state.sandbox_driver = _RunningGit(workspace, tmp_path / "shim")
    session_id = tenant.session(client)
    changes = client.get(f"/v1/sessions/{session_id}/changes", headers=tenant.owner).json()
    (name,) = [found["path"] for found in changes["repositories"]]
    hunks = f"/v1/sessions/{session_id}/changes/hunks?repository={name}&path=a.txt"
    revert = f"/v1/sessions/{session_id}/changes/revert-hunk"
    first = {"repository": name, "path": "a.txt", "index": 0}

    anonymous_is_refused(client, monkeypatch, ("GET", hunks), ("POST", revert))
    assert client.get(hunks, headers=tenant.colleague).status_code == 403
    assert client.post(revert, json=first, headers=tenant.colleague).status_code == 403
    assert client.post(revert, json=first, headers=tenant.demoted).status_code == 403
    assert (repository / "a.txt").read_text().startswith("top\n")

    listed = client.get(hunks, headers=tenant.owner)
    assert listed.status_code == 200 and len(listed.json()) == 2, listed.text
    put_back = client.post(revert, json=first, headers=tenant.owner)
    assert put_back.status_code == 200, put_back.text
    assert (repository / "a.txt").read_text() == "".join([*lines[:-1], "bottom\n"])


def test_the_cockpit_commits_pushes_and_opens_the_pull_request(
    client: TestClient,
    tenant: Tenant,
    sandbox: tuple[LocalGitDriver, SimulatedGitHub, pathlib.Path, pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver, github, bare, workspace = sandbox
    driver.__class__ = _RunningGit
    # One driver for the routes and the git engine, as the lifespan wires them.
    app.state.sandbox_driver = driver
    monkeypatch.setattr(app.state.git_engine, "driver", driver)
    # The platform publishes to "GitHub", which is the bare repository here.
    published_to = f"file://{bare.parent.parent}"
    monkeypatch.setattr(app.state.git_engine.settings, "git_base_url", published_to)

    def signed_in(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"login": "octocat"}, headers={"x-oauth-scopes": "repo"})

    with monkeypatch.context() as account:
        # The ``sandbox`` fixture's simulated GitHub serves the publisher once this is undone.
        account.setattr(
            github_credentials.httpx,
            "AsyncClient",
            lambda **kwargs: stubbed_client(signed_in, **kwargs),
        )
        linked = client.post(
            "/v1/user/credentials/github/link",
            json={"access_token": "invented-github-token"},
            headers=tenant.owner,
        )
    assert linked.status_code == 200, linked.text
    pulls: list[dict[str, Any]] = []

    def with_pull_requests(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/user/emails":
            return httpx.Response(200, json=[])
        if path == "/user":
            return httpx.Response(200, json={"login": "octocat", "id": 1})
        if path.endswith("/pulls") and request.method == "POST":
            url = "https://github.com/acme/widgets/pull/1"
            head = {"sha": git(bare, "rev-parse", "feat/from-the-cockpit")}
            pulls.append({"number": 1, "html_url": url, "state": "open", "head": head})
            return httpx.Response(201, json=pulls[-1])
        if path.endswith("/pulls"):
            return httpx.Response(200, json=pulls)
        nothing_ran = {
            "/check-runs": "check_runs",
            "/check-suites": "check_suites",
            "/status": "statuses",
            "/actions/runs": "workflow_runs",
        }
        for ending, listed in nothing_ran.items():
            if path.endswith(ending):
                return httpx.Response(200, json={listed: []})
        if path.endswith("/graphql") and b"reviewThreads" in request.content:
            threads = {"pullRequest": {"reviewThreads": {"nodes": []}}}
            return httpx.Response(200, json={"data": {"repository": threads}})
        return github.handler(request)

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: stubbed_client(with_pull_requests, **kwargs)
    )
    session_id = tenant.session(client)

    def cloned_by_the_agent(record: SessionRecord) -> None:
        record.git_repo = "acme/widgets"
        record.metadata = {**record.metadata, "active_repository": "/workspace/widgets"}

    tenant.run(
        client,
        lambda: app.state.session_store.mutate_session(session_id, tenant.org, cloned_by_the_agent),
    )
    base = f"/v1/sessions/{session_id}/git"
    clone = (
        "git clone -q https://github.com/acme/widgets /workspace/widgets && "
        "git -C /workspace/widgets checkout -q -b feat/from-the-cockpit"
    )
    cloned = asyncio.run(driver.exec_command(session_id, clone))
    assert cloned.exit_code == 0, cloned
    work = workspace / "widgets"
    (work / "added.txt").write_text("new\n")

    anonymous_is_refused(
        client,
        monkeypatch,
        ("GET", base),
        ("POST", f"{base}/commit"),
        ("POST", f"{base}/push"),
        ("POST", f"{base}/pull-request"),
    )
    assert client.get(base, headers=tenant.colleague).status_code == 403
    for action, body in (
        ("commit", {"message": "feat: not mine"}),
        ("push", {}),
        ("pull-request", {"title": "Not mine"}),
    ):
        for who in (tenant.colleague, tenant.demoted):
            assert client.post(f"{base}/{action}", json=body, headers=who).status_code == 403
    assert "not mine" not in git(work, "log", "--all", "--format=%s")
    assert "feat/from-the-cockpit" not in git(bare, "branch", "--list")

    committed = client.post(f"{base}/commit", json={"message": "feat: add"}, headers=tenant.owner)
    assert committed.status_code == 200, committed.text
    assert committed.json()["ok"] is True, committed.text
    assert git(work, "log", "-1", "--format=%s") == "feat: add"
    pushed = client.post(f"{base}/push", headers=tenant.owner)
    assert pushed.json()["ok"] is True, pushed.text
    assert git(bare, "log", "-1", "--format=%s", "feat/from-the-cockpit") == "feat: add"
    # A wait for CI is then about this commit, as after the agent's own push.
    record = tenant.run(client, lambda: app.state.session_store.get_session(session_id, tenant.org))
    assert record.metadata["pushed_heads"] == {
        "acme/widgets@feat/from-the-cockpit": git(bare, "rev-parse", "feat/from-the-cockpit")
    }
    opened = client.post(f"{base}/pull-request", json={"title": "Add it"}, headers=tenant.owner)
    assert opened.json()["ok"] is True and opened.json()["url"], opened.text

    view = client.get(base, headers=tenant.owner)
    assert view.status_code == 200, view.text
    assert view.json()["branch"] == "feat/from-the-cockpit"
    assert "feat: add" in [c["subject"] for c in view.json()["commits"]]
    assert view.json()["pull_request"]["url"] == pulls[0]["html_url"]
