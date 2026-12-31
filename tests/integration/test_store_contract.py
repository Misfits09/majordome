"""What each store promises, in memory and on PostgreSQL alike.

The stores of people's sessions and work, of what they allow and of what is spent. A store keeps
its own copy of what it is given: a change made to an object that was read, or written, is stored
only once it is saved, so a forgotten save fails in memory as it would in production. And what one
organization keeps, another neither reads nor removes.
"""

from __future__ import annotations

import os
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from typing import Any

import pytest
from api.db.models import McpServerEntityModel, MissionModel
from api.db.session import DatabaseSessionManager
from api.db.store import PostgresSessionStore
from api.services.answer_feedback import FeedbackStore
from api.services.approval_rules import ApprovalRuleStore, StoredRule
from api.services.artifacts import InMemoryArtifactStore, PostgresArtifactStore
from api.services.compaction import InMemoryCompactionStore, PostgresCompactionStore
from api.services.goals import InMemoryGoalStore, PostgresGoalStore
from api.services.mcp_member_tokens import McpMemberTokenStore
from api.services.model_credentials import ModelCredentialStore, NewCredential
from api.services.proposals import InMemoryProposalStore, PostgresProposalStore
from api.services.queued_messages import QueuedMessageStore
from api.services.run_credentials import RunCredentialStore
from api.services.session_files import InMemorySessionFileStore, PostgresSessionFileStore
from api.services.spend_limits import SpendLimit, SpendLimitStore
from api.services.subagent_runs import InMemorySubagentRunStore, PostgresSubagentRunStore
from api.services.subagent_transcripts import (
    InMemorySubagentTranscriptStore,
    PostgresSubagentTranscriptStore,
)
from api.services.transcript import InMemoryTranscriptStore, PostgresTranscriptStore
from api.services.turn_trace import PROCESS_INSTANCE_ID
from api.services.usage import UsageLedger
from api.services.waits import InMemoryWaitStore, PostgresWaitStore, SessionWait
from api.services.webhook_secrets import WebhookSecretStore
from api.store import InMemorySessionStore

from specifications.interfaces.agent import SubagentRunRecord, SubagentTranscriptRecord
from specifications.interfaces.compaction import CompactionCheckpoint
from specifications.interfaces.llm import ChatMessage, UsageEvent
from specifications.interfaces.proposals import ChangeProposal
from specifications.interfaces.session import (
    SessionArtifact,
    SessionGoal,
    SessionRecord,
    SessionStoreProtocol,
)
from tests.support.rls import TEST_DATABASE_URL, add_row, needs_postgres, new_id, two_orgs


@dataclass
class Tenants:
    """Two organizations with a member and a session each, and the database holding them."""

    db: DatabaseSessionManager | None
    sessions: SessionStoreProtocol
    org: str
    other: str

    @property
    def user(self) -> str:
        return f"u_{self.org}"

    def record(self, session_id: str = "", **fields: Any) -> SessionRecord:
        return SessionRecord(
            session_id or new_id("sess"), self.org, self.user, "Fix the build", **fields
        )

    async def session(self, **fields: Any) -> str:
        record = self.record(**fields)
        await self.sessions.create_session(record)
        return record.session_id


@pytest.fixture(params=["memory", pytest.param("postgres", marks=needs_postgres)])
async def tenants(request: pytest.FixtureRequest) -> AsyncIterator[Tenants]:
    if request.param == "memory":
        yield Tenants(None, InMemorySessionStore(), new_id("org"), new_id("org"))
        return
    db = DatabaseSessionManager(TEST_DATABASE_URL)
    org, other = await two_orgs(db)
    yield Tenants(db, PostgresSessionStore(db), org, other)
    await db.close()


