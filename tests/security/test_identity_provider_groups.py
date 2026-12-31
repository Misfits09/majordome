"""The groups an identity provider names at sign-in: they give a role and teams as an
administrator said, to the people who follow them, and never cost the organization its owner."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator

import pytest

from tests.support.company import Company, company

pytestmark = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="needs PostgreSQL")


@pytest.fixture
async def acme(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Company]:
    async with company(monkeypatch) as made:
        yield made


def _subject() -> str:
    return f"sub-{uuid.uuid4().hex[:12]}"


async def test_groups_follow_each_sign_in_and_each_change_of_what_they_give(
    acme: Company,
) -> None:
    ops, web = await acme.team("Ops"), await acme.team("Web")
    lea, mail = _subject(), acme.address("lea")
    assert (await acme.gives("admins", role="admin")).status_code == 200
    assert (await acme.gives("eng", team_id=ops, team_role="admin")).status_code == 200

    me = await acme.sign_in(lea, mail, groups=["eng", "admins", "owner", "unknown"])

    assert me.json()["roles"] == ["admin", "member"]
    assert await acme.teams(lea) == {ops: "admin"}

    # Taken back, it is taken from who follows the group at once.
    given = (await acme.call("GET", "/v1/admin/identity-provider")).json()["mappings"]
    of_admins = next(m["id"] for m in given if m["group"] == "admins")
    path = f"/v1/admin/identity-provider/group-mappings/{of_admins}"
    taken = await acme.call("DELETE", path)
    assert (taken.status_code, taken.json()["changed"]) == (200, 1)
    assert await acme.role(lea) == "member"
    assert (await acme.call("DELETE", path)).status_code == 404
    assert (await acme.gives("admins", role="admin")).status_code == 200

    # What a group gives applies at once to who follows it, not at their next sign-in.
    changed = await acme.gives("eng", team_id=web)
    assert changed.json()["changed"] == 1
    assert await acme.teams(lea) == {ops: "admin", web: "member"}

    me = await acme.sign_in(lea, mail, groups=["eng"])
    assert me.json()["roles"] == ["member"]

    # Too many groups for the token: Entra ID names a link instead, which is not "none".
    await acme.sign_in(lea, mail, _claim_names={"groups": "src1"}, _claim_sources={})
    assert await acme.teams(lea) == {ops: "admin", web: "member"}
    # Said nothing at all: the provider leaves the claim out for somebody in no group.
    await acme.sign_in(lea, mail)
    assert await acme.teams(lea) == {}
    assert f"identity provider groups: role of {mail} is now 'member'" in await acme.audited()


async def test_people_set_by_hand_keep_their_role_and_teams_until_handed_over(
    acme: Company,
) -> None:
    ops, web = await acme.team("Ops"), await acme.team("Web")
    max_, mail = _subject(), acme.address("max")
    # Before anybody mapped a group: groups are ignored, as before.
    assert (await acme.sign_in(max_, mail, groups=["viewers"])).json()["roles"] == ["member"]
    await acme.call("PATCH", f"/v1/admin/users/{max_}", {"role": "admin"})
    await acme.call("PUT", f"/v1/teams/{ops}/members/{max_}", {"role": "member"})
    await acme.gives("viewers", role="viewer")
    await acme.gives("viewers", team_id=web)
    await acme.gives("viewers", team_id=ops, team_role="admin")

    me = await acme.sign_in(max_, mail, groups=["viewers"])
    assert me.json()["roles"] == ["admin", "member"]
    assert await acme.teams(max_) == {ops: "member"}

    path = f"/v1/admin/users/{max_}"
    handed = await acme.call("PATCH", path, {"follows_groups": True})
    assert handed.json()["user"]["role"] == "viewer"
    # The place an administrator gave stays as it was given.
    assert await acme.teams(max_) == {ops: "member", web: "member"}
    refused = await acme.call("DELETE", f"/v1/teams/{web}/members/{max_}")
    assert refused.status_code == 409 and "group" in refused.json()["detail"]
    listed = (await acme.call("GET", "/v1/admin/users")).json()["users"]
    assert {u["id"]: u["follows_groups"] for u in listed} == {acme.owner: False, max_: True}

    await acme.call("PATCH", path, {"role": "member"})
    me = await acme.sign_in(max_, mail, groups=[])
    assert me.json()["roles"] == ["member"]
    assert await acme.teams(max_) == {ops: "member", web: "member"}


async def test_no_group_takes_the_last_owner_and_only_an_owner_says_which_gives_one(
    acme: Company,
) -> None:
    ann, bob = _subject(), _subject()
    boss = f"adm_{acme.id}"
    await acme.person(boss, "admin")
    path = "/v1/admin/identity-provider/group-mappings"
    body = {"group": "chiefs", "role": "owner"}
    assert (await acme.call("PUT", path, body, user=boss)).status_code == 403
    saved = (await acme.call("PUT", path, body)).json()
    assert (await acme.call("DELETE", f"{path}/{saved['id']}", user=boss)).status_code == 403
    demotes = {"group": "chiefs", "role": "viewer"}
    assert (await acme.call("PUT", path, demotes, user=boss)).status_code == 403
    handover = {"follows_groups": True}
    owners_page = f"/v1/admin/users/{acme.owner}"
    assert (await acme.call("PATCH", owners_page, handover, user=boss)).status_code == 403

    await acme.sign_in(ann, acme.address("ann"), groups=["chiefs"])
    await acme.sign_in(bob, acme.address("bob"), groups=["chiefs"])
    # Never named by the provider: unknown groups are not "none".
    assert (await acme.call("PATCH", owners_page, handover)).status_code == 409
    await acme.sign_in(acme.owner, f"{acme.owner}@x.test", groups=[])
    assert (await acme.call("PATCH", owners_page, handover)).json()["user"]["role"] == "member"
    await acme.sign_in(ann, acme.address("ann"), groups=[])
    await acme.sign_in(bob, acme.address("bob"), groups=[])
    assert [await acme.role(who) for who in (ann, bob)] == ["member", "owner"]

    # A new owner in the group frees the one who was kept.
    await acme.sign_in(ann, acme.address("ann"), groups=["chiefs"])
    await acme.sign_in(bob, acme.address("bob"), groups=[])
    assert [await acme.role(who) for who in (ann, bob)] == ["owner", "member"]


async def test_an_administrator_does_not_become_an_owner_by_following_their_groups(
    acme: Company,
) -> None:
    bob, mail = _subject(), acme.address("bob")
    await acme.gives("leads", role="owner")
    await acme.sign_in(bob, mail, groups=["leads"])
    path = f"/v1/admin/users/{bob}"
    await acme.call("PATCH", path, {"role": "admin"})
    handover = {"follows_groups": True}

    assert (await acme.call("PATCH", path, handover, user=bob, role="admin")).status_code == 403

    # Nothing of the refused change stays for the next sign-in to complete.
    await acme.sign_in(bob, mail, groups=["leads"])
    assert await acme.role(bob) == "admin"
    assert (await acme.call("PATCH", path, handover)).json()["user"]["role"] == "owner"


async def test_groups_nobody_kept_do_not_demote_who_is_handed_over(acme: Company) -> None:
    ann, mail = _subject(), acme.address("ann")
    await acme.sign_in(ann, mail, groups=["admins"])
    path = f"/v1/admin/users/{ann}"
    await acme.call("PATCH", path, {"role": "admin"})
    await acme.gives("admins", role="admin")

    refused = await acme.call("PATCH", path, {"follows_groups": True})

    assert refused.status_code == 409 and "sign in" in refused.json()["detail"]
    await acme.gives("admins", role="viewer")
    assert await acme.role(ann) == "admin"
    await acme.sign_in(ann, mail, groups=["admins"])
    handed = await acme.call("PATCH", path, {"follows_groups": True})
    assert handed.json()["user"]["role"] == "viewer"


async def test_a_member_may_not_read_or_change_what_groups_give(acme: Company) -> None:
    pat = f"pat_{acme.id}"
    await acme.person(pat, "member")
    path = "/v1/admin/identity-provider"
    team = await acme.team("Ops")
    mapping = {"group": "x", "team_id": team}
    for method, where, body in (
        ("GET", path, None),
        ("PUT", f"{path}/group-mappings", mapping),
        ("DELETE", f"{path}/group-mappings/any", None),
    ):
        assert (await acme.call(method, where, body, user=pat)).status_code == 403
    for body in ({"group": "x"}, {**mapping, "role": "admin"}, {"group": " ", "role": "admin"}):
        assert (await acme.call("PUT", f"{path}/group-mappings", body)).status_code == 422
    foreign = {"group": "x", "team_id": "team_of_somebody_else"}
    assert (await acme.call("PUT", f"{path}/group-mappings", foreign)).status_code == 404
    await acme.gives("x", team_id=team)
    shown = (await acme.call("GET", path)).json()
    assert shown["openid_connect"] and shown["groups_claim"] == "groups"
    assert [(m["group"], m["team_name"], m["team_role"]) for m in shown["mappings"]] == [
        ("x", "Ops", "member")
    ]
