"""What fails in Slack is said: to the person who asked, and to the agent when it concerns it."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest
from slack_assistant.file_ingestion import missing_files_note
from slack_sdk.errors import SlackApiError
from test_slack_bolt_contract import BoltStack, payload
from test_slack_bolt_contract import bolt as bolt  # the fixture

from specifications.interfaces.llm import AttachmentRef

ADDRESS = "https://files.slack.com/files-pri/T1-F1/"


class _Files:
    """Slack's file host: gives every file but the ones named ``broken``."""

    async def download(self, file: Any) -> bytes:
        if "broken" in file.name:
            raise ConnectionError("Slack's file host is down")
        return b"log line"


def _reads_files(bolt: BoltStack) -> list[str]:
    taken: list[str] = []

    async def ingest(*, name: str, mime: str, content: bytes, **_: Any) -> AttachmentRef:
        taken.append(name)
        return AttachmentRef(name=name, mime=mime, size=len(content), workspace_path=f"up/{name}")

    bolt.assistant._ingest_attachment_fn = ingest
    bolt.assistant._file_downloader = _Files()
    return taken


def _file(name: str, **fields: Any) -> dict[str, Any]:
    return {"id": f"F{name}", "name": name, "url_private": f"{ADDRESS}{name}", **fields}


def _asked(bolt: BoltStack) -> str:
    return "\n".join(str(m.content) for m in bolt.stack.model.agent_requests()[0].messages)


async def test_the_agent_and_the_person_know_of_each_file_that_is_missing(
    bolt: BoltStack,
) -> None:
    _reads_files(bolt)
    body = payload("event_app_mention")
    body["event"]["files"] = [
        _file("broken.log"),
        {"id": "FGONE", "mode": "tombstone"},
        {"id": "FHID", "name": "old.txt", "mode": "hidden_by_limit"},
    ]
    await bolt.dispatch(body)
    await bolt.settle()

    told = json.dumps(bolt.client.sent("chat.postEphemeral"))
    for text in (_asked(bolt), told):
        assert "broken.log" in text and "it was deleted" in text and "old.txt" in text


async def test_a_file_the_event_only_names_is_looked_up(bolt: BoltStack) -> None:
    taken = _reads_files(bolt)
    bolt.client.files["FREMOTE"] = {"id": "FREMOTE", "name": "partner.csv", "url_private": ADDRESS}
    body = payload("event_app_mention")
    body["event"]["files"] = [
        {"id": "FREMOTE", "file_access": "check_file_info"},
        {"id": "FUNKNOWN", "file_access": "check_file_info"},
    ]
    await bolt.dispatch(body)
    await bolt.settle()
    assert taken == ["partner.csv"]
    assert "a file: Slack gave no address" in _asked(bolt)


def test_the_note_is_short_whatever_the_files() -> None:
    names = [f"{'n' * 5000}\n- and {i}: error" for i in range(500)]
    note = missing_files_note(names, ignored=3, limit=5)
    assert len(note) < 2500 and "493 more" in note


async def test_a_message_that_fails_before_its_turn_says_so_to_its_author_only(
    bolt: BoltStack,
) -> None:
    bolt.assistant._admit = AsyncMock(side_effect=ConnectionError("db at 10.0.0.7 is down"))  # type: ignore[method-assign]
    with pytest.raises(AssertionError):
        await _answered(bolt, payload("event_app_mention"))
    (notice,) = bolt.client.sent("chat.postEphemeral")
    assert notice["user"] == "U1" and "went wrong" in notice["text"]
    assert "10.0.0.7" not in notice["text"]

    await bolt.dispatch(payload("event_message_im"))
    assert "went wrong" in bolt.client.sent("chat.postMessage")[0]["text"]


async def _answered(bolt: BoltStack, body: dict[str, Any]) -> None:
    await bolt.dispatch(body)
    await bolt.settle()
    assert "Fixed it." in json.dumps(bolt.client.sent("chat.postMessage"))


async def test_a_failure_on_peoples_own_conversation_is_not_posted(bolt: BoltStack) -> None:
    bolt.assistant._stop_from_message = AsyncMock(side_effect=ConnectionError("down"))  # type: ignore[method-assign]
    body = payload("event_message_im")
    body["event"] = {**body["event"], "channel": "C1", "channel_type": "channel"}
    await bolt.dispatch(body)
    assert not bolt.client.calls


async def test_new_where_the_bot_is_not_says_to_invite_it(bolt: BoltStack) -> None:
    bolt.client.errors["chat.postMessage"] = "channel_not_found"
    await bolt.dispatch(payload("command_majordome", text="new fix it", trigger_id="T_ABSENT"))
    assert "invite me" in bolt.responses[-1]["text"]
    assert not bolt.stack.model.requests


async def test_the_shortcut_brings_the_messages_files(bolt: BoltStack) -> None:
    taken = _reads_files(bolt)
    body = payload("shortcut_ask_majordome")
    body["message"]["files"] = [_file("trace.log")]
    await _answered(bolt, body)
    assert taken == ["trace.log"]


async def test_the_shortcut_where_the_bot_is_not_does_no_work(bolt: BoltStack) -> None:
    bolt.client.errors["conversations.info"] = "channel_not_found"
    await bolt.dispatch(payload("shortcut_ask_majordome"))
    await bolt.settle()
    assert "invite me" in bolt.responses[-1]["text"]
    assert not bolt.stack.model.requests


async def test_a_failure_the_person_cannot_be_told_of_does_not_raise(bolt: BoltStack) -> None:
    bolt.assistant._admit = AsyncMock(side_effect=SlackApiError("no", {"error": "fatal_error"}))  # type: ignore[method-assign]
    bolt.client.errors["chat.postEphemeral"] = "not_in_channel"
    await bolt.dispatch(payload("event_app_mention"))
