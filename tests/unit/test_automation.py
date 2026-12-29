"""Automation: mission triggers (matching, de-duplication, review mode, auto-fix), outbound
webhooks, Jira and Linear, and the GitHub trigger parser."""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from agent_core.turn_stop import TurnStops
from api.services import outbound_webhooks, trigger_intake
from api.services.built_in_missions import built_in_mission
from api.services.github_watches import GithubWatchStore, watch_callbacks
from api.services.mission_records import RunStore
from api.services.mission_runs import REVIEWER_AGENT_ID, prompt_for, session_id_for, start_run
from api.services.missions import MissionError, MissionStore, validate
from api.services.outbound_webhooks import OutboundWebhookError, sign
from api.services.ticket_trackers import TrackerSignatureError, jira_event, linear_event
from api.services.trigger_intake import claim_delivery, missions_for
from git_engine.github_triggers import parse_github_trigger

from specifications.interfaces.automation import (
    Mission,
    MissionTrigger,
    TriggerEvent,
    TriggerFilter,
    matches,
)


def _trigger(source: str = "github_pr", **rules: Any) -> MissionTrigger:
    return MissionTrigger(source, TriggerFilter(**rules))


def _mission(*, source: str = "github_pr", **overrides: Any) -> Mission:
    base = Mission(
        id="mission_t1",
        org_id="org",
        name="T",
        instructions="",
        scope="org",
        triggers=(_trigger(source),),
    )
    return replace(base, **overrides)


def _event(**overrides: Any) -> TriggerEvent:
    base = TriggerEvent(
        source="github_pr",
        repository="acme/api",
        number=7,
        title="Add cache",
        branch="feat/cache",
        labels=("backend",),
        head_sha="abc123",
        trusted=True,
    )
    return replace(base, **overrides)


@pytest.fixture(autouse=True)
def _clean() -> Any:
    trigger_intake.reset_memory()
    outbound_webhooks.reset_memory()
    RunStore._MEMORY.clear()
    yield
    trigger_intake.reset_memory()
    outbound_webhooks.reset_memory()
    RunStore._MEMORY.clear()


# -- matching -----------------------------------------------------------------------------------


def test_a_trigger_takes_only_its_source_and_its_filters() -> None:
    trigger = _trigger(repositories=("acme/*",), labels=("backend",), branches=("feat/*",))
    assert matches(trigger, _event())
    assert not matches(trigger, _event(repository="other/api"))
    assert not matches(trigger, _event(labels=("frontend",)))
    assert not matches(trigger, _event(branch="main"))
    assert not matches(trigger, _event(source="github_issue_label"))


def test_an_untrusted_author_never_starts_work() -> None:
    assert not matches(_trigger(), _event(trusted=False))


def test_a_comment_starts_work_when_it_addresses_the_agent_or_the_trigger_names_labels() -> None:
    comment = _event(source="github_issue_comment", labels=("ai-fix",))
    assert not matches(_trigger(source="github_issue_comment"), comment)
    assert matches(_trigger(source="github_issue_comment"), replace(comment, mentions_agent=True))
    labelled = _trigger("github_issue_comment", labels=("ai-fix",))
    assert matches(labelled, comment)


def _bare_app() -> Any:
    return SimpleNamespace(state=SimpleNamespace(db_manager=None, mission_store=MissionStore(None)))


async def test_an_organization_without_missions_on_events_gets_the_deployment_label() -> None:
    app = _bare_app()
    labelled = _event(source="github_issue_label", labels=("ai-fix",))
    assert await missions_for(app, "org", labelled)
    assert not await missions_for(app, "org", replace(labelled, labels=("bug",)))
    assert {t.source for t in built_in_mission("org").triggers} == {
        "github_issue_label",
        "github_issue_comment",
    }


async def test_configured_missions_replace_the_defaults() -> None:
    app = _bare_app()
    await app.state.mission_store.create(_mission(), {})
    assert not await missions_for(
        app, "org", _event(source="github_issue_label", labels=("ai-fix",))
    )
    assert await missions_for(app, "org", _event())
    # A schedule-only mission does not take the built-in label's place.
    other = _bare_app()
    await other.state.mission_store.create(
        _mission(triggers=(MissionTrigger("schedule", schedule="0 9 * * 1"),)), {}
    )
    assert await missions_for(other, "org", _event(source="github_issue_label", labels=("ai-fix",)))


