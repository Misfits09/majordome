"""Who may use a Slack bot: colleagues, and outsiders only where an administrator lets them.

Real Bolt payloads against the real turn pipeline; Slack describes each person (``users.info``).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from slack_assistant.bot import SlackBot
from slack_assistant.policy import SlackOrgPolicy
from test_slack_bolt_contract import BoltStack, payload
from test_slack_bolt_contract import bolt as bolt  # the fixture

COLLEAGUE = {"team_id": "T1"}
SAME_COMPANY = {"team_id": "T8", "enterprise_user": {"enterprise_id": "E1"}}
STRANGER = {"team_id": "T9", "is_stranger": True}
PARTNER = {"team_id": "T9"}
OTHER_COMPANY = {"team_id": "T1", "enterprise_user": {"enterprise_id": "E9"}}
GUEST = {"team_id": "T1", "is_restricted": True}
ONE_CHANNEL_GUEST = {"team_id": "T1", "is_ultra_restricted": True}
OUTSIDERS = [STRANGER, PARTNER, OTHER_COMPANY, GUEST, ONE_CHANNEL_GUEST]


def _policy(bolt: BoltStack, **fields: Any) -> None:
    bolt.assistant._resolve_slack_policy_fn = AsyncMock(return_value=SlackOrgPolicy(**fields))


async def _mention(bolt: BoltStack, person: dict[str, Any]) -> int:
    """The model requests a mention by ``person`` makes."""
    bolt.assistant.enterprise_id = "E1"
    bolt.client.people["U1"] = person
    await bolt.dispatch(payload("event_app_mention"))
    await bolt.settle()
    return len(bolt.stack.model.requests)


@pytest.mark.parametrize("person", OUTSIDERS)
async def test_an_outsider_is_refused_with_a_word_and_no_model_is_asked(
    bolt: BoltStack, person: dict[str, Any]
) -> None:
    assert await _mention(bolt, person) == 0
    (notice,) = bolt.client.sent("chat.postEphemeral")
    assert notice["user"] == "U1" and "full members" in notice["text"]
    assert not bolt.client.sent("chat.postMessage")


@pytest.mark.parametrize("person", [COLLEAGUE, SAME_COMPANY])
async def test_a_colleague_is_answered(bolt: BoltStack, person: dict[str, Any]) -> None:
    assert await _mention(bolt, person) > 0


@pytest.mark.setting("slack.external_people")
@pytest.mark.parametrize("person", OUTSIDERS)
async def test_an_administrator_can_let_outsiders_in(
    bolt: BoltStack, person: dict[str, Any]
) -> None:
    _policy(bolt, external_people="allow")
    assert await _mention(bolt, person) > 0


async def test_the_deployments_choice_applies_until_the_organization_makes_its_own(
    bolt: BoltStack,
) -> None:
    bolt.assistant.settings = bolt.assistant.settings.model_copy(
        update={"slack_external_people": "allow"}
    )
    _policy(bolt, external_people="refuse")
    assert await _mention(bolt, STRANGER) == 0
    _policy(bolt, external_people="default")
    body = payload("event_app_mention", event_id="Ev_AGAIN")
    await bolt.dispatch(body)
    await bolt.settle()
    assert bolt.stack.model.requests


async def test_someone_slack_does_not_describe_is_not_taken_for_a_colleague(
    bolt: BoltStack,
) -> None:
    bolt.client.errors["users.info"] = "ratelimited"
    assert await _mention(bolt, COLLEAGUE) == 0
    assert "could not check" in bolt.client.sent("chat.postEphemeral")[0]["text"]


async def test_a_member_who_connected_their_account_is_no_outsider(bolt: BoltStack) -> None:
    bolt.assistant.resolve_user_fn = AsyncMock(return_value=("member-1", "default_org"))
    assert await _mention(bolt, GUEST) > 0


def _direct(bolt: BoltStack) -> dict[str, Any]:
    return payload("event_message_im")


def _shortcut(bolt: BoltStack) -> dict[str, Any]:
    return payload("shortcut_ask_majordome")


def _new(bolt: BoltStack) -> dict[str, Any]:
    return payload("command_majordome", text="new spend a lot", trigger_id="T_OUT")


def _listened(bolt: BoltStack) -> dict[str, Any]:
    bolt.assistant.bot = SlackBot(
        id="b1",
        org_id="default_org",
        name="Ops",
        bot_token="",
        app_token="",
        listen_channels=frozenset({"C1"}),
    )
    body = payload("event_message_im", event_id="Ev_LISTEN")
    body["event"] = {**body["event"], "channel": "C1", "channel_type": "channel"}
    return body


@pytest.mark.parametrize("way", [_direct, _shortcut, _new, _listened])
async def test_every_way_in_refuses_an_outsider(
    bolt: BoltStack, way: Callable[[BoltStack], dict[str, Any]]
) -> None:
    body = way(bolt)
    for user in ("U1", "U2"):
        bolt.client.people[user] = STRANGER

    await bolt.dispatch(body)
    await bolt.settle()

    assert not bolt.stack.model.requests
    said = json.dumps([bolt.client.calls, bolt.responses])
    assert "spend a lot" not in said, "the refused request is not shown to the channel"
    # A message not addressed to the bot is left alone.
    assert ("full members" in said) is (way is not _listened)


async def test_an_outsiders_reply_costs_no_classifier_call(bolt: BoltStack) -> None:
    bolt.assistant.bot = SlackBot(
        id="b1", org_id="default_org", name="Ops", bot_token="", app_token=""
    )
    bolt.assistant._follow_up_fn = AsyncMock(return_value=None)
    _policy(bolt, thread_follow_ups="classifier")
    assert await _mention(bolt, COLLEAGUE) > 0
    bolt.client.people["U2"] = STRANGER
    body = payload("event_message_im", event_id="Ev_REPLY")
    body["event"] = {
        **body["event"],
        "user": "U2",
        "channel": "C1",
        "channel_type": "channel",
        "ts": "1700000600.0",
        "thread_ts": payload("event_app_mention")["event"]["ts"],
        "text": "and what about the config?",
    }
    await bolt.dispatch(body)
    await bolt.settle()
    bolt.assistant._follow_up_fn.assert_not_awaited()

    bolt.client.people["U2"] = COLLEAGUE
    bolt.assistant._slack_user_cache.clear()
    await bolt.dispatch({**body, "event_id": "Ev_REPLY_2"})
    await bolt.settle()
    bolt.assistant._follow_up_fn.assert_awaited_once()


async def test_a_guest_of_a_shared_channel_counts_against_the_bots_own_workspace(
    bolt: BoltStack,
) -> None:
    _policy(bolt, external_people="allow")
    guests = bolt.assistant.guest_user_fn = AsyncMock(return_value="guest-1")
    body = payload("event_app_mention")
    body["event"]["team"] = "T9"
    await bolt.dispatch(body)
    await bolt.settle()
    assert {call.args[1] for call in guests.await_args_list} == {"T1"}


@pytest.mark.setting("slack.auto_link_by_verified_email")
@pytest.mark.parametrize(
    "difference",
    [
        STRANGER,
        PARTNER,
        GUEST,
        {"is_email_confirmed": False},
        {"is_email_confirmed": None},
        {"deleted": True},
        {"team_id": None},
    ],
)
async def test_only_a_colleagues_confirmed_address_makes_them_a_member(
    bolt: BoltStack, difference: dict[str, Any]
) -> None:
    async def resolve(_user: str, email: str | None, org: str) -> tuple[str, str] | None:
        return ("member-1", org) if email == "alice@acme.test" else None

    assistant = bolt.assistant
    assistant.resolve_user_fn = resolve
    policy = replace(SlackOrgPolicy(), auto_link_by_verified_email=True)
    alice = {**COLLEAGUE, "is_email_confirmed": True, "profile": {"email": "alice@acme.test"}}
    bolt.client.people = {"U1": alice, "U2": {**alice, **difference}}

    assert await assistant._linked_member("U1", "default_org", policy) == (
        "member-1",
        "default_org",
    )
    assert await assistant._linked_member("U2", "default_org", policy) is None
