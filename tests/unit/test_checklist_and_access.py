"""Tests for the agent task checklist tool and per-user session access control."""

from typing import Any

import pytest
from agent_core.tools.registry import ToolRegistry
from api.main import app
from fastapi.testclient import TestClient

from specifications.interfaces.sandbox import ExecResult


@pytest.mark.asyncio
async def test_update_task_checklist_invokes_plan_callback() -> None:
    registry = ToolRegistry()
    received: list[list[dict[str, Any]]] = []
    registry.set_plan_callback(received.append)

    tasks = [
        {"id": "1", "title": "Read code", "status": "completed"},
        {"id": "2", "title": "Write tests", "status": "in_progress"},
    ]
    result = await registry.call_tool("update_task_checklist", {"tasks": tasks})

    assert received == [tasks]
    assert "1/2" in result
    assert "update_task_checklist" in {t.name for t in registry.get_tool_definitions()}


def _headers(user: str, role: str = "developer") -> dict[str, str]:
    return {"X-Tenant-User-Id": user, "X-User-Role": role}


def test_sessions_are_private_by_default_and_shareable() -> None:
    with TestClient(app) as client:
        created = client.post("/v1/sessions", json={"title": "private"}, headers=_headers("alice"))
        assert created.status_code == 200
        session_id = created.json()["session_id"]

        assert client.get(f"/v1/sessions/{session_id}", headers=_headers("bob")).status_code == 403
        listed = client.get("/v1/sessions", headers=_headers("bob")).json()
        assert session_id not in {s["session_id"] for s in listed}

        denied_share = client.post(
            f"/v1/sessions/{session_id}/share",
            json={"is_shared": True},
            headers=_headers("bob"),
        )
        assert denied_share.status_code == 403

        shared = client.post(
            f"/v1/sessions/{session_id}/share",
            json={"is_shared": True},
            headers=_headers("alice"),
        )
        assert shared.status_code == 200
        assert client.get(f"/v1/sessions/{session_id}", headers=_headers("bob")).status_code == 200

        assert (
            client.delete(f"/v1/sessions/{session_id}", headers=_headers("bob")).status_code == 403
        )
        assert (
            client.delete(f"/v1/sessions/{session_id}", headers=_headers("alice")).status_code
            == 200
        )


def test_readonly_role_cannot_write() -> None:
    with TestClient(app) as client:
        created = client.post("/v1/sessions", json={"title": "ro"}, headers=_headers("carol"))
        session_id = created.json()["session_id"]
        client.post(
            f"/v1/sessions/{session_id}/share",
            json={"is_shared": True},
            headers=_headers("carol"),
        )
        reader = _headers("dave", "readonly")
        assert client.get(f"/v1/sessions/{session_id}", headers=reader).status_code == 200
        patch = client.patch(f"/v1/sessions/{session_id}", json={"title": "x"}, headers=reader)
        assert patch.status_code == 403
        assert client.post("/v1/sessions", json={}, headers=reader).status_code == 403


def test_org_settings_role_permissions() -> None:
    with TestClient(app) as client:
        # Owner role can view and update org settings
        owner_headers = {
            "X-Tenant-Org-Id": "test_org",
            "X-Tenant-User-Id": "boss",
            "X-User-Role": "owner",
        }
        get_res = client.get("/v1/admin/settings/general", headers=owner_headers)
        assert get_res.status_code == 200

        put_res = client.put(
            "/v1/admin/settings/general",
            json={"config": {"max_turns": 25}, "locked_keys": []},
            headers=owner_headers,
        )
        assert put_res.status_code == 200

        # Regular user role cannot view or update org settings
        user_headers = {
            "X-Tenant-Org-Id": "test_org",
            "X-Tenant-User-Id": "regular",
            "X-User-Role": "user",
        }
        assert client.get("/v1/admin/settings/general", headers=user_headers).status_code == 403
        assert (
            client.put(
                "/v1/admin/settings/general",
                json={"config": {"max_turns": 5}, "locked_keys": []},
                headers=user_headers,
            ).status_code
            == 403
        )


def test_plan_markdown_roundtrip() -> None:
    from agent_core.checklist import parse_plan_markdown, tasks_to_plan_markdown

    tasks = [
        {"id": "1", "title": "Explore codebase", "status": "completed"},
        {"id": "2", "title": "Implement feature", "status": "in_progress"},
        {"id": "3", "title": "Write unit tests", "status": "pending"},
        {"id": "4", "title": "Legacy approach", "status": "failed"},
    ]
    md = tasks_to_plan_markdown(tasks)
    assert "- [x] Explore codebase" in md
    assert "- [ ] Implement feature (in progress)" in md
    assert "- [ ] Write unit tests" in md
    assert "- [ ] Legacy approach (failed)" in md

    parsed = parse_plan_markdown(md)
    assert len(parsed) == 4
    assert parsed[0]["title"] == "Explore codebase"
    assert parsed[0]["status"] == "completed"
    assert parsed[1]["title"] == "Implement feature"
    assert parsed[1]["status"] == "in_progress"
    assert parsed[2]["title"] == "Write unit tests"
    assert parsed[2]["status"] == "pending"
    assert parsed[3]["title"] == "Legacy approach"
    assert parsed[3]["status"] == "failed"


@pytest.mark.asyncio
async def test_update_task_checklist_syncs_to_sandbox_plan_md() -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from agent_core.context import ExecutionContext, current_execution_ctx

    driver = AsyncMock()
    driver.exec_command = AsyncMock(return_value=ExecResult(0, "", "", 1))
    driver.write_file = AsyncMock()
    registry = ToolRegistry(driver=driver, session_id="s1")

    tasks = [
        {"id": "1", "title": "Setup database", "status": "completed"},
        {"id": "2", "title": "Run migrations", "status": "in_progress"},
    ]
    ctx = ExecutionContext(
        session_id="s1",
        event_queue=asyncio.Queue(),
        parent_model="test-model",
    )
    token = current_execution_ctx.set(ctx)
    try:
        await registry.call_tool("update_task_checklist", {"tasks": tasks})
        driver.write_file.assert_called_once()
        kwargs = driver.write_file.call_args.kwargs
        assert kwargs["session_id"] == "s1"
        assert ".majordome/PLAN.md" in kwargs["path"]
        assert "- [x] Setup database" in kwargs["content"]
        assert "- [ ] Run migrations (in progress)" in kwargs["content"]
    finally:
        current_execution_ctx.reset(token)
