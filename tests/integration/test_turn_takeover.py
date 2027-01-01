"""What becomes of a turn when its server stops, is replaced or only seems dead: nothing a person
sent is lost or run twice, and nothing they stopped goes on. Real turns, real PostgreSQL."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from agent_core.turn_context import is_context_note
from api.bootstrap import background
from api.bootstrap.background import _wake_for_waits, take_over_lost_turns
from api.db.models import SessionQueuedMessageModel, TurnTraceModel
from api.db.store import TurnTraceStore
from api.services import shutdown
from api.services.accepted_turns import (
    AcceptedTurnStore,
    live_accepted,
    reclaim_orphans,
    renew_accepted,
)
from api.services.queued_messages import (
    QueuedMessageStore,
    hold_for_running_turn,
    stranded_sessions,
    turn_running,
)
from api.services.turn_resume import resume_interrupted_turns
from api.services.turn_trace import (
    LEASE_TTL_SECONDS,
    beat_turn_leases,
    recover_interrupted_turns,
)
from api.services.waits import SessionWait
from api.turns.tasks import start_queued_turns
from sqlalchemy import select, update

from specifications.interfaces.agent import TurnOverlay
from specifications.interfaces.session import SessionRecord
from tests.support.replicas import (
    ADMIN_DB_URL,
    TEST_DB_URL,
    Deployment,
    Model,
    Replica,
    eventually,
)

pytestmark = pytest.mark.skipif(not (TEST_DB_URL and ADMIN_DB_URL), reason="needs PostgreSQL")

SLOW = ("call", "bash_exec", {"command": "slow terraform apply"})
SLOW_COMMAND = "slow terraform apply"


@pytest.fixture
async def deployment() -> AsyncIterator[Deployment]:
    opened = await Deployment(postgres=True).open()
    with opened.recording_webhooks():
        yield opened
    opened.driver.release.set()
    opened.model.hold.set()
    await opened.close()


async def _rows(deployment: Deployment, model: Any) -> list[Any]:
    assert deployment.db is not None
    async with deployment.db.session(tenant_org_id=deployment.org) as session:
        found = await session.execute(
            select(model).where(model.session_id == deployment.session_id)
        )
        return list(found.scalars())


async def _statuses(deployment: Deployment) -> list[str]:
    traces = await _rows(deployment, TurnTraceModel)
    # Two may start in the same second; the one that was carried on is the earlier.
    return [
        t.status
        for t in sorted(traces, key=lambda t: (t.started_at, t.continued_by is None, t.turn_index))
    ]


async def _sweep(replica: Replica) -> None:
    """The queued messages sweeper of a replica."""
    d = replica.deployment
    for org, session_id in await stranded_sessions(d.admin):
        if org == d.org:
            await start_queued_turns(replica.app, org, session_id)


async def _age(deployment: Deployment) -> None:
    """Nobody has renewed what was accepted for the session for an hour."""
    assert deployment.admin is not None
    async with deployment.admin.session() as session:
        await session.execute(
            update(SessionQueuedMessageModel)
            .where(SessionQueuedMessageModel.session_id == deployment.session_id)
            .values(owner_seen_at=int(time.time()) - 3600)
        )


async def _running(deployment: Deployment, replica: Replica, prompt: str) -> asyncio.Task[None]:
    turn = await replica.send(prompt)
    await asyncio.wait_for(deployment.driver.running.wait(), 5)
    return turn


# -- a Stop outlives the process -------------------------------------------------------------


@pytest.mark.parametrize("found", ["still running", "interrupted already"])
async def test_what_a_person_stopped_is_not_taken_up_after_a_restart(
    deployment: Deployment, found: str
) -> None:
    deployment.model = Model(SLOW, ("call", "bash_exec", {"command": "echo more"}))
    a, b = Replica(deployment, "a"), Replica(deployment, "b")
    assert deployment.admin is not None
    with a.acting():
        turn = await _running(deployment, a, "Apply it")
        a.dies()
    with b.acting():
        if found == "interrupted already":
            await recover_interrupted_turns(deployment.admin)
        await b.stop()  # From the page, now served by ``b``: ``a`` hears nothing.
        await b.takes_over()
        await asyncio.sleep(0.2)
        assert await _statuses(deployment) == ["cancelled"]
        assert len(deployment.model.work) == 1, "nothing more ran"
    with a.acting():  # It was not dead after all: it learns of the Stop before its answer.
        deployment.driver.release.set()
        await asyncio.wait_for(turn, 10)
    assert await _statuses(deployment) == ["cancelled"]
    assert deployment.endings() == ["cancelled"]


async def test_a_replica_that_did_not_hear_the_stop_reads_it_with_its_lease(
    deployment: Deployment,
) -> None:
    deployment.model = Model(SLOW)
    a, b = Replica(deployment, "a"), Replica(deployment, "b")
    with a.acting():
        turn = await _running(deployment, a, "Apply it")
        await b.stop()
        await beat_turn_leases(deployment.admin)
        await asyncio.wait_for(turn, 10)
    assert deployment.endings() == ["cancelled"] and await _statuses(deployment) == ["cancelled"]


# -- the server is killed ----------------------------------------------------------------------


async def test_a_command_running_when_the_server_was_killed_is_named_to_the_next_turn(
    deployment: Deployment,
) -> None:
    deployment.model = Model(
        ("calls", [("file_write", {"path": "a.txt", "content": "x"}), SLOW[1:]])
    )
    a, b = Replica(deployment, "a"), Replica(deployment, "b")
    with a.acting():
        turn = await _running(deployment, a, "Apply it")

        async def file_written() -> bool:
            return any(m.role == "tool" for m in await deployment.log())

        await eventually(file_written)
        a.dies()
    with b.acting():
        assert deployment.admin is not None
        await hold_for_running_turn(
            session_store=deployment.store,
            orchestrator=b.orchestrator,
            event_bus=deployment.bus,
            db_mgr=deployment.db,
            org_id=deployment.org,
            session_id=deployment.session_id,
            prompt="and tell me when",
            delivery="queue",
            message_id="m-when",
            author_user_id=f"user_{deployment.org}",
            overlay=None,
        )
        await b.takes_over()
        await deployment.ended(1)

        conversation = deployment.model.last_conversation()
        notices = [m.content or "" for m in deployment.model.work[-1].messages if m.role == "user"]
        assert any(SLOW_COMMAND in text for text in notices), "the interrupted command is named"
        assert conversation[-1] == ("user", "and tell me when"), "it joins the resumed turn"
        assert deployment.driver.commands().count(SLOW_COMMAND) == 1, "and not repeated"
        log = await deployment.log()
        (step,) = [m for m in log if m.tool_calls]
        assert {c["id"] for c in step.tool_calls or []} == {
            m.tool_call_id for m in log if m.role == "tool"
        }
    with a.acting():  # Only slow: what it says now is about work another turn has carried on.
        written = len(await deployment.log())
        deployment.driver.release.set()
        await asyncio.wait_for(turn, 10)
        assert await _statuses(deployment) == ["interrupted", "completed"]
        assert deployment.endings() == ["completed"], "one answer"
        assert (await deployment.said()).count("All done.") == 1
        assert len(await deployment.log()) == written


async def test_a_slow_replica_that_comes_back_in_time_keeps_its_turn(
    deployment: Deployment,
) -> None:
    deployment.model = Model(SLOW)
    a, b = Replica(deployment, "a"), Replica(deployment, "b")
    with a.acting():
        turn = await _running(deployment, a, "Apply it")
    assert deployment.admin is not None
    with b.acting():
        # Its lease expired and ``b`` claimed the turn, which waits for the session's lock.
        async with b.locks.lock(deployment.session_id):
            await b.takes_over()
            with a.acting():
                deployment.driver.release.set()
                await asyncio.wait_for(turn, 10)
        await asyncio.sleep(0.3)
        records = AcceptedTurnStore(deployment.db)
        assert not await records.has_work(deployment.org, deployment.session_id)
        assert not await turn_running(
            deployment.store,
            b.orchestrator,
            deployment.db,
            deployment.org,
            deployment.session_id,
        ), "the next message starts a turn"
        assert not live_accepted
    assert deployment.endings() == ["completed"] and await _statuses(deployment) == ["completed"]
    assert await deployment.said() == ["All done."]


async def test_a_resume_that_waits_for_long_stays_with_the_replica_that_claimed_it(
    deployment: Deployment,
) -> None:
    deployment.model = Model(SLOW)
    a, b, c = (Replica(deployment, name) for name in "abc")
    assert deployment.admin is not None
    with a.acting():
        await _running(deployment, a, "Apply it")
        a.dies()
    with b.acting():
        async with b.locks.lock(deployment.session_id):
            await b.takes_over()
            await _age(deployment)
            await renew_accepted(deployment.admin)
            with c.acting():
                silent_since = int(time.time()) - LEASE_TTL_SECONDS
                assert await reclaim_orphans(deployment.admin, silent_since) == []
        await deployment.ended(1)
    assert deployment.endings() == ["completed"]
    assert await _statuses(deployment) == ["interrupted", "completed"]


async def test_a_replica_replaced_while_it_prepared_says_nothing_about_the_turn(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    from api.turns import runner

    deployment.model = Model(SLOW)
    a, b = Replica(deployment, "a"), Replica(deployment, "b")
    preparing, back = asyncio.Event(), asyncio.Event()
    build = runner.build_system_prompt

    async def slowly(*args: Any, **choices: Any) -> Any:
        preparing.set()
        await back.wait()
        return await build(*args, **choices)

    with a.acting():
        with monkeypatch.context() as patched:
            patched.setattr(runner, "build_system_prompt", slowly)
            silent = await a.send("Apply it", message_id="m1")
            await asyncio.wait_for(preparing.wait(), 5)
            a.dies()
    with b.acting():
        await b.takes_over()
        await asyncio.wait_for(deployment.driver.running.wait(), 5)
    with a.acting():
        back.set()
        await asyncio.wait_for(silent, 10)
        assert (await deployment.session()).is_processing, "``b`` still works"
    with b.acting():
        deployment.driver.release.set()
        await deployment.ended(1)
        await b.takes_over()
    assert deployment.endings() == ["completed"] and await _statuses(deployment) == ["completed"]
    history = (await deployment.session()).conversation_history
    assert [m.role for m in history] == ["user", "assistant"], "no note of a restart or a Stop"
    log = [m for m in await deployment.log() if not is_context_note(m)]
    assert [m.role for m in log] == ["user", "assistant", "tool", "assistant"]
    assert "done" in (log[2].content or ""), "the command's own result"


# -- the lock of the conversation is lost ----------------------------------------------------------


def _lock_lost_to_a_peer(turn: asyncio.Task[None]) -> None:
    """What ``ClusterSessionLocks`` does to the turn that held a lock another process now has."""
    shutdown.mark_taken_over(turn)
    turn.cancel()


async def test_a_turn_that_lost_its_lock_is_not_one_a_person_stopped(
    deployment: Deployment,
) -> None:
    deployment.model = Model(SLOW)
    a = Replica(deployment, "a")
    with a.acting():
        turn = await _running(deployment, a, "Apply it")
        later = await a.send("And then the docs", message_id="m2")
        _lock_lost_to_a_peer(turn)
        await asyncio.wait({turn}, timeout=10)
        await asyncio.wait_for(later, 10)
    assert deployment.endings() == ["completed"], "the message behind it ran, unstopped"
    assert sorted(await _statuses(deployment)) == ["completed", "interrupted"]
    assert await deployment.said("user") == ["Apply it", "And then the docs"]
    assert not any("stopped" in (m.content or "") for m in await deployment.log())


async def test_a_turn_that_lost_its_lock_writes_nothing_more_in_the_conversation(
    deployment: Deployment,
) -> None:
    deployment.model = Model(SLOW)
    a = Replica(deployment, "a")
    with a.acting():
        turn = await _running(deployment, a, "Apply it")
        before = await deployment.log()
        _lock_lost_to_a_peer(turn)
        await asyncio.wait({turn}, timeout=10)
    assert before and await deployment.log() == before, "the log is the peer's to write"


async def test_a_turn_that_lost_its_lock_before_it_began_runs_afterwards(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    from api.turns import runner

    deployment.model = Model(SLOW)
    a, b = Replica(deployment, "a"), Replica(deployment, "b")
    preparing, never = asyncio.Event(), asyncio.Event()

    async def blocked(*_: Any, **__: Any) -> Any:
        preparing.set()
        await never.wait()

    with a.acting():
        with monkeypatch.context() as patched:
            patched.setattr(runner, "build_system_prompt", blocked)
            turn = await a.send("Do it")
            await asyncio.wait_for(preparing.wait(), 5)
        with b.acting():
            peers = await _running(deployment, b, "Apply it")
        _lock_lost_to_a_peer(turn)
        await asyncio.wait({turn}, timeout=10)
        assert (await deployment.session()).is_processing, "``b`` still works"
    with b.acting():
        deployment.driver.release.set()
        await asyncio.wait_for(peers, 10)
        await _sweep(b)
        await deployment.ended(2)
    assert deployment.endings() == ["completed", "completed"]
    asked = [text for role, text in deployment.model.last_conversation() if role == "user"]
    assert asked == ["Apply it", "Do it"], "neither lost nor asked twice"


# -- accepted, not begun -------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["message", "files", "wait", "resume"])
async def test_a_turn_accepted_by_a_server_that_died_before_it_began_runs_once(
    deployment: Deployment, path: str
) -> None:
    if path == "resume":
        deployment.model = Model(SLOW)
    a, b = Replica(deployment, "a"), Replica(deployment, "b")
    assert deployment.db is not None and deployment.admin is not None
    waits = a.state.wait_store
    if path == "resume":
        with (dead := Replica(deployment, "z")).acting():
            first = await _running(deployment, dead, "Apply it")
            dead.dies()
    with a.acting():
        async with a.locks.lock(deployment.session_id):
            if path == "message":
                turn: Any = await a.send("Do it", message_id="m1")
            elif path == "files":
                turn = await a.send(
                    "Look at this",
                    message_id="m1",
                    attachment_ids=["file_1"],
                    model="openai/gpt-5",
                    reasoning_effort="high",
                )
            elif path == "wait":
                wait = SessionWait(
                    id=f"w1_{deployment.session_id}",
                    session_id=deployment.session_id,
                    tenant_org_id=deployment.org,
                    kind="time",
                    target="10 minutes",
                    status="claimed",
                    deadline=int(time.time()),
                )
                await waits.create_wait(wait)
                turn = None
                await _wake_for_waits(a.app, [wait])
            else:
                await a.takes_over()
                turn = None
            a.dies()
            pending = [t for t in asyncio.all_tasks() if "run_guarded_turn" in repr(t)]
            for task in pending:
                if path != "resume" or task is not first:
                    # Killed, not cancelled: it gives nothing back.
                    task.cancel()
                    with pytest.MonkeyPatch.context() as patched:
                        patched.setattr("api.turns.runner.TurnRunner.give_back", _nothing)
                        await asyncio.wait({task})
            assert turn is None or turn.cancelled()
    begun = len(deployment.model.work)
    with b.acting():
        if path == "wait":
            assert (
                await waits.get_wait(
                    deployment.session_id, f"w1_{deployment.session_id}", deployment.org
                )
            ).status == ("completed")
        await b.takes_over()
        await deployment.ended(1)
        await b.takes_over()
        await _sweep(b)
        await asyncio.sleep(0.2)
    assert deployment.endings() == ["completed"], "exactly once"
    assert len(deployment.model.work) == begun + 1
    if path in ("message", "files"):
        assert await deployment.said("user") == ["Do it" if path == "message" else "Look at this"]
    if path == "files":
        request = deployment.model.work[-1]
        assert request.model == "openai/gpt-5" and request.reasoning_effort == "high"


async def _nothing(*_: Any) -> None:
    return None


async def test_a_message_sent_twice_by_its_client_runs_once(deployment: Deployment) -> None:
    from api.turns.tasks import start_turn

    a, b = Replica(deployment, "a"), Replica(deployment, "b")
    for replica in (a, b, a):
        with replica.acting():
            turn = await start_turn(
                replica.state, deployment.session_id, "Pay the invoice", message_id="same"
            )
            if turn is not None:
                await turn
    assert await deployment.said("user") == ["Pay the invoice"]


async def test_a_message_with_files_waits_for_the_turn_where_everyone_sees_it(
    deployment: Deployment,
) -> None:
    from api.services.accepted_turns import TurnChoices

    deployment.model = Model(SLOW)
    a = Replica(deployment, "a")
    with a.acting():
        await _running(deployment, a, "Apply it")
        held = await hold_for_running_turn(
            session_store=deployment.store,
            orchestrator=a.orchestrator,
            event_bus=deployment.bus,
            db_mgr=deployment.db,
            org_id=deployment.org,
            session_id=deployment.session_id,
            prompt="See the screenshot",
            delivery="steer",
            message_id="m-shot",
            author_user_id=f"user_{deployment.org}",
            overlay=None,
            choices=TurnChoices.of(attachment_ids=["file_1"]),
        )
        assert held is not None and held.delivery == "queue"
        store = QueuedMessageStore(deployment.db)
        (listed,) = await store.pending(deployment.org, deployment.session_id)
        assert listed.id == "m-shot" and listed.choices.attachment_ids == ("file_1",)
        assert await store.cancel(deployment.org, deployment.session_id, "m-shot")
        deployment.driver.release.set()
        await deployment.ended(1)
        await asyncio.sleep(0.1)
    assert await deployment.said("user") == ["Apply it"], "withdrawn"


async def test_a_turn_this_server_could_neither_run_nor_give_back_is_found_again(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = Replica(deployment, "a")
    assert deployment.db is not None and deployment.admin is not None

    async def away(*_: Any, **__: Any) -> Any:
        raise ConnectionError("the database is away")

    with a.acting():
        with monkeypatch.context() as patched:
            patched.setattr("api.services.accepted_turns.AcceptedTurnStore.standing", away)
            turn = await a.send("Do it")
            with pytest.raises(ConnectionError):
                await turn
        assert not live_accepted
        await _age(deployment)
        await take_over_lost_turns(a.app, deployment.db, deployment.admin)
        await _sweep(a)
        await deployment.ended(1)
    assert await deployment.said("user") == ["Do it"]


async def test_a_kept_message_whose_turn_could_not_start_is_tried_again(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    from api.turns import tasks

    a = Replica(deployment, "a")

    async def away(*_: Any, **__: Any) -> Any:
        raise ConnectionError("the database is away")

    with a.acting():
        shutdown.begin_shutdown()
        await (await a.send("Do it"))
        shutdown.reset_for_tests()
        with monkeypatch.context() as patched:
            patched.setattr(tasks, "queued_overlay", away)
            await _sweep(a)
        assert not live_accepted
        await _sweep(a)
        await deployment.ended(1)
    assert await deployment.said("user") == ["Do it"]


# -- a rollout -----------------------------------------------------------------------------------


async def test_a_draining_replica_starts_nothing_and_the_next_one_runs_it_all(
    deployment: Deployment,
) -> None:
    deployment.model = Model(SLOW)
    a, b = Replica(deployment, "a"), Replica(deployment, "b")
    with a.acting():
        running = await _running(deployment, a, "Apply it")
        await hold_for_running_turn(
            session_store=deployment.store,
            orchestrator=a.orchestrator,
            event_bus=deployment.bus,
            db_mgr=deployment.db,
            org_id=deployment.org,
            session_id=deployment.session_id,
            prompt="Then the notes",
            delivery="queue",
            message_id="m-notes",
            author_user_id=f"user_{deployment.org}",
            overlay=TurnOverlay(),
        )
        shutdown.begin_shutdown()
        event = await a.send("A pull request was merged.")
        deployment.driver.release.set()
        await asyncio.wait_for(asyncio.gather(running, event), 10)
        assert deployment.endings() == ["completed"], "the running turn ends, nothing starts"
        assert await _statuses(deployment) == ["completed"]
        kept = await _rows(deployment, SessionQueuedMessageModel)
        assert [r.startable_at is not None for r in kept if r.status == "pending"] == [True, True]
    shutdown.reset_for_tests()
    with b.acting():
        await _sweep(b)
        await deployment.ended(3)
    said = "\n".join(await deployment.said("user"))
    assert "Then the notes" in said and "A pull request was merged." in said


async def test_the_next_start_runs_what_a_dead_replica_kept_and_leaves_a_busy_session_alone(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    deployment.model = Model(SLOW)
    busy = f"{deployment.session_id}_busy"
    await deployment.store.create_session(
        SessionRecord(
            session_id=busy,
            tenant_org_id=deployment.org,
            tenant_user_id=f"user_{deployment.org}",
            title="Busy",
        )
    )
    other, starting = Replica(deployment, "c"), Replica(deployment, "b")
    assert deployment.db is not None and deployment.admin is not None
    store = QueuedMessageStore(deployment.db)
    with other.acting():
        running = await other.send("Apply it", session_id=busy)
        await asyncio.wait_for(deployment.driver.running.wait(), 5)
        # Kept a while ago: by a replica that died with no turn running, and behind the running one.
        for session_id, text in ((deployment.session_id, "Do it"), (busy, "Then this")):
            await store.add(deployment.org, session_id, "", text, "queue", f"user_{deployment.org}")
    async with deployment.admin.session() as session:
        await session.execute(
            update(SessionQueuedMessageModel)
            .where(SessionQueuedMessageModel.status == "pending")
            .values(created_at=(int(time.time()) - 3600) * 1000)
        )

    monkeypatch.setattr(background, "QUEUED_SWEEP_SECONDS", 0.05)
    services = background.BackgroundServices(starting.app, SimpleNamespace())  # type: ignore[arg-type]
    with starting.acting():
        services._start_queued_messages_sweeper(deployment.admin)
        try:
            await deployment.ended(1)
            await asyncio.sleep(0.3)  # several more rounds
            assert await deployment.said("user") == ["Do it"]
            waiting = await store.pending(deployment.org, busy)
            assert [m.content for m in waiting] == ["Then this"], "left to the running turn"
            assert not running.done()
        finally:
            await services.stop()
    deployment.driver.release.set()
    await asyncio.wait_for(running, 10)


async def test_a_turn_cut_while_it_prepared_leaves_no_trace_to_resume(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    from api.turns import runner

    a, b = Replica(deployment, "a"), Replica(deployment, "b")
    preparing, never = asyncio.Event(), asyncio.Event()

    async def blocked(*_: Any, **__: Any) -> Any:
        preparing.set()
        await never.wait()

    with a.acting():
        with monkeypatch.context() as patched:
            patched.setattr(runner, "build_system_prompt", blocked)
            turn = await a.send("Do it")
            await asyncio.wait_for(preparing.wait(), 5)
            shutdown.begin_shutdown()
            turn.cancel()
            await asyncio.wait({turn})
        assert await _statuses(deployment) == []
    shutdown.reset_for_tests()
    with b.acting():
        await _sweep(b)
        await deployment.ended(1)
    assert deployment.endings() == ["completed"]
    assert await deployment.said("user") == ["Do it"], "shown once"
    asked = [text for role, text in deployment.model.last_conversation() if role == "user"]
    assert asked == ["Do it"], "a fresh turn, not a resumed one"


async def test_two_replicas_that_claim_at_once_resume_a_turn_once(deployment: Deployment) -> None:
    deployment.model = Model(SLOW)
    a = Replica(deployment, "a")
    assert deployment.admin is not None
    with a.acting():
        turn = await _running(deployment, a, "Apply it")
        a.dies()
    await recover_interrupted_turns(deployment.admin)
    claimed: list[str] = []

    async def collect(found: Any) -> None:
        claimed.append(found.trace_id)

    await asyncio.gather(
        *(resume_interrupted_turns(deployment.admin, deployment.db, collect) for _ in range(3))
    )
    traces = await TurnTraceStore(deployment.db).list_for_session(  # type: ignore[arg-type]
        deployment.session_id, deployment.org
    )
    assert claimed == [traces[0].id]
    deployment.driver.release.set()
    with a.acting():
        await asyncio.wait_for(turn, 10)


async def test_a_message_steering_from_another_replica_reaches_the_running_turn(
    deployment: Deployment,
) -> None:
    deployment.model = Model(SLOW)
    a, b = Replica(deployment, "a"), Replica(deployment, "b")
    with a.acting():
        turn = await _running(deployment, a, "Apply it")
    with b.acting():
        held = await hold_for_running_turn(
            session_store=deployment.store,
            orchestrator=b.orchestrator,
            event_bus=deployment.bus,
            db_mgr=deployment.db,
            org_id=deployment.org,
            session_id=deployment.session_id,
            prompt="Use staging instead",
            delivery="steer",
            message_id="m-steer",
            author_user_id=f"user_{deployment.org}",
            overlay=None,
        )
    assert held is not None and held.delivery == "steer"
    with a.acting():
        deployment.driver.release.set()
        await asyncio.wait_for(turn, 10)

    read = [m.content for m in deployment.model.work[-1].messages if m.role == "user"]
    assert read.count("Use staging instead") == 1
    assert deployment.endings() == ["completed"], "no second turn for it"
