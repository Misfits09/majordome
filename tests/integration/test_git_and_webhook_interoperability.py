"""Integration test for GitEngine and GitHub Webhook automated session resume."""

import asyncio
import hashlib
import hmac
import json
import pathlib
import shutil
import subprocess
import time
import uuid

import httpx
import pytest
from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.tools.registry import ToolRegistry
from agent_core.tools.repository import ensure_git_available
from api.events import AsyncIOEventBus
from api.main import app
from api.services.mission_records import RunStore
from api.services.waits import get_wait_store
from api.store import InMemorySessionStore
from git_engine.config import GitEngineSettings
from git_engine.engine import GitEngine
from httpx import ASGITransport, AsyncClient
from sandbox_driver.docker_driver import DockerSandboxDriver

from specifications.interfaces.git import (
    CoAuthor,
    CommitSpec,
    PublishSpec,
    PullRequestSpec,
    SigningMode,
)
from specifications.interfaces.sandbox import SandboxStatus, WorkspaceSpec
from tests.turn_harness import ScriptedModel


def _sandbox_image() -> str:
    """An image that already has git when one is built locally.

    The bare Python image has no git, and the engine then installs it with ``apt-get`` over the
    network, which is the one thing this test must not depend on.
    """
    devbox = "majordome-sandbox:dev"
    if shutil.which("docker"):
        found = subprocess.run(["docker", "image", "inspect", devbox], capture_output=True)
        if found.returncode == 0:
            return devbox
    return "python:3.12-slim"


