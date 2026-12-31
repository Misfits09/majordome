"""What became of the pull requests the agent opened: a real turn opens them, the forges' signed
webhooks end them, and administrators read the merge rate and the cost, on the page and as CSV."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import hmac
import io
import json
import time
import uuid
from typing import Any

import pytest
from api.db.models import OrganizationModel
from api.db.session import current_tenant_org_id
from api.main import app
from api.services import pull_request_results
from api.services.mission_delivery import mission_store
from api.services.mission_records import MISSION_ID_KEY
from api.turns.tasks import start_turn
from sqlalchemy import update

from specifications.interfaces.automation import Mission
from specifications.interfaces.llm import ToolDefinition, UsageEvent
from specifications.interfaces.session import SessionRecord
from tests.integration.test_rewind import Platform, platform

__all__ = ["platform"]
CREATED = "Pull request opened: "


class Company:
    """An organization of the test's own on the running application."""

    def __init__(self, platform: Platform) -> None:
        self.platform, self.http = platform, platform.http
        self.org = f"results-{uuid.uuid4().hex[:8]}"
        self.name = f"acme-{self.org[-8:]}"
        self.secret = ""

    def headers(self, role: str = "admin") -> dict[str, str]:
        return {
            "X-Tenant-Org-Id": self.org,
            "X-Tenant-User-Id": f"{role}-{self.org}",
            "X-User-Role": role,
        }

    async def mission(self, name: str, **owner: Any) -> str:
        made = Mission(id="", org_id=self.org, name=name, instructions="Do it.", **owner)
        return (await mission_store(app).create(made, {})).id

    async def opens(self, *results: str, mission: str = "", cost: float = 0.0) -> str:
        """A turn whose ``git_open_pr`` answers ``results``, in a conversation that cost ``cost``."""
        created = await self.http.post("/v1/sessions", json={"title": "W"}, headers=self.headers())
        session_id = str(created.json()["session_id"])

        def for_mission(record: SessionRecord) -> None:
            record.metadata = {**(record.metadata or {}), MISSION_ID_KEY: mission}

        if mission:
            await app.state.session_store.mutate_session(session_id, self.org, for_mission)
        answers = iter(results)

        async def git_open_pr(title: str) -> str:
            return next(answers)

        app.state.tool_registry.register_dynamic_tool(
            ToolDefinition("git_open_pr", "Opens.", {"type": "object", "properties": {}}),
            git_open_pr,
        )
        self.platform.model.steps = [("call", "git_open_pr", {"title": r}) for r in results]
        self.platform.model.step_index = 0
        turn = await start_turn(
            app.state, session_id, "go", author_user_id=self.headers()["X-Tenant-User-Id"]
        )
        assert turn is not None
        await turn
        await app.state.usage_ledger.record(
            UsageEvent(self.org, "u", "m", 1, 1, cost, session_id=session_id)
        )
        return session_id

    async def forge_says(self, forge: str, event: str, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode()
        signed = "sha256=" + hmac.new(self.secret.encode(), body, hashlib.sha256).hexdigest()
        headers = {
            "github": {"X-GitHub-Event": event, "X-Hub-Signature-256": signed},
            "gitlab": {"X-Gitlab-Event": event, "X-Gitlab-Token": self.secret},
            "bitbucket": {"X-Event-Key": event, "X-Hub-Signature": signed},
        }[forge]
        sent = await self.http.post(
            f"/v1/webhooks/{forge}/{self.org}", content=body, headers=headers
        )
        assert sent.status_code == 200, sent.text

    async def github(
        self, number: int, action: str, *, merged: bool = False, draft: bool = False
    ) -> None:
        # GitHub's names ignore case, and a webhook may spell them another way.
        repository = {"full_name": f"{self.name.upper()}/api"}
        pull = {
            "number": number,
            "merged": merged,
            "draft": draft,
            "head": {"ref": "x"},
            "user": {"type": "User"},
        }
        payload = {"action": action, "pull_request": pull, "repository": repository}
        await self.forge_says("github", "pull_request", payload)

    async def results(self, **asked: Any) -> dict[str, Any]:
        found = await self.http.get("/v1/admin/results", params=asked, headers=self.headers())
        assert found.status_code == 200, found.text
        return dict(found.json())

    async def lines(self) -> list[dict[str, str]]:
        found = await self.http.get("/v1/admin/results/pull-requests.csv", headers=self.headers())
        assert found.status_code == 200 and found.headers["content-type"].startswith("text/csv")
        return list(csv.DictReader(io.StringIO(found.text)))


@pytest.fixture
async def company(platform: Platform) -> Any:
    made = Company(platform)
    token = current_tenant_org_id.set(made.org)
    secret = await made.http.post("/v1/admin/webhook-secret", headers=made.headers())
    assert secret.status_code in (200, 201), secret.text
    made.secret = secret.json()["secret"]
    yield made
    current_tenant_org_id.reset(token)


async def test_what_was_merged_and_what_it_cost_is_reported_for_each_forge(
    company: Company,
) -> None:
    marie = company.headers()["X-Tenant-User-Id"]
    useful = await company.mission("=Fix flaky tests", scope="org")
    private = await company.mission("Marie's own", scope="user", user_id=marie)
    github, gitlab, bitbucket = (
        f"https://github.com/{company.name}/api/pull/",
        f"https://git.example.com/{company.name}/sub/web/-/merge_requests/",
        f"https://bitbucket.org/{company.name}/jobs/pull-requests/",
    )
    await company.opens(f"{CREATED}{github}1", f"{CREATED}{gitlab}1", mission=useful, cost=6.0)
    await company.opens(f"{CREATED}{github}2", mission=private, cost=1.0)
    await company.opens(f"{CREATED}{bitbucket}1", cost=2.0)
    # A pull request the branch already had is not the agent's.
    await company.opens(f"Pull request opened earlier: {github}9 (this branch already had it)")

    before = await company.results()
    assert before["total"]["still_open"] == before["total"]["opened"] == 4
    assert before["total"]["merge_rate"] is None and before["total"]["cost_per_merged_usd"] is None

    await company.github(1, "closed", merged=True)
    await company.github(2, "closed")
    await company.forge_says(
        "gitlab",
        "Merge Request Hook",
        {
            "object_kind": "merge_request",
            "project": {"path_with_namespace": f"{company.name}/sub/web"},
            "object_attributes": {"iid": 1, "action": "merge", "source_branch": "x"},
        },
    )
    await company.forge_says(
        "bitbucket",
        "pullrequest:rejected",
        {"pullrequest": {"id": 1}, "repository": {"full_name": f"{company.name}/jobs"}},
    )
    # Closed by mistake, opened again and merged; then an old delivery comes again.
    await company.github(2, "reopened")
    assert (await company.results())["total"]["still_open"] == 1
    await company.github(2, "closed", merged=True)
    await company.github(2, "closed")

    after = await company.results()
    total = after["total"]
    assert (total["merged"], total["closed"], total["still_open"]) == (3, 1, 0)
    assert total["merge_rate"] == 0.75
    assert total["cost_usd"] == pytest.approx(9.0)
    assert total["cost_per_merged_usd"] == pytest.approx(3.0)
    missions = {g["name"]: (g["opened"], g["merged"], g["cost_usd"]) for g in after["by_mission"]}
    assert missions == {
        "=Fix flaky tests": (2, 2, pytest.approx(6.0)),
        "No mission": (1, 0, pytest.approx(2.0)),
        "Personal or deleted missions": (1, 1, pytest.approx(1.0)),
    }, "a member's own mission is not named"
    assert sum(g["opened"] for g in after["by_agent"]) == 4

    lines = {line["url"]: line for line in await company.lines()}
    assert len(lines) == 4
    first = lines[f"{github}1"]
    assert (first["state"], first["mission"], first["cost_usd"]) == (
        "merged",
        "'=Fix flaky tests",
        "3.0000",
    ), "a name that is a formula is not run by a spreadsheet"
    assert first["ended_at"] and lines[f"{gitlab}1"]["forge"] == "gitlab"
    assert "Marie" not in str(lines) and marie not in str(lines)


async def test_a_draft_closed_and_opened_again_is_open(company: Company) -> None:
    await company.opens(
        f"{CREATED}https://github.com/{company.name}/api/pull/1",
        f"{CREATED}https://git.example.com/{company.name}/web/-/merge_requests/1",
    )

    async def gitlab(action: str) -> None:
        attributes = {"iid": 1, "action": action, "source_branch": "x", "draft": True}
        project = {"path_with_namespace": f"{company.name}/web"}
        payload = {
            "object_kind": "merge_request",
            "project": project,
            "object_attributes": attributes,
        }
        await company.forge_says("gitlab", "Merge Request Hook", payload)

    await company.github(1, "closed", draft=True)
    await gitlab("close")
    assert (await company.results())["total"]["closed"] == 2
    await company.github(1, "reopened", draft=True)
    await gitlab("reopen")
    total = (await company.results())["total"]
    assert (total["still_open"], total["merge_rate"]) == (2, None)


async def test_an_organization_records_from_the_moment_it_is_made(platform: Platform) -> None:
    # Late in a second, where a rounded time is the next one.
    await asyncio.sleep((0.6 - time.time()) % 1)
    company = Company(platform)
    await company.http.post("/v1/sessions", json={"title": "W"}, headers=company.headers())
    made_by = int(time.time())
    assert (await company.results())["recorded_since"] <= made_by


async def test_results_are_for_administrators_of_the_organization(company: Company) -> None:
    await company.opens(f"{CREATED}https://github.com/{company.name}/api/pull/1")
    for path in ("/v1/admin/results", "/v1/admin/results/pull-requests.csv"):
        for role in ("developer", "viewer"):
            refused = await company.http.get(path, headers=company.headers(role))
            assert refused.status_code == 403
    other = Company(company.platform)
    await other.http.post("/v1/sessions", json={"title": "W"}, headers=other.headers())
    assert (await other.results())["total"]["opened"] == 0


async def test_what_came_before_the_upgrade_is_unknown_not_zero(
    company: Company, monkeypatch: pytest.MonkeyPatch
) -> None:
    await company.opens(f"{CREATED}https://github.com/{company.name}/api/pull/1")
    upgraded = int(time.time()) - 3 * 86_400
    monkeypatch.setattr(pull_request_results, "_memory_since", upgraded)
    if (db := getattr(app.state, "db_manager", None)) is not None:
        async with db.session(tenant_org_id=company.org) as session:
            await session.execute(
                update(OrganizationModel)
                .where(OrganizationModel.id == company.org)
                .values(results_since=upgraded)
            )
    asked = await company.results(days=90)
    assert asked["since"] == asked["recorded_since"] == upgraded
    assert (await company.results(days=1))["since"] > upgraded
