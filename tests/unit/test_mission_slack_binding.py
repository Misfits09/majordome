"""A mission bound to a Slack channel: only from the channel itself, kept by every save, and a
bound private channel receives everything its runs report."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from api.main import app
from api.services import mission_delivery
from api.services.mission_delivery import DeliveryError
from api.services.mission_runs import _for_this_run, _new_session
from api.services.missions import MissionStore
from api.services.slack_mission_binding import bind_mission
from fastapi.testclient import TestClient

from specifications.interfaces.automation import SlackBinding, TriggerEvent
from specifications.interfaces.session import SLACK_BINDINGS_KEY

ORG = "binding_org"
OWNER = {"X-Tenant-Org-Id": ORG, "X-Tenant-User-Id": "owner", "X-User-Role": "member"}
OTHER = {**OWNER, "X-Tenant-User-Id": "other"}
BODY: dict[str, Any] = {
    "name": "Incident digest",
    "instructions": "Summarise the incidents",
    "triggers": [{"source": "schedule", "schedule": "0 8 * * 1"}],
}
PRIVATE = SlackBinding(channel="G_INCIDENTS", bot_id="bot1", name="incidents", private=True)
OUTAGES = SlackBinding(channel="G_OUTAGES", bot_id="bot1", name="outages", private=True)
REPORTS = SlackBinding(channel="C_REPORTS", bot_id="bot1", name="reports")


@pytest.fixture
def client() -> Any:
    with TestClient(app) as c:
        app.state.db_manager = None
        app.state.mission_store = MissionStore(None)
        yield c


def test_saving_a_mission_neither_binds_it_nor_drops_a_binding_made_meanwhile(
    client: TestClient,
) -> None:
    store: MissionStore = app.state.mission_store
    created = client.post(
        "/v1/missions", json={**BODY, "slack_bindings": [{"channel": "G_X", "bot_id": "b"}]},
        headers=OWNER,
    )  # fmt: skip
    assert created.status_code == 200, created.text
    mission = created.json()
    assert mission["slack_bindings"] == [], "a binding is made only from the channel"

    # Bound from Slack while the cockpit still shows the unbound mission...
    import asyncio

    asyncio.run(store.change_bindings(ORG, mission["id"], lambda _: (PRIVATE, REPORTS)))
    saved = client.put(
        f"/v1/missions/{mission['id']}", json={**BODY, "name": "Renamed"}, headers=OWNER
    )
    assert saved.status_code == 200, saved.text
    # ...the save keeps it.
    assert [b["channel"] for b in saved.json()["slack_bindings"]] == ["G_INCIDENTS", "C_REPORTS"]

    one = f"/v1/missions/{mission['id']}/slack-bindings/G_INCIDENTS"
    assert client.delete(one, headers=OTHER).status_code == 404
    unbound = client.delete(one, headers=OWNER)
    assert unbound.status_code == 200
    assert [b["channel"] for b in unbound.json()["slack_bindings"]] == ["C_REPORTS"]


@pytest.mark.asyncio
async def test_only_a_manager_binds_from_the_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    from api.services import slack_mission_binding

    from specifications.interfaces.ownership import Viewer
    from tests.unit.test_missions import _mission

    store = MissionStore(None)
    # An organization's mission: every member sees it, only administrators change it.
    mission = await store.create(replace(_mission(org_id=ORG), scope="org", user_id=None), {})

    async def principal(_db: Any, _org: str, member: str) -> Any:
        return SimpleNamespace(viewer=Viewer(user_id=member, is_org_admin=member == "admin"))

    monkeypatch.setattr(slack_mission_binding, "principal_for", principal)

    refused = await bind_mission(None, store, ORG, "member", mission.id, PRIVATE, True)
    assert "may not change" in refused
    assert (await store.get(ORG, mission.id)).slack_bindings == ()  # type: ignore[union-attr]

    bound = await bind_mission(None, store, ORG, "admin", mission.id, PRIVATE, True)
    assert "bound to <#G_INCIDENTS>" in bound and "private" in bound
    kept = (await store.get(ORG, mission.id)).slack_bindings  # type: ignore[union-attr]
    assert [(b.channel, b.bound_by) for b in kept] == [("G_INCIDENTS", "admin")]

    # A second channel, to report in: both are kept, and the reply says where reports may go.
    second = await bind_mission(None, store, ORG, "admin", mission.id, REPORTS, True)
    assert "only to its bound channels: <#G_INCIDENTS>, <#C_REPORTS>" in second
    other_bot = SlackBinding(channel="C_ELSE", bot_id="bot2")
    assert "another bot" in await bind_mission(
        None, store, ORG, "admin", mission.id, other_bot, True
    )
    assert "already bound" in await bind_mission(
        None, store, ORG, "admin", mission.id, REPORTS, True
    )

    assert "may not change" in await bind_mission(
        None, store, ORG, "member", mission.id, PRIVATE, False
    )
    left = await bind_mission(None, store, ORG, "admin", mission.id, PRIVATE, False)
    assert "no longer reads <#G_INCIDENTS>" in left and "still reads <#C_REPORTS>" in left
    kept = (await store.get(ORG, mission.id)).slack_bindings  # type: ignore[union-attr]
    assert [b.channel for b in kept] == ["C_REPORTS"]


@pytest.mark.asyncio
async def test_a_run_reads_the_binding_of_its_mission_now() -> None:
    from dataclasses import replace

    from tests.unit.test_missions import _mission

    event = TriggerEvent(source="schedule")
    bound = replace(_mission(), id="m1", slack_bindings=(PRIVATE, REPORTS))
    record = _new_session("s1", bound, event, "owner", "run1")
    assert [b["channel"] for b in record.metadata[SLACK_BINDINGS_KEY]] == [
        "G_INCIDENTS",
        "C_REPORTS",
    ]

    # Unbound before the next run of the same session: that run reads them no more.
    _for_this_run(replace(bound, slack_bindings=()), event, "run2")(record)
    assert SLACK_BINDINGS_KEY not in record.metadata


@pytest.mark.asyncio
async def test_a_mission_reading_private_channels_reports_only_in_its_bound_channels() -> None:
    from tests.unit.test_missions import _mission

    store = MissionStore(None)
    mission = await store.create(_mission(org_id=ORG), {})
    await store.change_bindings(ORG, mission.id, lambda _: (PRIVATE, OUTAGES, REPORTS))
    posted: list[str] = []

    class _Bot:
        bot = SimpleNamespace(id="bot1")

        async def post_mission_report(self, **kwargs: Any) -> bool:
            posted.append(kwargs["channel_id"])
            return True

    fake = SimpleNamespace(
        state=SimpleNamespace(
            mission_store=store,
            db_manager=None,
            slack_bot_manager=SimpleNamespace(for_org=lambda _org: [_Bot()]),
        )
    )

    def payload(channel: str) -> dict[str, Any]:
        return {
            "target": {"channel": channel, "bot_id": "bot1"},
            "mission": {"id": mission.id, "name": mission.name},
            "run": {"session_id": "s1"},
            "output": {"text": "Two incidents."},
        }

    with pytest.raises(DeliveryError, match="private channel"):
        await mission_delivery._send_chat(fake, ORG, payload("C_GENERAL"))  # type: ignore[arg-type]
    await mission_delivery._send_chat(fake, ORG, payload("C_REPORTS"))  # type: ignore[arg-type]
    assert posted == ["C_REPORTS"]


@pytest.mark.asyncio
async def test_a_reports_files_are_kept_when_delivered_and_posted_after_the_sandbox_is_gone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from api.services import attachments
    from api.services.attachments import AttachmentService
    from api.services.mission_delivery import accept_output
    from api.services.mission_records import OUTPUT_KEY, SCHEMA_KEY

    from specifications.interfaces.automation import Delivery, delivery_schema
    from specifications.interfaces.session import SessionRecord
    from tests.unit.test_missions import _Store

    monkeypatch.setenv(attachments.ATTACHMENTS_DIR_ENV, str(tmp_path))
    workspace = {"/workspace/out/chart.png": b"\x89PNG chart"}

    async def sandbox_read(_driver: Any, _session: str, path: str) -> bytes:
        if path not in workspace:
            raise FileNotFoundError(f"File not found in sandbox: {path}")
        return workspace[path]

    monkeypatch.setattr(mission_delivery, "read_bytes", sandbox_read)
    record = SessionRecord(
        session_id="s1",
        tenant_org_id=ORG,
        tenant_user_id="owner",
        title="t",
        metadata={SCHEMA_KEY: delivery_schema((Delivery("chat", channel="C1"),))},
    )
    posted: list[Any] = []

    class _Bot:
        bot = SimpleNamespace(id="bot1")

        async def post_mission_report(self, **kwargs: Any) -> bool:
            posted.append(kwargs["files"])
            return True

    app = SimpleNamespace(
        state=SimpleNamespace(
            session_store=_Store(record),
            mission_store=MissionStore(None),
            db_manager=None,
            sandbox_driver=object(),
            attachment_service=AttachmentService(None, None),
            slack_bot_manager=SimpleNamespace(for_org=lambda _org: [_Bot()]),
        )
    )
    missing = {"chat": {"text": "Weekly", "files": ["/workspace/out/nope.png"]}}
    refused = await accept_output(app, ORG, "s1", missing)  # type: ignore[arg-type]
    assert refused.startswith("Rejected:") and "nope.png" in refused
    assert OUTPUT_KEY not in record.metadata

    kept = {"chat": {"text": "Weekly", "files": ["/workspace/out/chart.png"]}}
    assert (await accept_output(app, ORG, "s1", kept)).startswith("Result received")  # type: ignore[arg-type]
    workspace.clear()  # the run ended and its sandbox went away

    chat = record.metadata[OUTPUT_KEY]["output"]["chat"]
    await mission_delivery._send_chat(
        app,  # type: ignore[arg-type]
        ORG,
        {
            "target": {"channel": "C1", "bot_id": "bot1"},
            "mission": {"id": "m_gone", "name": "Weekly"},
            "run": {"session_id": "s1"},
            "output": chat,
        },
    )
    assert posted == [[("chart.png", b"\x89PNG chart")]]
