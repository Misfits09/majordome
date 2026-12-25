"""On GitLab, who wrote a comment or an issue is asked of the API before it starts anything."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from api.events import AsyncIOEventBus
from api.main import app
from api.services import github_events, trigger_intake
from api.services.github_watches import GithubWatchStore
from api.services.metrics import SessionWriteLocks
from api.services.mission_delivery import mission_store
from api.services.mission_runs import RunOutcome
from api.store import InMemorySessionStore
from git_engine import gitlab_api
from git_engine.engine import GitEngine
from httpx import ASGITransport, AsyncClient

from specifications.interfaces.automation import Mission, MissionTrigger
from specifications.interfaces.git_host import ForgeError
from specifications.interfaces.session import SessionRecord

ORG = "default_org"
SECRET, TOKEN = "invented-gitlab-hook", "invented-gitlab-token"
MAINTAINER, DEVELOPER, REPORTER, STRANGER, UNANSWERED = 1, 2, 3, 4, 5
ACCESS = {MAINTAINER: 40, DEVELOPER: 30, REPORTER: 20}


@pytest.fixture
def gitlab(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A GitLab whose public project ``group/app`` has these members; returns what was asked."""
    asked: list[str] = []

    async def call(_label: str, _method: str, url: str, **kwargs: Any) -> httpx.Response:
        assert kwargs["headers"] == {"Authorization": f"Bearer {TOKEN}"}
        asked.append(url.split("/api/v4", 1)[1])
        found = re.fullmatch(r".*/projects/group%2Fapp/members/all/(\d+)", url)
        if found is None or int(found[1]) == UNANSWERED:
            raise ForgeError("Could not reach GitLab (ConnectTimeout).")
        if int(found[1]) not in ACCESS:
            raise ForgeError("Not found on GitLab.")
        return httpx.Response(200, json={"access_level": ACCESS[int(found[1])]})

    monkeypatch.setattr(gitlab_api, "call", call)
    monkeypatch.setenv("GITLAB_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("GITLAB_TOKEN", TOKEN)
    monkeypatch.delenv("FORGE_TOKENS_ORG_ID", raising=False)
    monkeypatch.delenv("MAJORDOME_WEBHOOK_ORG_ID", raising=False)
    monkeypatch.setattr(app.state, "git_engine", GitEngine(), raising=False)
    monkeypatch.setattr(app.state, "db_manager", None, raising=False)
    monkeypatch.setattr(app.state, "mission_store", None, raising=False)
    return asked


@pytest.fixture
async def started(gitlab: list[str], monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The sources of the mission runs the deliveries started."""
    runs: list[str] = []

    async def start(_app: Any, _mission: Any, event: Any, **_: Any) -> RunOutcome:
        assert event.trusted
        runs.append(event.source)
        return RunOutcome("created", session_id="s")

    monkeypatch.setattr(trigger_intake, "start_or_delay", start)
    await mission_store(app).save(
        Mission(
            id="gitlab_comments",
            org_id=ORG,
            name="Answer",
            instructions="Answer.",
            scope="org",
            triggers=(MissionTrigger("gitlab_note"), MissionTrigger("gitlab_issue_label")),
        )
    )
    return runs


def _project(user: int, **body: Any) -> dict[str, Any]:
    return {
        "project": {"path_with_namespace": "group/app"},
        "user": {"id": user, "username": f"user{user}"},
        **body,
    }


def _note(user: int) -> tuple[str, dict[str, Any]]:
    return "Note Hook", _project(
        user,
        object_attributes={"note": "@majordome push my change"},
        issue={"iid": 7, "title": "t"},
    )


def _issue(user: int, *labels: str) -> tuple[str, dict[str, Any]]:
    return "Issue Hook", _project(
        user,
        object_attributes={"action": "open", "iid": 8, "title": "t"},
        labels=[{"title": label} for label in labels],
    )


async def _deliver(hook: tuple[str, dict[str, Any]]) -> None:
    headers = {"X-Gitlab-Event": hook[0], "X-Gitlab-Token": SECRET}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        answer = await client.post(
            "/v1/webhooks/gitlab", content=json.dumps(hook[1]), headers=headers
        )
    assert answer.status_code == 200, answer.text


@pytest.mark.parametrize("user", [REPORTER, STRANGER, UNANSWERED])
async def test_someone_gitlab_does_not_confirm_starts_nothing(
    started: list[str], gitlab: list[str], user: int
) -> None:
    await _deliver(_note(user))
    await _deliver(_issue(user, "ai-fix"))

    assert started == [] and gitlab


@pytest.mark.parametrize("user", [DEVELOPER, MAINTAINER])
async def test_a_developer_starts_the_mission(started: list[str], user: int) -> None:
    await _deliver(_note(user))
    await _deliver(_issue(user, "ai-fix"))

    assert started == ["gitlab_note", "gitlab_issue_label"]


async def test_without_a_token_to_ask_with_nothing_starts(
    started: list[str], gitlab: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FORGE_TOKENS_ORG_ID", "another_org")

    await _deliver(_note(DEVELOPER))

    assert started == [] and gitlab == []


async def test_an_issue_opened_without_a_label_starts_nothing(started: list[str]) -> None:
    await _deliver(_issue(DEVELOPER))

    assert started == []


async def test_only_a_developers_comment_wakes_the_session_following_a_merge_request(
    gitlab: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    store = InMemorySessionStore()
    await store.create_session(
        SessionRecord(session_id="follows", tenant_org_id=ORG, tenant_user_id="u", title="t")
    )
    monkeypatch.setattr(app.state, "session_store", store, raising=False)
    monkeypatch.setattr(app.state, "event_bus", AsyncIOEventBus(), raising=False)
    monkeypatch.setattr(app.state, "session_write_locks", SessionWriteLocks(8), raising=False)
    woken: list[str] = []

    async def start(_app: Any, _org: str, _session: str, prompt: str, **_: Any) -> bool:
        woken.append(prompt)
        return True

    monkeypatch.setattr(github_events, "start_turn_on_session", start)
    await GithubWatchStore(None).watch(ORG, "follows", "group/app", pr_number=9)

    def comment(user: int) -> tuple[str, dict[str, Any]]:
        merge_request = {"iid": 9, "source_project_id": 1, "target_project_id": 1}
        note = {"note": f"@majordome from user{user}"}
        return "Note Hook", _project(user, object_attributes=note, merge_request=merge_request)

    for user in (STRANGER, REPORTER, UNANSWERED):
        await _deliver(comment(user))
    assert woken == []

    await _deliver(comment(DEVELOPER))
    assert len(woken) == 1 and f"user{DEVELOPER}" in woken[0]


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_compose_gives_the_backend_the_forge_settings_an_operator_puts_in_env(name: str) -> None:
    """Without the deployment's token no GitLab author can be checked for a team's mission."""
    file = Path(__file__).resolve().parents[2] / "deploy" / name
    given = yaml.safe_load(file.read_text())["services"]["backend"]["environment"]
    for setting in (
        "GITLAB_URL",
        "GITLAB_TOKEN",
        "GITLAB_WEBHOOK_SECRET",
        "BITBUCKET_TOKEN",
        "BITBUCKET_WEBHOOK_SECRET",
        "FORGE_TOKENS_ORG_ID",
        "JIRA_WEBHOOK_SECRET",
        "LINEAR_WEBHOOK_SECRET",
        "MAJORDOME_WEBHOOK_ORG_ID",
    ):
        assert given.get(setting) == f"${{{setting}:-}}"
