"""A session's transcript and steering, a mission's runs, and the routes a platform calls on itself,
through the application, with a caller each one lets in and one it refuses."""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest
from api.auth.session_manager import SESSION_COOKIE_NAME, create_session_token
from api.main import app
from api.services import shutdown
from api.services.goals import SessionGoal
from api.services.waits import SessionWait
from fastapi.testclient import TestClient
from sqlalchemy import text
from starlette.websockets import WebSocketDisconnect

from specifications.interfaces.llm import ChatMessage
from specifications.interfaces.session import GoalStatus, SessionRecord
from tests.support.real_app import Tenant, anonymous_is_refused, tenant

__all__ = ["tenant"]


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The application started with the deterministic model, so that a turn can run."""
    monkeypatch.setenv("MAJORDOME_MODEL_STUB", "deterministic")
    with TestClient(app) as running:
        yield running


def _until(found: Any, seconds: float = 15.0) -> Any:
    deadline = time.monotonic() + seconds
    while not (result := found()):
        assert time.monotonic() < deadline, "it never happened"
        time.sleep(0.05)
    return result


def _record(client: TestClient, tenant: Tenant, session_id: str) -> SessionRecord:
    record: SessionRecord = tenant.run(
        client, lambda: app.state.session_store.get_session(session_id, tenant_org_id=tenant.org)
    )
    return record


def _said(*contents: str) -> list[ChatMessage]:
    return [
        ChatMessage(role="user" if at % 2 == 0 else "assistant", content=content)
        for at, content in enumerate(contents)
    ]


def test_a_reader_pages_and_searches_the_transcript_of_a_session(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = tenant.session(client)
    said = _said("Where is the Heron module?", "In packages.", "Thanks")

    def spoken(record: SessionRecord) -> None:
        record.conversation_history = said

    tenant.run(
        client, lambda: app.state.session_store.mutate_session(session_id, tenant.org, spoken)
    )
    messages = f"/v1/sessions/{session_id}/messages"
    search = f"/v1/sessions/{session_id}/search?q=heron"

    anonymous_is_refused(client, monkeypatch, ("GET", messages), ("GET", search))
    for path in (messages, search):
        assert client.get(path, headers=tenant.colleague).status_code == 403

    page = client.get(f"{messages}?limit=2", headers=tenant.owner).json()
    assert [m["content"] for m in page["messages"]] == ["In packages.", "Thanks"]
    (match,) = client.get(search, headers=tenant.demoted).json()["matches"]
    assert match["index"] == 0


def test_those_who_work_in_a_session_stop_its_goal_and_waits_and_compact_it(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = tenant.session(client)
    # What compaction summarizes is the durable transcript a turn would have written.
    said = _said(*[f"Step {n} of the migration" for n in range(12)])
    transcript = app.state.orchestrator.conversations.transcript_store
    tenant.run(client, lambda: transcript.append(session_id, tenant.org, said))
    goal = SessionGoal(
        id=f"goal_{session_id}",
        session_id=session_id,
        tenant_org_id=tenant.org,
        description="Finish the migration",
    )
    wait = SessionWait(
        id=f"wait_{session_id}",
        session_id=session_id,
        tenant_org_id=tenant.org,
        kind="time",
        target="3600",
        deadline=int(time.time()) + 3600,
    )
    tenant.run(client, lambda: app.state.goal_store.create_goal(goal))
    tenant.run(client, lambda: app.state.wait_store.create_wait(wait))
    base = f"/v1/sessions/{session_id}"
    reads = [f"{base}/goals", f"{base}/waits", f"{base}/compactions"]
    writes = [f"{base}/goals/cancel", f"{base}/waits/{wait.id}/cancel", f"{base}/compact"]

    anonymous_is_refused(
        client, monkeypatch, *[("GET", p) for p in reads], *[("POST", p) for p in writes]
    )
    for path in reads:
        assert client.get(path, headers=tenant.colleague).status_code == 403, path
    for path in writes:
        for who in (tenant.colleague, tenant.demoted):
            assert client.post(path, headers=who).status_code == 403, path

    held = client.get(f"{base}/goals", headers=tenant.owner).json()
    assert held["description"] == "Finish the migration" and held["status"] == "active"
    (pending,) = client.get(f"{base}/waits", headers=tenant.owner).json()
    assert pending["id"] == wait.id
    assert client.get(f"{base}/compactions", headers=tenant.owner).json() == []

    for path in writes[:2]:
        assert client.post(path, headers=tenant.owner).status_code == 200, path
    compacted = client.post(writes[2], headers=tenant.owner).json()
    assert compacted["status"] == "compacted", compacted

    kept = tenant.run(client, lambda: app.state.goal_store.get_goal(session_id, tenant.org))
    assert kept.status == GoalStatus.CANCELLED
    assert client.get(f"{base}/waits", headers=tenant.owner).json() == []
    (compaction,) = client.get(f"{base}/compactions", headers=tenant.owner).json()
    assert compaction["session_id"] == session_id


def test_a_proposed_plan_is_decided_by_who_works_in_the_session(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = tenant.session(client)
    started = client.post(
        f"/v1/sessions/{session_id}/turns",
        json={"prompt": '[stub:call exit_plan_mode {"summary": "Add the missing test"}]'},
        headers=tenant.owner,
    )
    assert started.status_code == 200, started.text

    def asked() -> str:
        events, _ = app.state.event_bus.replay_since(session_id, 0)
        return next(
            (e.payload["action_id"] for e in events if e.event_type == "approval_required"), ""
        )

    action_id = _until(asked)
    decision = f"/v1/sessions/{session_id}/plan/decision"
    rejection = {"action_id": action_id, "approved": False, "feedback": "Test the refusal too"}
    anonymous_is_refused(client, monkeypatch, ("POST", decision))
    for who in (tenant.colleague, tenant.demoted):
        assert client.post(decision, json=rejection, headers=who).status_code == 403
    assert "plan_decision" not in (_record(client, tenant, session_id).metadata or {})

    decided = client.post(decision, json=rejection, headers=tenant.owner)
    assert decided.status_code == 200 and decided.json()["approved"] is False, decided.text
    kept = _record(client, tenant, session_id).metadata["plan_decision"]
    assert kept["feedback"] == "Test the refusal too" and kept["approved"] is False


def test_who_may_edit_an_agent_rejects_a_change_it_proposed(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = client.post(
        "/v1/agents",
        json={
            "id": f"analyst-{tenant.org}",
            "name": "Analyst",
            "role_title": "Analyst",
            "system_prompt": "Answer in English.",
            "scope": "org",
            "proposes_changes": True,
        },
        headers=tenant.admin,
    )
    assert created.status_code in (200, 201), created.text
    change = {"old_text": "English", "new_text": "French", "summary": "Switch language"}
    seeded = client.post(
        f"/v1/dev/agents/{created.json()['id']}/proposals", json=change, headers=tenant.owner
    )
    assert seeded.status_code == 200, seeded.text

    (proposal,) = client.get("/v1/proposals", headers=tenant.admin).json()["proposals"]
    reject = f"/v1/proposals/{proposal['id']}/reject"

    anonymous_is_refused(client, monkeypatch, ("POST", reject))
    assert client.post(reject, json={}, headers=tenant.colleague).status_code == 404
    rejected = client.post(reject, json={"note": "Keep English"}, headers=tenant.admin)
    assert rejected.status_code == 200, rejected.text
    kept = client.get(f"/v1/proposals/{proposal['id']}", headers=tenant.admin).json()
    assert kept["status"] == "rejected" and kept["base_content"] == "Answer in English."


def _mission(client: TestClient, tenant: Tenant, **fields: Any) -> dict[str, Any]:
    body = {"name": "Assess", "scope": "org", "instructions": "Assess the change.", **fields}
    created = client.post("/v1/missions", json=body, headers=tenant.admin)
    assert created.status_code == 200, created.text
    mission: dict[str, Any] = created.json()
    return mission


def test_a_run_is_stopped_and_run_again_by_who_manages_the_mission(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    delayed = {"source": "webhook", "delay_minutes": 30, "access": {"mode": "url_secret"}}
    mission = _mission(client, tenant, triggers=[{"source": "api"}, delayed])
    base = f"/v1/missions/{mission['id']}"
    address = f"{mission['inbound_path']}/{mission['inbound_url_secret']}"
    waiting = f"{base}/runs/{client.post(address, json={}).json()['run_id']}"
    first = client.post(f"{base}/run", json={}, headers=tenant.admin).json()["run_id"]
    done = f"{base}/runs/{first}"

    def over() -> bool:
        run = client.get(done, headers=tenant.admin).json()
        return run["status"] not in ("running", "paused", "scheduled")

    _until(over)
    validate = "/v1/missions/validate"
    anonymous_is_refused(
        client,
        monkeypatch,
        ("GET", done),
        ("POST", f"{waiting}/cancel"),
        ("POST", f"{done}/rerun"),
        ("POST", validate),
    )
    assert client.post(validate, json={"name": "x"}, headers=tenant.viewer).status_code == 403
    checked = client.post(validate, json={"name": "x", "agent_id": "no-such"}, headers=tenant.owner)
    assert [p["field"] for p in checked.json()["problems"]] == ["agent_id"]

    # An organization's mission is everyone's to see, not to stop or to run.
    assert client.get(waiting, headers=tenant.colleague).json()["status"] == "scheduled"
    for refused in (f"{waiting}/cancel", f"{done}/rerun"):
        assert client.post(refused, headers=tenant.colleague).status_code == 403
    assert client.get(waiting, headers=tenant.admin).json()["status"] == "scheduled"

    cancelled = client.post(f"{waiting}/cancel", headers=tenant.admin)
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
    again = client.post(f"{done}/rerun", headers=tenant.admin)
    assert again.status_code == 200 and again.json()["run_id"] != first, again.text
    assert client.get(f"{base}/runs/{again.json()['run_id']}", headers=tenant.admin).is_success


def test_a_program_with_the_address_opens_a_live_run_and_connects_to_it(
    client: TestClient, tenant: Tenant
) -> None:
    trigger = {"source": "live", "access": {"mode": "url_secret"}}
    mission = _mission(client, tenant, triggers=[trigger], deliveries=[{"kind": "caller"}])
    address = f"{mission['live_path']}/{mission['inbound_url_secret']}"
    assert client.post(f"{mission['live_path']}/invented-secret", json={}).status_code == 401
    opened = client.post(address, json={"input": {"job": 7}})
    assert opened.status_code == 201, opened.text
    connect = opened.json()["connect_path"]

    with client.websocket_connect(connect) as stranger:
        stranger.send_json({"type": "start", "ticket": "invented-ticket"})
        with pytest.raises(WebSocketDisconnect) as refused:
            while True:
                stranger.receive_json()
    assert refused.value.code >= 4000

    with client.websocket_connect(connect) as caller:
        caller.send_json({"type": "start", "ticket": opened.json()["ticket"]})
        while (frame := caller.receive_json())["type"] != "started":
            pass
    assert frame["run_id"] == opened.json()["run_id"]
    run = f"/v1/missions/{mission['id']}/runs/{frame['run_id']}"
    assert client.get(run, headers=tenant.admin).status_code == 200


def test_an_administrator_cleans_up_only_what_nobody_uses(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    cleanup = "/v1/sessions/cleanup"
    in_use, forgotten = tenant.session(client), tenant.session(client)
    portal = client.portal
    assert portal is not None

    async def age() -> None:
        store = app.state.session_store
        if (manager := getattr(store, "manager", None)) is None:
            store._sessions[forgotten].updated_at -= 40 * 86_400
            return
        async with manager.session(tenant_org_id=tenant.org) as session:
            await session.execute(
                text("UPDATE sessions SET updated_at = updated_at - 40 * 86400 WHERE id = :s"),
                {"s": forgotten},
            )

    portal.call(age)
    anonymous_is_refused(client, monkeypatch, ("POST", cleanup))
    month = {"idle_days": 30}
    assert client.post(cleanup, json=month, headers=tenant.owner).status_code == 403
    assert client.post(cleanup, headers=tenant.admin).status_code == 422, "it says what goes"
    assert client.post(cleanup, json={"idle_days": 0}, headers=tenant.admin).status_code == 422
    assert client.get(f"/v1/sessions/{forgotten}", headers=tenant.owner).status_code == 200

    cleaned = client.post(cleanup, json=month, headers=tenant.admin)

    assert cleaned.status_code == 200 and cleaned.json()["cleaned_sessions"] == 1, cleaned.text
    assert client.get(f"/v1/sessions/{forgotten}", headers=tenant.owner).status_code == 404
    assert client.get(f"/v1/sessions/{in_use}", headers=tenant.owner).status_code == 200


def test_signing_out_ends_the_browsers_session(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Signing out is anyone's: it only forgets the cookie of the browser that asks."""
    tenant.session(client)  # makes the owner a member of the organization
    for name in ("DEV_AUTH_BYPASS", "MAJORDOME_TRUST_PROXY_HEADERS", "MAJORDOME_DEV_LOGIN"):
        monkeypatch.delenv(name, raising=False)
    client.cookies.set(
        SESSION_COOKIE_NAME,
        create_session_token(tenant.user("owner"), tenant.org),
        domain="testserver.local",
        path="/",
    )
    assert client.get("/v1/sessions").status_code == 200

    assert client.post("/api/auth/logout").status_code == 200
    assert SESSION_COOKIE_NAME not in client.cookies
    assert client.get("/v1/sessions").status_code == 401


def test_only_the_operator_takes_a_replica_out_of_service(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "invented-drain-token-0000000000"
    session_id = tenant.session(client)
    monkeypatch.setenv("MAJORDOME_DRAIN_TOKEN", token)
    try:
        assert client.post("/v1/drain").status_code == 403
        assert client.get("/v1/ready").status_code == 200

        drained = client.post("/v1/drain", headers={"Authorization": f"Bearer {token}"})
        assert drained.status_code == 200, drained.text
        assert client.get("/v1/ready").status_code == 503
        refused = client.post(
            f"/v1/sessions/{session_id}/turns", json={"prompt": "Go"}, headers=tenant.owner
        )
        assert refused.status_code == 503 and refused.headers["Retry-After"]
        kept = tenant.run(client, lambda: app.state.session_store.get_session(session_id))
        assert kept.conversation_history == [], "refused, so its sender keeps the message"
    finally:
        app.state.draining = False
        shutdown.reset_for_tests()
