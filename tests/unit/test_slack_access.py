"""Who a turn reads Slack as follows who can see its session: the owner's own account only when
nobody else sees what it reads."""

from __future__ import annotations

from typing import Any

import pytest
from api.services.missions import service_member_id
from api.services.slack_access import slack_access_for
from api.turns.runner import _with_slack_access

from specifications.interfaces.agent import AgentBinding
from specifications.interfaces.session import SLACK_BINDINGS_KEY, SessionRecord, SessionSource

BOUND = [
    {"channel": "G_BOUND", "bot_id": "bot1", "private": True},
    {"channel": "C_REPORTS", "bot_id": "bot1", "private": False},
]


def _session(owner: str = "alice", shared: bool = False, **metadata: Any) -> SessionRecord:
    return SessionRecord(
        session_id="s1",
        tenant_org_id="org_a",
        tenant_user_id=owner,
        title="t",
        source=SessionSource.SCHEDULED,
        is_shared=shared,
        metadata=metadata,
    )


def test_a_session_only_its_owner_sees_reads_as_the_owner() -> None:
    access = slack_access_for(_session(), "alice")
    assert (access.mode, access.member_id) == ("member", "alice")


@pytest.mark.parametrize(
    ("record", "requester"),
    [
        (_session(shared=True), "alice"),
        (_session(collaborators=["bob"]), "alice"),
        (_session(shared_teams=["team_x"]), "alice"),
        (_session(public_link={"id": "lnk"}), "alice"),
        # Someone else writing into a session they can open: never as its owner.
        (_session(), "bob"),
        # A team's mission run belongs to its creator but is the team's to see.
        (_session(mission_id="m1", shared_teams=["team_x"]), "alice"),
        (_session(owner=service_member_id("m1"), mission_id="m1"), service_member_id("m1")),
    ],
)
def test_a_session_others_see_never_reads_as_one_person(
    record: SessionRecord, requester: str
) -> None:
    access = slack_access_for(record, requester)
    assert access.mode == "shared" and access.member_id == ""


def test_a_bound_mission_run_carries_its_channels_and_bot() -> None:
    access = slack_access_for(_session(mission_id="m1", **{SLACK_BINDINGS_KEY: BOUND}), "alice")
    assert access.bound_channels == {"G_BOUND", "C_REPORTS"} and access.bot_id == "bot1"
    assert access.confined, "one private channel confines what the run posts"
    public_only = slack_access_for(
        _session(mission_id="m1", **{SLACK_BINDINGS_KEY: BOUND[1:]}), "alice"
    )
    assert not public_only.confined


def test_a_slack_thread_keeps_the_threads_rules() -> None:
    record = _session()
    record.source = SessionSource.SLACK
    assert slack_access_for(record, "alice").mode == "thread"


def test_a_bound_mission_enables_the_slack_read_toolset() -> None:
    record = _session(mission_id="m1", **{SLACK_BINDINGS_KEY: BOUND})
    binding = _with_slack_access(AgentBinding(id="persona-x"), record, "alice")
    assert "slack_read" in binding.enabled_toolsets
    assert binding.policy.slack is not None
    assert binding.policy.slack.bound_channels == {"G_BOUND", "C_REPORTS"}


def test_an_unbound_mission_never_gets_slack_read_tools() -> None:
    record = _session(mission_id="m1")
    binding = _with_slack_access(
        AgentBinding(id="persona-x", enabled_toolsets=frozenset({"slack_read"})), record, "alice"
    )
    assert "slack_read" not in binding.enabled_toolsets


def test_a_regular_session_keeps_the_slack_read_toolset_its_agent_enables() -> None:
    binding = _with_slack_access(
        AgentBinding(id="persona-x", enabled_toolsets=frozenset({"slack_read"})),
        _session(),
        "alice",
    )
    assert "slack_read" in binding.enabled_toolsets
    assert binding.policy.slack is not None
    assert binding.policy.slack.mode == "member"


@pytest.mark.parametrize("is_dm", [False, True])
def test_a_slack_triggered_session_keeps_its_read_tools(is_dm: bool) -> None:
    record = _session(toolsets=["slack", "slack_read"], slack_is_dm=is_dm)
    record.source = SessionSource.SLACK
    binding = _with_slack_access(
        AgentBinding(id="persona-x", enabled_toolsets=frozenset({"slack", "slack_read"})),
        record,
        "alice",
    )
    assert "slack_read" in binding.enabled_toolsets
    assert binding.policy.slack is not None
    assert binding.policy.slack.mode == "thread"