async def test_a_session_is_changed_only_by_saving_it(tenants: Tenants) -> None:
    store = tenants.sessions
    given = tenants.record(
        metadata={"checklist": ["build"]},
        conversation_history=[ChatMessage(role="user", content="go")],
    )
    await store.create_session(given)
    session_id = given.session_id

    async def read() -> SessionRecord:
        found = await store.get_session(session_id, tenants.org)
        assert found is not None
        return found

    given.title = "changed by the writer"
    given.metadata["checklist"].append("deploy")
    held = await read()
    held.title = "changed by a reader"
    held.metadata["checklist"].clear()
    held.conversation_history.clear()
    for listed in await store.list_sessions(tenants.org):
        listed.metadata["checklist"].append("listed")
    page = await store.list_sessions_page(tenants.org)
    page.records[0].title = "changed in a page"

    stored = await read()
    assert (stored.title, stored.metadata["checklist"]) == ("Fix the build", ["build"])
    assert [m.content for m in stored.conversation_history] == ["go"]

    stored.metadata["checklist"].append("test")
    await store.update_session(stored)
    stored.metadata["checklist"].append("never saved")
    assert (await read()).metadata["checklist"] == ["build", "test"]

    changed = await store.mutate_session(
        session_id, tenants.org, lambda r: r.metadata.update(branch="fix")
    )
    assert changed is not None
    changed.metadata.clear()
    assert (await read()).metadata["branch"] == "fix"

    def fails(record: SessionRecord) -> None:
        record.title = "half changed"
        raise RuntimeError("the change stops here")

    with pytest.raises(RuntimeError):
        await store.mutate_session(session_id, tenants.org, fails)
    assert (await read()).title == "Fix the build"


async def test_a_session_is_pinned_by_its_organization_alone(tenants: Tenants) -> None:
    session_id = await tenants.session()

    assert (
        await tenants.sessions.set_session_flags(session_id, tenants.other, is_pinned=True) is None
    )
    assert await tenants.sessions.list_sessions(tenants.other) == []

    found = await tenants.sessions.get_session(session_id, tenants.org)
    assert found is not None and not found.is_pinned


async def test_a_goal_counts_what_is_spent_and_keeps_its_own_copy(tenants: Tenants) -> None:
    store = InMemoryGoalStore() if tenants.db is None else PostgresGoalStore(tenants.db)
    session_id = await tenants.session()
    goal = SessionGoal(
        id=new_id("goal"),
        session_id=session_id,
        tenant_org_id=tenants.org,
        description="Ship",
        max_total_tokens=100,
    )
    await store.create_goal(goal)
    goal.description = "changed by the writer"

    counted, exceeded, _ = await store.record_consumption(session_id, tenants.org, 60, 0.5)
    assert counted is not None and not exceeded
    counted.consumed_tokens = 0
    assert (await store.record_consumption(session_id, tenants.other, 60, 0.5))[0] is None

    held = await store.get_goal(session_id, tenants.org)
    assert held is not None and (held.description, held.consumed_tokens) == ("Ship", 60)
    held.consumed_tokens = 10_000
    _, exceeded, _ = await store.record_consumption(session_id, tenants.org, 60, 0.5)
    assert exceeded, "120 tokens of 100"
    assert await store.get_goal(session_id, tenants.other) is None


async def test_an_artifact_is_changed_only_by_an_update(tenants: Tenants) -> None:
    store = InMemoryArtifactStore() if tenants.db is None else PostgresArtifactStore(tenants.db)
    session_id = await tenants.session()
    given = SessionArtifact(
        id=new_id("art"),
        session_id=session_id,
        tenant_org_id=tenants.org,
        title="Report",
        filename="report.md",
        content="first",
    )
    made = await store.create_artifact(given)
    given.content = "changed by the writer"
    made.content = "changed in what create answered"

    held = await store.get_artifact(session_id, given.id, tenants.org)
    assert held is not None and held.content == "first"
    held.content = "changed by a reader"
    (await store.list_artifacts(session_id, tenants.org))[0].title = "renamed by a reader"
    updated = await store.update_artifact(session_id, given.id, tenants.org, "second")
    assert updated is not None and (updated.version, updated.title) == (2, "Report")

    await store.delete_artifacts(session_id, tenants.other)
    kept = await store.get_artifact(session_id, given.id, tenants.org)
    assert kept is not None and kept.content == "second"
    assert await store.get_artifact(session_id, given.id, tenants.other) is None
    first = await store.get_version(session_id, given.id, tenants.org, 1)
    assert first is not None and first.content == "first"


