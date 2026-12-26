"""The periodic MCP refresh asks remote servers without holding a database transaction."""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any

import pytest
from api.bootstrap import background
from api.db.models import McpServerEntityModel, OrganizationModel
from api.db.session import DatabaseSessionManager
from sqlalchemy import text

ADMIN_DB_URL = os.getenv("ADMIN_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(not ADMIN_DB_URL, reason="ADMIN_DATABASE_URL not configured")


async def test_a_server_that_does_not_answer_holds_no_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = DatabaseSessionManager(ADMIN_DB_URL)
    org, server_id = f"org_mcp_{uuid.uuid4().hex[:8]}", f"mcp_{uuid.uuid4().hex[:8]}"
    async with admin.session() as session:
        session.add(OrganizationModel(id=org, name=org, slug=org))
    async with admin.session() as session:
        session.add(
            McpServerEntityModel(
                id=server_id,
                org_id=org,
                name="slow",
                transport="http",
                endpoint_or_command="https://slow.test",
            )
        )
    asked, answer = asyncio.Event(), asyncio.Event()

    async def probe(**kwargs: Any) -> tuple[str, list[dict[str, Any]], str | None]:
        if kwargs["org_id"] != org:
            raise RuntimeError("another test's server")
        asked.set()
        await answer.wait()
        return "connected", [{"name": "search"}], None

    monkeypatch.setattr(background, "probe_and_fetch_tools", probe)
    refresh = asyncio.create_task(background._refresh_remote_mcp_servers(admin, None))  # type: ignore[arg-type]
    try:
        await asyncio.wait_for(asked.wait(), 5)
        async with admin.session() as session:
            idle = await session.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE state = 'idle in transaction' AND datname = current_database()"
                )
            )
        assert idle == 0
        answer.set()
        await asyncio.wait_for(refresh, 5)
        async with admin.session() as session:
            stored = await session.get(McpServerEntityModel, server_id)
            assert stored is not None and stored.status == "connected"
            assert stored.tools == [{"name": "search"}]
    finally:
        answer.set()
        refresh.cancel()
        async with admin.session() as session:
            await session.execute(text("DELETE FROM organizations WHERE id = :id"), {"id": org})
        await admin.close()