@pytest.mark.asyncio
async def test_git_and_webhook_interoperability(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    image = _sandbox_image()

    # The organization default image is not pullable in CI, so this test names a local/public one.
    async def _org_sandbox_settings(*args: object, **kwargs: object) -> dict[str, object]:
        return {"default_image": image}

    monkeypatch.setattr("api.turns.provisioning.effective_settings", _org_sandbox_settings)

    # 1. Prepare environment and drivers
    driver = DockerSandboxDriver(default_image=image)
    # Scripted: the runs must end on their own, without a provider or the network.
    llm_gateway = ScriptedModel()
    tool_registry = ToolRegistry(driver=driver)
    orchestrator = AsyncReActOrchestrator(gateway=llm_gateway, registry=tool_registry)
    event_bus = AsyncIOEventBus()
    session_store = InMemorySessionStore()

    secret = "integration_test_secret_xyz"
    git_settings = GitEngineSettings(
        github_webhook_secret=secret,
        github_trigger_label="ai-fix",
        bot_author_name="Majordome Bot",
        bot_author_email="bot@majordome.internal",
    )
    git_engine = GitEngine(driver=driver, settings=git_settings)

    # The application is shared by the whole suite: no database or wait store another test left.
    monkeypatch.setattr(app.state, "db_manager", None, raising=False)
    monkeypatch.setattr(app.state, "wait_store", get_wait_store(None), raising=False)
    app.state.sandbox_driver = driver
    app.state.llm_gateway = llm_gateway
    app.state.tool_registry = tool_registry
    app.state.orchestrator = orchestrator
    app.state.event_bus = event_bus
    app.state.session_store = session_store
    app.state.git_engine = git_engine

    issue_number = abs(hash(uuid.uuid4().hex)) % 9000 + 1000
    repo_name = f"acme/test-math-{uuid.uuid4().hex[:6]}"
    repo_sanitized = repo_name.replace("/", "_").replace("-", "_").lower()
    expected_session = f"gh_{repo_sanitized}_{issue_number}_"
    expected_session_id = ""

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # -------------------------------------------------------------
            # Step 1: Simulate signed webhook event: issues.labeled (ai-fix)
            # -------------------------------------------------------------
            issue_payload = json.dumps(
                {
                    "action": "labeled",
                    "label": {"name": "ai-fix"},
                    "repository": {"full_name": repo_name},
                    "issue": {
                        "number": issue_number,
                        "title": "Fix division bug in calculator.py",
                        "body": "ZeroDivisionError occurs when dividing by 0. Raise ValueError instead.",
                    },
                    "sender": {"login": "alice-dev"},
                }
            ).encode("utf-8")

            sig = (
                "sha256="
                + hmac.new(secret.encode("utf-8"), issue_payload, hashlib.sha256).hexdigest()
            )

            headers = {
                "X-GitHub-Event": "issues",
                "X-Hub-Signature-256": sig,
                "Content-Type": "application/json",
            }

            resp = await client.post("/v1/webhooks/github", content=issue_payload, headers=headers)
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "created"
            expected_session_id = data["session_id"]
            assert expected_session_id.startswith(expected_session)

            # -------------------------------------------------------------
            # Step 2: Verify Docker Sandbox spawned & Git workspace initialized
            # -------------------------------------------------------------
            # Sessions start blank and their sandbox comes up when the turn first needs it; the
            # test brings it up itself rather than racing the turn the trigger started.
            record = await session_store.get_session(expected_session_id)
            assert record is not None and record.metadata["github_issue"] == issue_number
            await driver.ensure_workspace(
                WorkspaceSpec(
                    session_id=expected_session_id,
                    tenant_org_id=record.tenant_org_id,
                    tenant_user_id=record.tenant_user_id,
                    container_image=image,
                )
            )
            await driver.start_sandbox(expected_session_id)
            status = await driver.get_status(expected_session_id)
            assert status == SandboxStatus.RUNNING

            # A blank sandbox has no repository; committing never creates one implicitly. The
            # bare Python image has no git either: install it the way clone_repository does.
            assert await ensure_git_available(driver, expected_session_id) is None
            init = await driver.exec_command(expected_session_id, "git init -q -b main")
            assert init.exit_code == 0, init.stderr

            # Write buggy math code into sandbox
            initial_code = "def divide(a: float, b: float) -> float:\n    return a / b\n"
            await driver.write_file(expected_session_id, "calculator.py", initial_code)

            # -------------------------------------------------------------
            # Step 3: Implement fix and create commit with Co-authors & Signing
            # -------------------------------------------------------------
            fixed_code = (
                "def divide(a: float, b: float) -> float:\n"
                "    if b == 0:\n"
                "        raise ValueError('Cannot divide by zero')\n"
                "    return a / b\n"
            )
            await driver.write_file(expected_session_id, "calculator.py", fixed_code)

            spec = CommitSpec(
                message="fix(calc): prevent ZeroDivisionError and raise ValueError\n\nHandles division by zero gracefully.",
                branch=f"agent/issue-{issue_number}-fix",
                co_authors=[
                    CoAuthor(name="Alice Developer", email="alice@acme.com"),
                    CoAuthor(name="Majordome Bot", email="bot@majordome.internal"),
                ],
                signing_mode=SigningMode.GITHUB_APP,
            )

            commit_sha = await git_engine.create_commit(expected_session_id, spec)
            assert len(commit_sha) == 40

            # Verify commit trailers inside container using git log
            log_res = await driver.exec_command(
                expected_session_id, "git log -1 --pretty=format:%B"
            )
            assert log_res.exit_code == 0
            assert "Co-authored-by: Alice Developer <alice@acme.com>" in log_res.stdout
            assert "Co-authored-by: Majordome Bot <bot@majordome.internal>" in log_res.stdout

            # Open PR: a local bare repository stands in for GitHub's git endpoint, and the
            # REST call is answered by a stub - the engine must return GitHub's own URL.
            setup = await driver.exec_command(
                expected_session_id,
                "git init --bare /tmp/origin.git && "
                f"git remote add origin https://github.com/{repo_name}.git && "
                f'git config url."/tmp/origin.git".insteadOf "https://github.com/{repo_name}.git"',
            )
            assert setup.exit_code == 0, setup.stderr

            real_client = httpx.AsyncClient
            pull = {"html_url": f"https://github.com/{repo_name}/pull/7"}
            github_api = httpx.MockTransport(lambda _: httpx.Response(201, json=pull))
            monkeypatch.setattr(
                httpx, "AsyncClient", lambda **kwargs: real_client(transport=github_api, **kwargs)
            )
            # The platform pushes from its own side: "GitHub" for it is an empty repository on
            # this host, as for a repository just created on GitHub.
            github = tmp_path / "github"
            hosted = github / f"{repo_name}.git"
            hosted.parent.mkdir(parents=True)
            await asyncio.to_thread(
                subprocess.run, ["git", "init", "-q", "--bare", str(hosted)], check=True
            )
            git_engine.settings.git_base_url = f"file://{github}"
            member = PublishSpec(token="member-token")
            on_github = await git_engine.publish_branch(expected_session_id, member)
            opened = await git_engine.open_pull_request(
                on_github,
                member,
                PullRequestSpec(
                    title=f"Fix division bug (#{issue_number})",
                    body="Automated PR resolving ZeroDivisionError.",
                    base="main",
                    token="member-token",
                ),
            )
            assert opened.url == f"https://github.com/{repo_name}/pull/7"
            branch = f"agent/issue-{issue_number}-fix"
            published = await asyncio.to_thread(
                subprocess.run,
                ["git", "-C", str(hosted), "log", "-1", "--format=%s", branch],
                capture_output=True,
                text=True,
                check=True,
            )
            assert published.stdout.startswith("fix(calc)")

            # -------------------------------------------------------------
            # Step 4: Test Hibernation & Automated Session Resume
            # -------------------------------------------------------------
            await driver.hibernate_sandbox(expected_session_id)
            hibernated_status = await driver.get_status(expected_session_id)
            assert hibernated_status == SandboxStatus.HIBERNATED

            # Mark session status in store as hibernated
            session_rec = await session_store.get_session(expected_session_id)
            assert session_rec is not None
            session_rec.sandbox_status = SandboxStatus.HIBERNATED
            await session_store.update_session(session_rec)

            # A follow-up waits in line while its item's run works: that run is over first.
            runs = RunStore(None)
            deadline = time.monotonic() + 60
            while await runs.open_of("default_org", data["mission_id"]):
                assert time.monotonic() < deadline, "the first run never ended"
                await asyncio.sleep(0.1)

            # Send follow-up issue comment
            comment_payload = json.dumps(
                {
                    "action": "created",
                    "comment": {
                        "body": "@Majordome please ensure unit tests are also included in test_calculator.py.",
                        "author_association": "MEMBER",
                    },
                    "issue": {
                        "number": issue_number,
                        "labels": [{"name": "ai-fix"}],
                    },
                    "repository": {"full_name": repo_name},
                    "sender": {"login": "alice-dev"},
                }
            ).encode("utf-8")

            comment_sig = (
                "sha256="
                + hmac.new(secret.encode("utf-8"), comment_payload, hashlib.sha256).hexdigest()
            )

            comment_headers = {
                "X-GitHub-Event": "issue_comment",
                "X-Hub-Signature-256": comment_sig,
                "Content-Type": "application/json",
            }

            resume_resp = await client.post(
                "/v1/webhooks/github", content=comment_payload, headers=comment_headers
            )
            assert resume_resp.status_code == 200
            resume_data = resume_resp.json()
            assert resume_data["status"] == "resumed"
            assert resume_data["session_id"] == expected_session_id

            # The follow-up's turn starts the sandbox when it needs it; started here, the
            # hibernated workspace comes back as it was.
            await driver.start_sandbox(expected_session_id)
            resumed_status = await driver.get_status(expected_session_id)
            assert resumed_status == SandboxStatus.RUNNING

            # Verify volume persistence: fixed file still exists with its contents
            persisted_code = await driver.read_file(expected_session_id, "calculator.py")
            assert "Cannot divide by zero" in persisted_code

    finally:
        # Clean up sandbox and persistent docker volume
        await driver.destroy_workspace(expected_session_id)