async def test_a_session_file_belongs_to_its_organization(tenants: Tenants) -> None:
    store = (
        InMemorySessionFileStore() if tenants.db is None else PostgresSessionFileStore(tenants.db)
    )
    session_id = await tenants.session()
    await store.put(session_id, tenants.org, "notes/plan.md", "step one")

    assert await store.get(session_id, tenants.other, "notes/plan.md") is None
    assert await store.list_files(session_id, tenants.other) == []
    assert await store.delete(session_id, tenants.other, "notes/plan.md") is False
    held = await store.get(session_id, tenants.org, "notes/plan.md")
    assert held is not None and held.content == "step one"
    assert await store.delete(session_id, tenants.org, "notes/plan.md") is True
    assert await store.delete(session_id, tenants.org, "notes/plan.md") is False


async def test_the_transcript_is_appended_to_not_edited_through_what_was_read(
    tenants: Tenants,
) -> None:
    store = InMemoryTranscriptStore() if tenants.db is None else PostgresTranscriptStore(tenants.db)
    session_id = await tenants.session()
    said = ChatMessage(role="user", content="go")
    await store.append(session_id, tenants.org, [said])
    said.content = "changed by the writer"

    read = await store.load(session_id, tenants.org)
    read[0].content = "changed by a reader"
    read.clear()

    assert [m.content for m in await store.load(session_id, tenants.org)] == ["go"]
    assert await store.load(session_id, tenants.other) == []


async def test_a_remembered_approval_is_the_members_until_revoked(tenants: Tenants) -> None:
    store = ApprovalRuleStore(tenants.db)
    rule = StoredRule(
        id=new_id("rule"),
        org_id=tenants.org,
        user_id=tenants.user,
        scope="repository",
        tool="bash_exec",
        command="make test",
        repository="acme/api",
        session_id=None,
        created_at=int(time.time()),
    )
    saved = await store.add(rule)
    again = await store.add(replace(rule, id=new_id("rule")))
    assert again.id == saved.id, "one rule for one permission"

    assert await store.revoke(tenants.other, saved.id) is False
    assert await store.get(tenants.other, saved.id) is None
    assert [r.id for r in await store.for_member(tenants.org, tenants.user)] == [saved.id]
    assert await store.revoke(tenants.org, saved.id) is True
    assert await store.for_member(tenants.org, tenants.user) == []
    assert await store.revoke(tenants.org, saved.id) is False


async def test_a_spend_limit_is_changed_by_its_organization_alone(tenants: Tenants) -> None:
    store = SpendLimitStore(tenants.db)
    now = int(time.time())
    made = await store.create(
        SpendLimit(
            id="",
            org_id=tenants.org,
            subject_kind="org",
            subject_id=None,
            member_id=None,
            period="day",
            amount_usd=5.0,
            mode="block",
            warn_at_percent=80,
            is_ceiling=False,
            created_by=tenants.user,
            created_at=now,
            updated_at=now,
        )
    )

    assert await store.update(tenants.other, made.id, amount_usd=1_000.0) is None
    assert await store.delete(tenants.other, made.id) is None
    assert await store.get(tenants.other, made.id) is None
    assert [(x.id, x.amount_usd) for x in await store.list(tenants.org)] == [(made.id, 5.0)]
    changed = await store.update(tenants.org, made.id, amount_usd=7.5)
    assert changed is not None and changed.amount_usd == 7.5
    assert await store.delete(tenants.org, made.id) is not None
    assert await store.list(tenants.org) == []


async def test_spend_is_reported_to_the_organization_that_spent_it(tenants: Tenants) -> None:
    ledger = UsageLedger(tenants.db)
    session_id = await tenants.session()
    spent = UsageEvent(
        org_id=tenants.org,
        user_id=tenants.user,
        model="provider/model",
        prompt_tokens=10,
        completion_tokens=5,
        cost_usd=0.25,
        session_id=session_id,
    )
    await ledger.record(spent)

    mine = await ledger.session_events(tenants.org, session_id)
    assert [(e["model"], e["cost_usd"]) for e in mine] == [("provider/model", 0.25)]
    assert await ledger.session_events(tenants.other, session_id) == []
    assert await ledger.calls_since(tenants.other, 0) == []


