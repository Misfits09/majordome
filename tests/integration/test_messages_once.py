"""A message a person sends is run and shown once, however often and wherever it arrives."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from api.main import app
from api.models import FILES_ONLY_MESSAGE
from api.services.accepted_turns import AcceptedTurnStore
from api.turns.tasks import start_turn

from specifications.interfaces.llm import ChatMessage
from tests.integration.test_rewind import HEADERS, ORG, Platform, platform

__all__ = ["platform"]


async def _settled(platform: Platform, answers: int) -> list[dict[str, Any]]:
    for _ in range(400):
        history = (await platform.session())["conversation_history"]
        if sum(m["role"] == "assistant" for m in history) >= answers:
            return list(history)
        await asyncio.sleep(0.02)
    raise AssertionError("the turn did not end")


async def test_a_creation_sent_again_makes_one_session_and_runs_its_message_once(
    platform: Platform,
) -> None:
    body = {"initial_prompt": "build it", "message_id": "msg-first"}
    platform.model.final_text = "Built."

    replies = await asyncio.gather(
        *(platform.http.post("/v1/sessions", json=body, headers=HEADERS) for _ in range(4))
    )
    again = await platform.http.post("/v1/sessions", json=body, headers=HEADERS)

    assert [r.status_code for r in (*replies, again)] == [200] * 5, again.text
    (platform.session_id,) = {r.json()["session_id"] for r in (*replies, again)}
    history = await _settled(platform, 1)
    await asyncio.sleep(0.2)
    assert [(m["role"], m["message_id"]) for m in history] == [
        ("user", "msg-first"),
        ("assistant", None),
    ]
    assert len([r for r in platform.model.requests if r.tools]) == 1

    colleague = {**HEADERS, "X-Tenant-User-Id": "colleague"}
    theirs = await platform.http.post("/v1/sessions", json=body, headers=colleague)
    assert theirs.json()["session_id"] != platform.session_id, "an id is its sender's own"


async def test_an_id_another_conversation_uses_still_runs_its_message_once(
    platform: Platform,
) -> None:
    turns = f"/v1/sessions/{platform.session_id}/turns"
    platform.model.final_text = "Done."
    await platform.http.post(turns, json={"prompt": "hello", "message_id": "1"}, headers=HEADERS)
    await _settled(platform, 1)

    body = {"initial_prompt": "build it", "message_id": "1"}
    for _ in range(3):
        created = await platform.http.post("/v1/sessions", json=body, headers=HEADERS)
        platform.session_id = created.json()["session_id"]
        await _settled(platform, 1)
        await asyncio.sleep(0.2)
    assert [m["role"] for m in await _settled(platform, 1)] == ["user", "assistant"]


async def test_a_session_made_by_a_server_that_stopped_before_its_turn_gets_it_on_the_next_try(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = {"initial_prompt": "build it", "message_id": "msg-cut"}
    real = AcceptedTurnStore.accept

    async def dies(*args: Any, **kwargs: Any) -> Any:
        raise ConnectionError("the server stopped")

    monkeypatch.setattr(AcceptedTurnStore, "accept", dies)
    with pytest.raises(ConnectionError):
        await platform.http.post("/v1/sessions", json=body, headers=HEADERS)
    monkeypatch.setattr(AcceptedTurnStore, "accept", real)

    platform.model.final_text = "Built."
    created = await platform.http.post("/v1/sessions", json=body, headers=HEADERS)

    platform.session_id = created.json()["session_id"]
    assert [m["role"] for m in await _settled(platform, 1)] == ["user", "assistant"]


@pytest.mark.parametrize("stored_id", ["msg-1", None], ids=["today", "before ids were kept"])
async def test_the_same_words_sent_again_after_an_interruption_are_a_turn_of_their_own(
    platform: Platform, stored_id: str | None
) -> None:
    """The page counts what the person sent; a server that counts fewer refuses their next edit."""

    def interrupted(record: Any) -> None:
        record.conversation_history.append(
            ChatMessage("user", "go on", author_user_id="dev_user", message_id=stored_id)
        )

    await app.state.session_store.mutate_session(platform.session_id, ORG, interrupted)
    platform.model.final_text = "Done."

    async def run(message_id: str) -> None:
        turn = await start_turn(
            app.state,
            platform.session_id,
            "go on",
            message_id=message_id,
            author_user_id="dev_user",
        )
        assert turn is not None
        await turn

    # The interrupted message itself, started afresh by another replica: it is there already.
    await run("msg-1")
    assert await platform.questions() == ["go on"]
    # Said again: another message, shown and counted as one.
    await run("msg-2")
    await run("msg-3")
    assert await platform.questions() == ["go on"] * 3
    rewound = await platform.rewind(2, expected_turns=3)
    assert rewound.status_code == 200, rewound.text


async def test_words_the_agent_just_said_are_recorded_when_a_person_says_them(
    platform: Platform,
) -> None:
    await platform.turn("one")
    platform.model.final_text = "Understood."
    turn = await start_turn(app.state, platform.session_id, "Answer to: one")
    assert turn is not None
    await turn
    assert await platform.questions() == ["one", "Answer to: one"]


async def test_a_message_made_only_of_files_reaches_the_agent_with_them(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, preparing, seen = app.state.attachment_service, asyncio.Event(), asyncio.Event()
    read = service.build_ref

    async def slowly(record: Any) -> Any:
        preparing.set()
        await seen.wait()
        return await read(record)

    monkeypatch.setattr(service, "build_ref", slowly)
    uploaded = await platform.http.post(
        f"/v1/sessions/{platform.session_id}/attachments",
        files={"file": ("notes.txt", b"the notes", "text/plain")},
        headers=HEADERS,
    )
    turns = f"/v1/sessions/{platform.session_id}/turns"
    platform.model.final_text = "Read."
    files = [uploaded.json()["attachment_id"]]

    empty = await platform.http.post(turns, json={"prompt": "  "}, headers=HEADERS)
    sent = await platform.http.post(turns, json={"attachment_ids": files}, headers=HEADERS)

    assert empty.status_code == 422
    assert sent.status_code == 200, sent.text
    await asyncio.wait_for(preparing.wait(), 10)
    (loaded_meanwhile,) = (await platform.session())["conversation_history"]
    assert [f["name"] for f in loaded_meanwhile["files"]] == ["notes.txt"]
    seen.set()
    (message, _) = await _settled(platform, 1)
    assert message["content"] == FILES_ONLY_MESSAGE
    assert [f["name"] for f in message["files"]] == ["notes.txt"]
    assert "notes.txt" in platform.seen_by_the_model()