@pytest.mark.parametrize(
    "overrides, error",
    [
        ({"source": "nope"}, "Unknown trigger source"),
        ({"mode": "review", "source": "github_issue_label"}, "pull request"),
        ({"model_tier": "huge"}, "tier"),
        ({"triggers": (MissionTrigger("schedule", schedule="every day"),)}, "cron"),
        ({"name": " "}, "name"),
    ],
)
def test_an_invalid_mission_is_refused(overrides: dict[str, Any], error: str) -> None:
    with pytest.raises(MissionError, match=error):
        validate(_mission(**overrides))


# -- de-duplication -------------------------------------------------------------------------------


async def test_a_delivery_is_handled_once() -> None:
    assert await claim_delivery(None, "org", "github", "d-1")
    assert not await claim_delivery(None, "org", "github", "d-1")
    assert await claim_delivery(None, "other", "github", "d-1")
    assert await claim_delivery(None, "org", "github", "")


# -- sessions and prompts ------------------------------------------------------------------------


def test_two_missions_on_one_pull_request_are_two_sessions() -> None:
    work = session_id_for(_mission(), _event())
    review = session_id_for(_mission(id="mission_r2", mode="review"), _event())
    assert work != review
    assert session_id_for(_mission(), _event()) == work
    # The built-in mission is told apart by the organization: two may share a repository.
    built_in = built_in_mission("org")
    assert session_id_for(built_in, _event()).startswith("gh_acme_api_7_")
    assert session_id_for(built_in, _event()) != session_id_for(built_in_mission("other"), _event())
    # A run about no item gets a session of its own every time.
    scheduled = _event(source="schedule", number=0)
    assert session_id_for(_mission(), scheduled) != session_id_for(_mission(), scheduled)


def test_a_review_prompt_reviews_only_the_new_commits() -> None:
    prompt = prompt_for(
        _mission(mode="review"), _event(head_sha="new"), follow_up=False, reviewed_sha="old"
    )
    assert "git diff old..new" in prompt
    assert "Do not change or push code" in prompt


def test_mission_instructions_lead_the_prompt() -> None:
    prompt = prompt_for(
        _mission(instructions="Keep it small."),
        _event(source="github_issue_label"),
        follow_up=False,
    )
    assert prompt.index("Keep it small.") < prompt.index("Resolve acme/api#7")


def _app(store: Any) -> Any:
    state = SimpleNamespace(
        session_store=store,
        orchestrator=SimpleNamespace(stops=TurnStops()),
        event_bus=object(),
        db_manager=None,
        mission_store=MissionStore(None),
    )
    return SimpleNamespace(state=state)


class _Task:
    def add_done_callback(self, _: Any) -> None:
        return None


class _Store:
    def __init__(self) -> None:
        self.records: dict[str, Any] = {}

    async def get_session(self, session_id: str, *_: Any, **__: Any) -> Any:
        return self.records.get(session_id)

    async def create_session(self, record: Any) -> None:
        self.records[record.session_id] = record

    async def mutate_session(self, session_id: str, _org: str, fn: Any) -> bool:
        fn(self.records[session_id])
        return True


