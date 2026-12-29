"""The platform's own comments, sent back by the forge as events, start no mission."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from agent_core.tools import forge, github_prs
from api.routers.webhooks import router as webhooks_router
from api.services import trigger_intake
from api.services.github_events import _the_agent_wrote
from api.services.mission_records import RunStore
from git_engine import forge_http
from git_engine.bitbucket import BitbucketHost, BitbucketSettings
from git_engine.gitlab import GitLabHost, GitLabSettings

from specifications.interfaces.agent import GithubAccess
from specifications.interfaces.automation import (
    Delivery,
    MissionTrigger,
    TriggerEvent,
    TriggerFilter,
    marked_comment,
    matches,
)
from specifications.interfaces.git import RepoEvent
from specifications.interfaces.llm import ChatMessage
from specifications.interfaces.session import SessionRecord
from tests.support.missions import MissionDeployment


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """What reaches the forges' APIs, all of them answering."""
    bodies: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.content:
            bodies.append(json.loads(request.content))
        made = {"id": 7, "iid": 1, "web_url": "https://forge.invalid/mr/1", "diff_refs": {}}
        return httpx.Response(201, json=made)

    real = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.setdefault("transport", httpx.MockTransport(answer))
        return real(**kwargs)

    monkeypatch.setattr(forge_http.httpx, "AsyncClient", client)
    return bodies


def _posted(body: dict[str, Any]) -> list[str]:
    """Every comment text of one request to a forge."""
    content = body.get("content")
    own = content.get("raw") if isinstance(content, dict) else body.get("body")
    return [t for t in [own, *(c["body"] for c in body.get("comments") or [])] if t]


def _taken(source: str, body: str) -> bool:
    event = TriggerEvent(
        source=source, body=body, labels=("agent",), trusted=True, mentions_agent=True
    )
    return matches(MissionTrigger(source, filter=TriggerFilter(labels=("agent",))), event)


async def test_every_way_the_platform_comments_on_a_forge_starts_no_mission(
    sent: list[dict[str, Any]],
) -> None:
    text = "Done. @majordome would be how to ask again."
    notes = [{"path": "a.py", "line": 1, "body": text}]
    github = GithubAccess("ghs_invented", "https://api.github.invalid", "the App")
    await github_prs.post_comment(github, "acme/app", 1, text)
    await github_prs.submit_review(
        github, "acme/app", 1, event="comment", body=text, comments=notes
    )
    await github_prs.write_pull(
        github, "acme/app", 1, "reply_to_thread", {"comment_id": 5, "body": text}
    )
    hosts = (
        ("gitlab_note", GitLabHost(GitLabSettings(token="glpat-invented"))),
        ("bitbucket_comment", BitbucketHost(BitbucketSettings(token="invented"))),
    )
    by_source = {"github_issue_comment": list(sent), "github_pr_review_comment": list(sent)}
    for source, host in hosts:
        start = len(sent)
        target = forge.ForgeTarget(
            host, "acme/app", GithubAccess("invented", "https://forge.invalid", "the token")
        )
        await host.comment("acme/app", 1, text, "invented")
        await host.reply("acme/app", 1, "5", text, "invented")
        await forge.submit_review(target, 1, event="comment", body=text, notes=notes)
        if source == "gitlab_note":
            await host.comment_issue("acme/app", 1, text, "invented")
        by_source[source] = sent[start:]

    for source, requests in by_source.items():
        texts = [t for request in requests for t in _posted(request)]
        assert len(texts) >= 3, (source, requests)
        for posted in texts:
            assert posted.startswith(text) and not _taken(source, posted), (source, posted)
        assert _taken(source, text), "the same words from a person still ask"
        assert _taken(source, f"> {texts[0]}".replace("\n", "\n> ")), "quoted in a reply"


@pytest.fixture
async def gitlab(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[MissionDeployment]:
    monkeypatch.setenv("GITLAB_WEBHOOK_SECRET", "gitlab-invented")
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-invented")
    monkeypatch.setenv("MAJORDOME_WEBHOOK_ORG_ID", "org_own_comments")
    trigger_intake.reset_memory()
    RunStore._MEMORY.clear()
    deployment = MissionDeployment(org="org_own_comments")
    deployment.app.include_router(webhooks_router, prefix="/v1")
    yield deployment
    await deployment.quiet()
    trigger_intake.reset_memory()


def _note(text: str, note_id: int) -> bytes:
    return json.dumps(
        {
            "object_kind": "note",
            "user": {"id": 42, "username": "alice"},
            "project": {"id": 1, "path_with_namespace": "acme/app", "visibility_level": 0},
            "object_attributes": {"id": note_id, "note": text, "url": "https://x.invalid/1"},
            "issue": {"iid": 3, "title": "t", "labels": [{"title": "agent"}], "project_id": 1},
        }
    ).encode()


async def test_the_missions_own_comment_sent_back_by_gitlab_starts_no_second_run(
    gitlab: MissionDeployment, sent: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def may_develop(*_: Any, **__: Any) -> bool:
        return True

    monkeypatch.setattr(trigger_intake, "author_may_develop", may_develop)
    mission = await gitlab.mission(
        triggers=(MissionTrigger("gitlab_note", filter=TriggerFilter(labels=("agent",))),),
        deliveries=(Delivery("github_comment"),),
    )
    gitlab.model.script = [("deliver", {"output": {"github_comment": {"body": "Renamed."}}})]

    async def deliver(body: bytes, delivery: str) -> dict[str, Any]:
        headers = {"X-Gitlab-Token": "gitlab-invented", "X-Gitlab-Event": "Note Hook"}
        async with gitlab.client() as client:
            answered = await client.post(
                "/v1/webhooks/gitlab",
                content=body,
                headers={**headers, "X-Gitlab-Event-UUID": delivery},
            )
        assert answered.status_code == 200, answered.text
        return dict(answered.json())

    assert (await deliver(_note("please rename it", 1), "d1"))["status"] == "created"
    await gitlab.quiet()
    comments = [t for request in sent for t in _posted(request)]
    assert len(comments) == 1 and comments[0].startswith("Renamed."), sent

    echoed = await deliver(_note(comments[0], 2), "d2")

    assert echoed["status"] == "ignored", echoed
    runs = await RunStore(None).of_mission(gitlab.org, mission.id)
    assert len(runs) == 1


def test_a_followed_session_still_knows_the_reply_it_wrote_from_its_marked_copy() -> None:
    record = SessionRecord(session_id="s", tenant_org_id="o", tenant_user_id="u", title="t")
    call = {"id": "1", "name": "forge_change_request", "arguments": {"body": "Fixed it."}}
    record.conversation_history.append(ChatMessage(role="assistant", tool_calls=[call]))
    event = RepoEvent(
        forge="gitlab",
        kind="comment.created",
        repo_full_name="acme/app",
        summary="",
        text=marked_comment("Fixed it."),
    )

    assert _the_agent_wrote(record, event)