async def test_a_provider_key_is_seen_and_removed_by_its_organization_alone(
    tenants: Tenants,
) -> None:
    store = ModelCredentialStore(tenants.db)
    made = await store.create(
        tenants.org, NewCredential("org", None, "anthropic", "sk-ant-invented-0001", label="Main")
    )
    assert "sk-ant-invented-0001" not in repr(made)

    assert await store.get(tenants.other, made.id) is None
    assert await store.delete(tenants.other, made.id) is None
    assert await store.list(tenants.other) == []
    held = await store.get(tenants.org, made.id)
    assert held is not None and held.label == "Main"
    assert await store.delete(tenants.org, made.id) is not None
    assert await store.get(tenants.org, made.id) is None


async def test_a_webhook_secret_is_one_organizations(tenants: Tenants) -> None:
    store = WebhookSecretStore(tenants.db)
    secret = await store.rotate(tenants.org, tenants.user)

    assert await store.secret(tenants.org) == secret
    assert await store.secret(tenants.other) is None
    assert await store.delete(tenants.other) is False
    assert await store.delete(tenants.org) is True
    assert await store.secret(tenants.org) is None


async def test_a_delegated_run_is_supervised_by_its_lease(tenants: Tenants) -> None:
    admin = DatabaseSessionManager(os.environ["ADMIN_DATABASE_URL"]) if tenants.db else None
    store = PostgresSubagentRunStore(tenants.db) if tenants.db else InMemorySubagentRunStore()
    # The sweep reads every organization, which only the schema's owner may.
    sweeper = PostgresSubagentRunStore(admin) if admin else store
    session_id = await tenants.session()
    now = int(time.time())
    run = SubagentRunRecord(
        id=new_id("run"),
        org_id=tenants.org,
        session_id=session_id,
        subagent_id=new_id("sub"),
        role="worker",
        task="Fix",
        status="running",
        created_at=now,
    )
    await store.save_run(run)
    run.task = "changed by the writer"

    held = await store.get_run(tenants.org, session_id, run.subagent_id)
    assert held is not None and held.task == "Fix"
    held.status = "completed"
    assert [r.status for r in await store.list_active(tenants.org, session_id)] == ["running"]
    assert await store.get_run(tenants.other, session_id, run.subagent_id) is None
    assert await store.list_active(tenants.other, session_id) == []

    async def lost(at: int) -> list[str]:
        claimed = await sweeper.claim_expired(new_id("replica"), at, at + 60)
        return [r.id for r in claimed if r.id == run.id]

    # Saved under the lease of the process that saved it.
    later = now + 10_000
    assert await sweeper.renew_leases(PROCESS_INSTANCE_ID, later + 60) >= 1
    assert await lost(later) == [], "its replica still renews the lease"
    assert await lost(later + 120) == [run.id]
    assert await lost(later + 120) == [], "settled once"
    assert await store.list_active(tenants.org, session_id) == []
    await sweeper.renew_leases(PROCESS_INSTANCE_ID, later + 500)
    ended = await store.get_run(tenants.org, session_id, run.subagent_id)
    assert ended is not None and (ended.status, ended.lease_expires_at) == ("failed", 0)
    if admin:
        await admin.close()


async def test_a_wait_is_claimed_once_and_changed_only_by_the_store(tenants: Tenants) -> None:
    store = InMemoryWaitStore() if tenants.db is None else PostgresWaitStore(tenants.db)
    session_id = await tenants.session()
    now = int(time.time())
    given = SessionWait(new_id("wait"), session_id, tenants.org, "time", "60", now + 60)
    await store.create_wait(given)
    given.status = "completed"

    held = await store.get_wait(session_id, given.id, tenants.org)
    assert held is not None and held.status == "waiting"
    held.status = "cancelled"
    (await store.list_active_waits(session_id, tenants.org))[0].metadata["x"] = 1

    assert not await store.claim_wait(session_id, given.id, tenants.other)
    assert await store.claim_wait(session_id, given.id, tenants.org)
    assert not await store.claim_wait(session_id, given.id, tenants.org), "one turn wakes"
    assert await store.resolve_wait(session_id, given.id, tenants.other) is None
    [claimed] = await store.list_active_waits(session_id, tenants.org)
    assert (claimed.status, claimed.metadata) == ("claimed", {})