def _spawning(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    spawned: list[dict[str, Any]] = []

    def spawn(**kw: Any) -> _Task:
        spawned.append(kw)
        return _Task()

    monkeypatch.setattr("api.turns.tasks._spawn_background_turn", spawn)
    return spawned


@pytest.fixture(autouse=True)
def _no_runs() -> Any:
    RunStore._MEMORY.clear()
    yield
    RunStore._MEMORY.clear()


async def test_a_review_runs_the_reviewer_once_per_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    spawned = _spawning(monkeypatch)
    store = _Store()
    app = _app(store)
    review = _mission(mode="review", auto_fix=False, run_as="mission_svc")
    first = await start_run(app, review, _event())
    assert first.status == "created"
    record = store.records[first.session_id]
    assert record.metadata["agent_id"] == REVIEWER_AGENT_ID
    assert record.tenant_user_id == "mission_svc", "a shared mission runs as its own member"
    assert (await start_run(app, review, _event())).status == "ignored"
    await RunStore(None).finish(review.org_id, first.run_id, "completed", [])
    again = await start_run(app, review, _event(head_sha="def456"))
    assert again.status == "resumed" and len(spawned) == 2
    assert "git diff abc123..def456" in spawned[-1]["prompt"]


async def test_a_mission_carries_its_agent_mode_tier_and_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawned = _spawning(monkeypatch)
    store = _Store()
    mission = _mission(
        agent_id="a-1", permission_mode="ask", model_tier="fast", sandbox_type="sb-1"
    )
    outcome = await start_run(_app(store), mission, _event())
    metadata = store.records[outcome.session_id].metadata
    assert (metadata["agent_id"], metadata["permission_mode"], metadata["sandbox_id"]) == (
        "a-1",
        "ask",
        "sb-1",
    )
    assert spawned[0]["model"] == "tier:fast"


# -- auto-fix ---------------------------------------------------------------------------------------


async def test_a_trigger_session_without_auto_fix_does_not_wake_on_its_pull_request() -> None:
    GithubWatchStore._MEMORY.clear()
    follow, _ = watch_callbacks(GithubWatchStore(None), "org", "s1", "u1", may_wake=False)
    assert "be shown to you at your next turn" in await follow("acme/api", 7, None, True)
    follow, _ = watch_callbacks(GithubWatchStore(None), "org", "s2", "u1")
    assert "start a turn here" in await follow("acme/api", 7, None, True)


# -- GitHub parsing -----------------------------------------------------------------------------------


def _github(event: str, payload: dict[str, Any]) -> TriggerEvent | None:
    return parse_github_trigger(
        json.dumps(
            {"repository": {"full_name": "Acme/API"}, "sender": {"login": "ada"}, **payload}
        ).encode(),
        {"X-GitHub-Event": event, "X-GitHub-Delivery": "d-9"},
    )


@pytest.mark.parametrize(
    ("association", "head_repository", "author_type", "trusted"),
    [
        ("NONE", "Acme/API", "User", True),
        ("CONTRIBUTOR", "acme/api", "User", True),
        ("MEMBER", "ada/api", "User", True),
        ("CONTRIBUTOR", "ada/api", "User", False),
        ("CONTRIBUTOR", None, "User", False),
        ("NONE", "Acme/API", "Bot", False),
    ],
)
def test_a_pull_request_from_the_repository_itself_is_trusted(
    association: str, head_repository: str | None, author_type: str, trusted: bool
) -> None:
    head = {"ref": "x", "sha": "s", "repo": head_repository and {"full_name": head_repository}}
    pr = {"number": 3, "author_association": association, "user": {"type": author_type}}
    event = _github("pull_request", {"action": "opened", "pull_request": {**pr, "head": head}})
    assert event is not None and event.trusted is trusted


def test_github_events_become_trigger_events() -> None:
    pr = _github(
        "pull_request",
        {"action": "synchronize", "pull_request": {"number": 3, "author_association": "MEMBER",
         "head": {"ref": "feat/x", "sha": "s1"}, "base": {"ref": "main"}}},
    )  # fmt: skip
    assert pr is not None and (pr.source, pr.repository, pr.branch, pr.trusted) == (
        "github_pr",
        "acme/api",
        "feat/x",
        True,
    )
    assert pr.delivery_id == "d-9"
    stranger = _github("issue_comment", {"action": "created", "issue": {"number": 1},
                       "comment": {"body": "/agent fix", "author_association": "NONE"}})  # fmt: skip
    assert stranger is not None and stranger.mentions_agent and not stranger.trusted
    failed = _github("workflow_run", {"action": "completed", "workflow_run": {"conclusion": "failure",
                     "head_branch": "main", "head_repository": {"full_name": "Acme/API"}}})  # fmt: skip
    assert failed is not None and failed.source == "github_workflow_failed" and failed.trusted
    assert _github("pull_request", {"action": "opened", "pull_request": {"draft": True}}) is None


# -- outbound webhooks ----------------------------------------------------------------------------


def test_the_signature_covers_the_timestamp_and_the_body() -> None:
    body = b'{"event":"turn.completed"}'
    expected = hmac.new(b"whsec_x", b"1700000000." + body, hashlib.sha256).hexdigest()
    assert sign("whsec_x", 1700000000, body) == f"sha256={expected}"
    assert sign("whsec_x", 1700000001, body) != sign("whsec_x", 1700000000, body)


async def test_a_webhook_url_must_be_public_https(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(OutboundWebhookError, match="https"):
        await outbound_webhooks.create_webhook(
            None, "org", "http://example.com/h", ["turn.completed"]
        )
    with pytest.raises(OutboundWebhookError):
        await outbound_webhooks.create_webhook(
            None, "org", "https://127.0.0.1/h", ["turn.completed"]
        )
    with pytest.raises(OutboundWebhookError, match="Events"):
        await outbound_webhooks.create_webhook(None, "org", "https://example.com/h", ["nope"])


async def _hook(
    monkeypatch: pytest.MonkeyPatch, events: list[str]
) -> outbound_webhooks.CreatedWebhook:
    async def public(url: str) -> Any:
        return SimpleNamespace(host="example.com", address="93.184.216.34")

    monkeypatch.setattr(outbound_webhooks, "resolve_public_target", public)
    return await outbound_webhooks.create_webhook(None, "org", "https://example.com/h", events)


async def test_a_report_is_signed_sent_and_retried_with_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = await _hook(monkeypatch, ["turn.completed"])
    sent: list[dict[str, Any]] = []
    answers = iter([500, 200])

    async def post(
        url: str, *, content: bytes, headers: dict[str, str], timeout_seconds: float
    ) -> tuple[int, bytes]:
        sent.append({"url": url, "body": content, "headers": headers})
        return next(answers), b""

    monkeypatch.setattr(outbound_webhooks, "safe_post", post)
    monkeypatch.setattr(outbound_webhooks, "_send_queued", AsyncMock())
    assert await outbound_webhooks.emit(None, "org", "turn.completed", {"answer": "x" * 5000}) == 1
    assert await outbound_webhooks.emit(None, "org", "pr.opened", {}) == 0
    delivery_id = outbound_webhooks._memory_deliveries[0]["id"]
    assert await outbound_webhooks.attempt_delivery(None, "org", delivery_id) == "pending"
    delivery = outbound_webhooks._memory_deliveries[0]
    assert delivery["attempts"] == 1 and delivery["next_attempt_at"] > 0
    headers = sent[0]["headers"]
    stamp = int(headers["X-Majordome-Timestamp"])
    assert headers["X-Majordome-Signature"] == sign(created.secret, stamp, sent[0]["body"])
    assert len(json.loads(sent[0]["body"])["data"]["answer"]) == outbound_webhooks.MAX_FIELD_CHARS
    assert await outbound_webhooks.attempt_delivery(None, "org", delivery_id) == "delivered"


async def test_a_report_gives_up_after_the_last_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    await _hook(monkeypatch, ["turn.failed"])

    async def down(url: str, **_: Any) -> tuple[int, bytes]:
        raise OSError("refused")

    monkeypatch.setattr(outbound_webhooks, "safe_post", down)
    monkeypatch.setattr(outbound_webhooks, "_send_queued", AsyncMock())
    await outbound_webhooks.emit(None, "org", "turn.failed", {})
    delivery_id = outbound_webhooks._memory_deliveries[0]["id"]
    statuses = [
        await outbound_webhooks.attempt_delivery(None, "org", delivery_id)
        for _ in range(outbound_webhooks.MAX_ATTEMPTS)
    ]
    assert statuses[-1] == "failed" and statuses[0] == "pending"
    assert outbound_webhooks.next_attempt_delay(1) < outbound_webhooks.next_attempt_delay(3)


# -- Jira and Linear ---------------------------------------------------------------------------------


def test_linear_and_jira_webhooks_must_be_signed(monkeypatch: pytest.MonkeyPatch) -> None:
    body = json.dumps({"type": "Issue", "action": "create", "data": {"identifier": "ENG-3", "title": "Bug",
                       "labels": [{"name": "agent"}]}}).encode()  # fmt: skip
    monkeypatch.delenv("LINEAR_WEBHOOK_SECRET", raising=False)
    with pytest.raises(TrackerSignatureError, match="not configured"):
        linear_event(body, {})
    monkeypatch.setenv("LINEAR_WEBHOOK_SECRET", "s3")
    with pytest.raises(TrackerSignatureError):
        linear_event(body, {"Linear-Signature": "bad"})
    good = hmac.new(b"s3", body, hashlib.sha256).hexdigest()
    event = linear_event(body, {"Linear-Signature": good})
    assert event is not None and (event.source, event.key, event.labels) == (
        "linear_issue",
        "ENG-3",
        ("agent",),
    )
    monkeypatch.setenv("JIRA_WEBHOOK_SECRET", "j")
    issue = json.dumps({"webhookEvent": "jira:issue_created", "issue": {"key": "ABC-1", "fields": {
        "summary": "Fix", "description": {"type": "doc", "content": [{"type": "paragraph",
        "content": [{"type": "text", "text": "Steps"}]}]}}}}).encode()  # fmt: skip
    signature = "sha256=" + hmac.new(b"j", issue, hashlib.sha256).hexdigest()
    jira = jira_event(issue, {"X-Hub-Signature": signature})
    assert jira is not None and jira.key == "ABC-1" and jira.body == "Steps"


def test_a_ticket_session_is_keyed_by_its_ticket() -> None:
    session = session_id_for(
        _mission(source="linear_issue"),
        TriggerEvent(source="linear_issue", key="ENG-3", trusted=True),
    )
    assert session.endswith("_eng_3") and session == session_id_for(
        _mission(source="linear_issue"),
        TriggerEvent(source="linear_issue", key="ENG-3", trusted=True),
    )