async def test_a_proposed_change_is_decided_once_by_its_organization(tenants: Tenants) -> None:
    store = InMemoryProposalStore() if tenants.db is None else PostgresProposalStore(tenants.db)
    given = ChangeProposal(
        id=new_id("prop"),
        org_id=tenants.org,
        agent_id="default",
        target_kind="instructions",
        target_id="default",
        target_name="Majordome",
        summary="Be brief",
        rationale="Asked twice",
        base_content="old",
        proposed_content="new",
    )
    await store.create(given)
    given.proposed_content = "changed by the writer"
    held = await store.get(tenants.org, given.id)
    assert held is not None and held.proposed_content == "new"
    held.status = "approved"

    assert await store.get(tenants.other, given.id) is None
    assert not await store.claim(tenants.other, given.id, tenants.user)
    assert await store.claim(tenants.org, given.id, tenants.user)
    assert not await store.claim(tenants.org, given.id, "another"), "one decision at a time"

    async def decide(org: str) -> ChangeProposal | None:
        return await store.decide(
            org,
            given.id,
            status="rejected",
            decided_by=tenants.user,
            note="no",
            applied_content=None,
        )

    assert await decide(tenants.other) is None
    decided = await decide(tenants.org)
    assert decided is not None and decided.status == "rejected"
    assert await decide(tenants.org) is None


async def test_the_summaries_of_a_conversation_are_read_in_its_order(tenants: Tenants) -> None:
    store = InMemoryCompactionStore() if tenants.db is None else PostgresCompactionStore(tenants.db)
    session_id = await tenants.session()

    def at(seq: int, summary: str) -> CompactionCheckpoint:
        kept = [ChatMessage(role="user", content=summary)]
        return CompactionCheckpoint(
            new_id("cmp"), session_id, tenants.org, seq, summary, kept, 100, 10, int(time.time())
        )

    given = at(20, "later")
    await store.record_compaction(given)
    given.compacted_messages.clear()
    await store.record_compaction(at(10, "earlier"))
    await store.record_compaction(at(20, "later, made again"))

    latest = await store.get_latest_compaction(session_id, tenants.org)
    assert latest is not None and latest.summary == "later, made again"
    latest.summary = "changed by the reader"
    listed = await store.list_compactions(session_id, tenants.org)
    assert [c.summary for c in listed] == ["earlier", "later, made again"]
    assert await store.list_compactions(session_id, tenants.other) == []
    await store.delete_compactions(session_id, tenants.other)
    assert len(await store.list_compactions(session_id, tenants.org)) == 2


async def test_a_childs_transcript_is_its_organizations_and_saved_to_change(
    tenants: Tenants,
) -> None:
    store = (
        InMemorySubagentTranscriptStore()
        if tenants.db is None
        else PostgresSubagentTranscriptStore(tenants.db)
    )
    session_id = await tenants.session()

    def made(sub: str, at: int) -> SubagentTranscriptRecord:
        return SubagentTranscriptRecord(
            id=new_id("tr"),
            session_id=session_id,
            org_id=tenants.org,
            subagent_id=sub,
            role="worker",
            task="Fix",
            summary="done",
            status="completed",
            turns_taken=1,
            tool_calls_count=0,
            duration_ms=1,
            tokens=1,
            cost_usd=0.0,
            changed_files=[],
            artefacts=[],
            messages=[{"role": "user", "content": "Fix"}],
            created_at=at,
        )

    second, first = made(new_id("sub"), 200), made(new_id("sub"), 100)
    await store.save_transcript(second)
    second.messages.append({"role": "assistant", "content": "unsaved"})
    await store.save_transcript(first)

    held = await store.get_transcript(session_id, second.subagent_id, tenants.org)
    assert held is not None and len(held.messages) == 1
    held.summary = "changed by the reader"
    listed = await store.list_transcripts(session_id, tenants.org)
    assert [(t.subagent_id, t.summary) for t in listed] == [
        (first.subagent_id, "done"),
        (second.subagent_id, "done"),
    ]
    assert await store.get_transcript(session_id, first.subagent_id, tenants.other) is None
    assert await store.list_transcripts(session_id, tenants.other) == []


async def test_a_members_mcp_tokens_are_theirs_in_their_organization(tenants: Tenants) -> None:
    server = new_id("mcp")
    if tenants.db:
        row = McpServerEntityModel(
            id=server, org_id=tenants.org, name=server, endpoint_or_command="https://mcp.invalid"
        )
        await add_row(tenants.db, tenants.org, row)
    store = McpMemberTokenStore(tenants.db)
    given = {"access_token": "invented-access", "client": {"id": "invented-client"}}
    await store.put(tenants.org, server, tenants.user, given)

    given["client"]["id"] = "changed after saving"
    read = await store.get(tenants.org, server, tenants.user)
    assert read is not None
    read["client"]["id"] = "changed after reading"
    (every,) = await store.all_for_server(tenants.org, server)
    every["client"]["id"] = "changed after listing"

    held = await store.get(tenants.org, server, tenants.user)
    assert held is not None and held["client"]["id"] == "invented-client"
    assert await store.get(tenants.other, server, tenants.user) is None
    assert await store.all_for_server(tenants.other, server) == []
    assert await store.connected_servers(tenants.other, tenants.user) == set()
    assert not await store.delete(tenants.other, server, tenants.user)
    assert await store.delete_for_server(tenants.other, server) == 0
    assert await store.connected_servers(tenants.org, tenants.user) == {server}


async def test_the_credentials_of_a_run_are_moved_and_erased_by_its_organization_alone(
    tenants: Tenants,
) -> None:
    store = RunCredentialStore(tenants.db)
    mission, run, later = new_id("mis"), new_id("run"), new_id("run")
    if tenants.db:
        row = MissionModel(
            id=mission,
            org_id=tenants.org,
            user_id=tenants.user,
            name=mission,
            created_at=1,
            updated_at=1,
        )
        await add_row(tenants.db, tenants.org, row)
    sealed: dict[str, Any] = {"values": {"DEPLOY_TOKEN": "invented-sealed-value"}}
    await store.put(tenants.org, mission, run, sealed)

    sealed["values"]["DEPLOY_TOKEN"] = "changed after saving"
    (await store.get(tenants.org, run))["values"].clear()
    await store.move(tenants.other, run, later)
    await store.delete(tenants.other, run)

    assert await store.get(tenants.other, run) == {}
    assert await store.get(tenants.org, run) == {
        "values": {"DEPLOY_TOKEN": "invented-sealed-value"}
    }
    await store.move(tenants.org, run, later)
    assert await store.get(tenants.org, run) == {}
    assert await store.get(tenants.org, later) != {}
    await store.delete(tenants.org, later)
    assert await store.get(tenants.org, later) == {}


async def test_a_message_waits_for_a_turn_in_its_organization_alone(tenants: Tenants) -> None:
    store = QueuedMessageStore(tenants.db)
    session_id, message_id = await tenants.session(), new_id("msg")
    limits: dict[str, Any] = {"overlay": {"mode": "read"}}
    await store.add(
        tenants.org, session_id, message_id, "and the tests", "queue", tenants.user, limits
    )
    again = await store.add(
        tenants.org, session_id, message_id, "sent twice", "queue", tenants.user
    )
    assert again is None

    limits["overlay"]["mode"] = "changed after saving"
    (listed,) = await store.pending(tenants.org, session_id)
    assert listed.limits is not None
    listed.limits["overlay"]["mode"] = "changed after listing"

    (kept,) = await store.pending(tenants.org, session_id)
    assert kept.content == "and the tests" and kept.limits == {"overlay": {"mode": "read"}}
    assert await store.pending(tenants.other, session_id) == []
    assert not await store.cancel(tenants.other, session_id, message_id)
    assert await store.cancel(tenants.org, session_id, message_id)
    assert await store.pending(tenants.org, session_id) == []
    assert not await store.cancel(tenants.org, session_id, message_id)


async def test_a_rating_is_replaced_and_read_by_its_organization_alone(tenants: Tenants) -> None:
    store = FeedbackStore(tenants.db)
    session_id = await tenants.session(
        conversation_history=[ChatMessage(role="user", content="Fix the build")]
    )
    record = await tenants.sessions.get_session(session_id, tenant_org_id=tenants.org)
    assert record is not None
    await store.rate(record, tenants.user, 1, "down", "wrong file")
    await store.rate(record, tenants.user, 1, "up", "fixed since")

    (mine,) = await store.mine(tenants.org, session_id, tenants.user)
    assert (mine.rating, mine.comment) == ("up", "fixed since")
    assert [f.session_id for f in await store.export(tenants.org)] == [session_id]
    assert await store.mine(tenants.other, session_id, tenants.user) == []
    assert await store.export(tenants.other) == []
