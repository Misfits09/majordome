"""An identity provider provisions people and groups (SCIM): who leaves there loses everything
here, and what it says of an address opens nobody's account."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from api.auth.api_tokens import ApiTokens
from api.auth.session_manager import create_session_token
from api.db.models import (
    GroupMappingModel,
    IdentityMemberModel,
    MissionModel,
    OrgInviteModel,
    ScimGroupMemberModel,
    ScimGroupModel,
    ScimTokenModel,
    ScimUserModel,
    UserModel,
)
from api.routers import auth as auth_router
from api.services.identity_groups import note_sign_in
from api.services.memberships import create_invite, ensure_membership
from api.services.scim_tokens import create_scim_token
from sqlalchemy import select

from tests.support.company import Company, company
from tests.support.rls import assert_cannot_write_into, assert_isolated

pytestmark = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="needs PostgreSQL")


@pytest.fixture
async def acme(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Company]:
    async with company(monkeypatch) as made:
        yield made


@pytest.fixture
async def other(acme: Company) -> Company:
    """Another organization of the same installation, with its own token."""
    made = Company(acme.db, acme.idp, acme.transport)
    await made.found()
    return made


def _subject() -> str:
    return f"sub-{uuid.uuid4().hex[:12]}"


async def _who(acme: Company, token: str) -> int:
    async with acme.browser() as client:
        headers = {"Authorization": f"Bearer {token}"}
        return (await client.get("/v1/teams", headers=headers)).status_code


async def test_a_leaver_loses_everything_and_an_activation_gives_only_access_back(
    acme: Company,
) -> None:
    ops = await acme.team("Ops")
    person, lea, mail = await acme.provision("lea"), _subject(), acme.address("lea")
    assert (await acme.call("GET", "/v1/admin/users")).json()["total"] == 1

    assert (await acme.sign_in(lea, mail)).json()["roles"] == ["member"]
    await acme.call("PATCH", f"/v1/admin/users/{lea}", {"role": "admin"})
    await acme.call("PUT", f"/v1/teams/{ops}/members/{lea}", {"role": "admin"})
    cookie = create_session_token(lea, acme.id, mail, roles=["admin"])
    _, script = await ApiTokens(acme.db).create(acme.id, lea, "script", 30)
    mission = f"mis_{acme.id}"
    async with acme.db.session(tenant_org_id=acme.id) as session:
        who = {"org_id": acme.id, "user_id": lea, "scope": "user"}
        when = {"created_at": 1, "updated_at": 1}
        session.add(MissionModel(id=mission, name="Nightly", enabled=True, **who, **when))
    assert [await _who(acme, token) for token in (cookie, script)] == [200, 200]
    listed = (await acme.call("GET", "/v1/admin/users")).json()["users"]
    assert {u["id"]: u["provisioned"] for u in listed} == {acme.owner: False, lea: True}

    gone = await acme.set_active(person, False)

    assert (gone.status_code, gone.json()["active"]) == (200, False)
    assert [await _who(acme, token) for token in (cookie, script)] == [401, 401]
    assert (await acme.sign_in(lea, mail)).json()["error"] == ["AccessEnded"]
    async with acme.db.session(tenant_org_id=acme.id) as session:
        assert (await session.get(MissionModel, mission)).enabled is False

    assert (await acme.set_active(person, True)).json()["active"] is True
    assert (await acme.role(lea), await acme.teams(lea)) == ("admin", {ops: "admin"})
    assert [await _who(acme, token) for token in (cookie, script)] == [401, 401]
    assert (await acme.sign_in(lea, mail)).json()["roles"] == ["admin", "member"]
    async with acme.db.session(tenant_org_id=acme.id) as session:
        assert (await session.get(MissionModel, mission)).enabled is False

    assert (await acme.scim("DELETE", f"/Users/{person}")).status_code == 204
    assert (await acme.scim("GET", f"/Users/{person}")).status_code == 404
    assert await acme.role(lea) is None
    # Provisioned anew: their next sign-in lets them back in.
    await acme.provision("lea")
    assert (await acme.sign_in(lea, mail)).json()["roles"] == ["admin", "member"]


async def test_an_address_opens_nobody_elses_account_and_no_other_organization(
    acme: Company, other: Company
) -> None:
    """The person has an account, in another organization, with the address provisioned here."""
    mail, zoe = other.address("zoe"), _subject()
    assert (await other.sign_in(zoe, mail)).status_code == 200
    cookie = create_session_token(zoe, other.id, mail, roles=["member"])

    made = (await acme.scim("POST", "/Users", {"userName": mail})).json()
    assert await acme.role(zoe) is None
    await acme.set_active(made["id"], False)
    await acme.scim("PATCH", f"/Users/{made['id']}", _replace("displayName", "Taken over"))
    assert await _who(other, cookie) == 200
    async with acme.db.session() as session:
        assert (await session.get(UserModel, zoe)).name == zoe
    # Their own provider does not answer for the address: it says nothing about the person.
    await acme.set_active(made["id"], True)
    refused = await acme.sign_in(zoe, mail, email_verified=False)
    assert refused.json()["error"] == ["EmailNotVerified"]
    assert await acme.role(zoe) is None

    assert (await acme.sign_in(zoe, mail)).json()["user_id"] == zoe
    await acme.set_active(made["id"], False)
    assert (await acme.role(zoe), await other.role(zoe)) == (None, "member")
    assert (await other.sign_in(zoe, mail)).status_code == 200

    # One organization's token finds and changes nothing of the other's.
    theirs = await other.provision("max")
    for method, body in (("GET", None), ("PATCH", _replace("active", False)), ("DELETE", None)):
        assert (await acme.scim(method, f"/Users/{theirs}", body)).status_code == 404
    group = {"displayName": "eng", "members": [{"value": theirs}]}
    assert (await acme.scim("POST", "/Groups", group)).status_code == 400
    assert (await acme.scim("GET", "/Groups")).json()["totalResults"] == 0


def _replace(path: str, value: object) -> dict[str, Any]:
    return {"Operations": [{"op": "Replace", "path": path, "value": value}]}


async def test_the_last_owner_stays_and_two_leaving_together_leave_one(acme: Company) -> None:
    async with acme.db.session(tenant_org_id=acme.id) as session:
        (await session.get(UserModel, acme.owner)).email = acme.address("ann")
    # Made by neither of them: a token goes with the owner who made it.
    _, acme.token = await create_scim_token(acme.db, acme.id, "Okta", by="gone", roles=["owner"])
    second = f"own2_{acme.id}"
    await acme.person(second, "owner", acme.address("bob"))
    people = [await acme.provision("ann"), await acme.provision("bob")]
    # Provisioning somebody who is a member already changes nothing for them.
    assert [await acme.role(who) for who in (acme.owner, second)] == ["owner", "owner"]

    answers = await asyncio.gather(*(acme.set_active(person, False) for person in people))

    assert sorted(a.status_code for a in answers) == [200, 409]
    refused = next(a for a in answers if a.status_code == 409)
    assert "last owner" in refused.json()["detail"]
    assert refused.headers["content-type"].startswith("application/scim+json")
    roles = [await acme.role(who) for who in (acme.owner, second)]
    assert sorted(roles, key=str) == ["None", "owner"] or set(roles) == {None, "owner"}
    kept = people[roles.index("owner")]
    assert (await acme.scim("GET", f"/Users/{kept}")).json()["active"] is True
    assert (await acme.scim("DELETE", f"/Users/{kept}")).status_code == 409


async def test_who_an_administrator_removed_stays_out(acme: Company) -> None:
    person, sam, mail = await acme.provision("sam"), _subject(), acme.address("sam")
    await acme.sign_in(sam, mail)
    assert (await acme.call("DELETE", f"/v1/admin/users/{sam}")).status_code == 200

    assert (await acme.scim("GET", f"/Users/{person}")).json()["active"] is False
    assert (await acme.set_active(person, True)).status_code == 409
    assert (await acme.sign_in(sam, mail)).json()["error"] == ["AccessEnded"]
    # A round trip through deactivation must not turn it into the provider's own removal.
    await acme.set_active(person, False)
    assert (await acme.set_active(person, True)).status_code == 409
    assert (await acme.scim("DELETE", f"/Users/{person}")).status_code == 204
    again = await acme.scim("POST", "/Users", {"userName": mail})
    assert again.status_code == 409 and await acme.removed_by(sam) == acme.owner


async def test_an_administrator_can_ban_who_the_provider_deactivated(acme: Company) -> None:
    person, sam, mail = await acme.provision("sam"), _subject(), acme.address("sam")
    await acme.sign_in(sam, mail)
    await acme.call("PATCH", f"/v1/admin/users/{sam}", {"role": "owner"})
    await acme.set_active(person, False)
    boss, path = f"adm_{acme.id}", f"/v1/admin/users/{sam}"
    await acme.person(boss, "admin")
    assert (await acme.call("DELETE", path, user=boss, role="admin")).status_code == 403

    assert (await acme.call("DELETE", path)).status_code == 200

    assert (await acme.set_active(person, True)).status_code == 409
    assert (await acme.role(sam), await acme.removed_by(sam)) == (None, acme.owner)


async def test_a_new_record_lets_a_person_back_in_and_the_old_one_is_spent(acme: Company) -> None:
    old, rex, mail = await acme.provision("rex"), _subject(), acme.address("rex")
    await acme.sign_in(rex, mail)
    await acme.set_active(old, False)
    await acme.provision("rex", userName="rex.two")

    assert (await acme.sign_in(rex, mail)).json()["user_id"] == rex

    # The provider tidies up: it is not about them any more.
    assert (await acme.scim("DELETE", f"/Users/{old}")).status_code == 204
    assert await acme.role(rex) == "member"


async def test_a_leaver_does_not_enter_by_the_record_of_who_has_their_address_now(
    acme: Company,
) -> None:
    old, first, mail = await acme.provision("rex"), _subject(), acme.address("rex")
    await acme.sign_in(first, mail)
    await acme.set_active(old, False)
    await acme.provision("rex", userName="rex.two")
    newcomer = _subject()
    assert (await acme.sign_in(newcomer, mail)).json()["user_id"] == newcomer

    assert (await acme.sign_in(first, mail)).json()["error"] == ["AccessEnded"]
    assert [await acme.role(who) for who in (first, newcomer)] == [None, "member"]


async def test_an_invitation_decides_the_role_of_a_provisioned_person(acme: Company) -> None:
    await acme.gives("eng", role="viewer")
    person, ivy, mail = await acme.provision("ivy"), _subject(), acme.address("ivy")
    await create_invite(acme.db, acme.id, mail, "admin", acme.owner, 7)

    me = await acme.sign_in(ivy, mail, groups=["eng"])

    assert me.json()["roles"] == ["admin", "member"]
    # Still the provider's to deactivate.
    await acme.set_active(person, False)
    assert await acme.role(ivy) is None


async def test_a_person_deactivated_before_they_ever_came_does_not_enter(acme: Company) -> None:
    person, kim, mail = await acme.provision("kim"), _subject(), acme.address("kim")
    await create_invite(acme.db, acme.id, mail, "admin", acme.owner, 7)
    await acme.set_active(person, "False")
    assert (await acme.sign_in(kim, mail)).json()["error"] == ["AccessEnded"]
    async with acme.db.session(tenant_org_id=acme.id) as session:
        assert (await session.scalars(select(OrgInviteModel))).all() == []
    await acme.set_active(person, "True")
    assert (await acme.sign_in(kim, mail)).status_code == 200


async def test_every_account_with_the_address_goes(acme: Company) -> None:
    """A colleague who also signs in another way has two accounts here with one address."""
    google = f"usr_{uuid.uuid4().hex[:8]}"
    mail = acme.address("eve")
    await acme.person(google, "member", mail.upper(), idp_issuer="google", idp_subject=google)
    person, eve = await acme.provision("eve"), _subject()
    await acme.sign_in(eve, mail)
    assert [await acme.role(who) for who in (google, eve)] == ["member", "member"]
    await acme.set_active(person, False)
    assert [await acme.role(who) for who in (google, eve)] == [None, None]


async def test_a_sign_in_during_the_deactivation_does_not_slip_through(
    acme: Company, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deactivated while their first sign-in, admitted already, is being written."""
    person, subject = await acme.provision("race"), _subject()
    entering = asyncio.Event()

    async def slowly(*args: Any, **kwargs: Any) -> Any:
        entering.set()
        await asyncio.sleep(0.5)
        return await note_sign_in(*args, **kwargs)

    monkeypatch.setattr(auth_router, "note_sign_in", slowly)
    arrival = asyncio.create_task(acme.sign_in(subject, acme.address("race")))
    await entering.wait()
    assert (await acme.set_active(person, False)).json()["active"] is False
    await arrival
    assert await acme.role(subject) is None


async def test_pushed_groups_give_what_was_mapped_and_outlive_an_old_sign_in(
    acme: Company,
) -> None:
    ops = await acme.team("Ops")
    await acme.gives("Admins", role="admin")
    await acme.gives("guid-ops", team_id=ops)
    ids = {name: await acme.provision(name) for name in ("lea", "max")}
    lea, max_ = _subject(), _subject()
    # Named by the sign-in before anything was pushed.
    await acme.sign_in(lea, acme.address("lea"), groups=["Admins", "owner"])
    await acme.sign_in(max_, acme.address("max"))
    assert [await acme.role(who) for who in (lea, max_)] == ["admin", "member"]

    # Pushed without her: the provider's word, newer than that sign-in.
    pushed = {"displayName": "Admins", "members": [{"value": ids["max"]}]}
    admins = (await acme.scim("POST", "/Groups", pushed)).json()["id"]
    assert [await acme.role(who) for who in (lea, max_)] == ["member", "admin"]
    joins = _replace("members", [{"value": ids["lea"]}, {"value": ids["max"]}])
    await acme.scim("PATCH", f"/Groups/{admins}", joins)
    assert await acme.role(lea) == "admin"
    team = {"displayName": "Operations", "externalId": "guid-ops"}
    group = (await acme.scim("POST", "/Groups", team)).json()["id"]
    added = {"op": "Add", "path": "members", "value": [{"$ref": None, "value": ids["max"]}]}
    await acme.scim("PATCH", f"/Groups/{group}", {"Operations": [added]})
    assert await acme.teams(max_) == {ops: "member"}

    # Taken out by the provider: what the sign-in said earlier does not count any more.
    left = {"op": "remove", "path": f'members[value eq "{ids["lea"]}"]'}
    await acme.scim("PATCH", f"/Groups/{admins}", {"Operations": [left]})
    assert [await acme.role(who) for who in (lea, max_)] == ["member", "admin"]
    await acme.scim("DELETE", f"/Groups/{admins}")
    assert [await acme.role(who) for who in (lea, max_)] == ["member", "member"]

    # An empty list removes nobody; no list, everybody.
    nobody = {"op": "remove", "path": "members", "value": []}
    await acme.scim("PATCH", f"/Groups/{group}", {"Operations": [nobody]})
    assert await acme.teams(max_) == {ops: "member"}
    await acme.scim("PATCH", f"/Groups/{group}", {"Operations": [{**nobody, "value": None}]})
    assert await acme.teams(max_) == {}


async def test_a_group_read_and_replaced_whole_moves_its_people(acme: Company) -> None:
    lea, max_ = await acme.provision("lea"), await acme.provision("max")
    ops = await acme.team("Ops")
    subjects = {name: _subject() for name in ("lea", "max")}
    for name, subject in subjects.items():
        await acme.sign_in(subject, acme.address(name))
    pushed = {"displayName": "Operations", "externalId": "guid-ops", "members": [{"value": lea}]}
    group = (await acme.scim("POST", "/Groups", pushed)).json()["id"]
    assert (await acme.gives("Operations", team_id=ops)).status_code == 200

    async def members(query: str = "") -> list[str] | None:
        shown = await acme.scim("GET", f"/Groups/{group}{query}")
        assert shown.status_code == 200 and shown.json()["displayName"] == "Operations"
        named = shown.json().get("members")
        return None if named is None else [member["value"] for member in named]

    assert await members() == [lea]
    assert await members("?excludedAttributes=members") is None

    replaced = {**pushed, "members": [{"value": max_}]}
    assert (await acme.scim("PUT", f"/Groups/{group}", replaced)).status_code == 200
    assert await members() == [max_]
    assert [await acme.teams(who) for who in (subjects["max"], subjects["lea"])] == [
        {ops: "member"},
        {},
    ]

    kinds = (await acme.scim("GET", "/ResourceTypes")).json()
    assert [(k["name"], k["endpoint"]) for k in kinds["Resources"]] == [
        ("User", "/Users"),
        ("Group", "/Groups"),
    ]
    for method, path, body in (
        ("GET", f"/Groups/{group}", None),
        ("PUT", f"/Groups/{group}", pushed),
        ("GET", "/ResourceTypes", None),
    ):
        refused = await acme.scim(method, path, body, token="rcscim_not.a.token")
        assert refused.status_code == 401, path
    assert await members() == [max_]


async def test_what_providers_ask_and_how_they_are_answered(acme: Company) -> None:
    ids = [await acme.provision(f"p{n}", externalId=f"00u{n}") for n in range(3)]
    mail = acme.address("p1")

    async def found(query: str) -> list[str]:
        page = (await acme.scim("GET", f"/Users?{query}")).json()
        return [resource["id"] for resource in page["Resources"]]

    assert await found(f'filter=userName eq "{mail.upper()}"') == [ids[1]]
    assert await found('filter=externalId Eq "00u2" and active eq true') == [ids[2]]
    pages = [await found(f"startIndex={n}&count=1") for n in (0, 2, 3, 4)]
    assert sorted(found_id for page in pages for found_id in page) == sorted(ids) and pages[3] == []
    counted = (await acme.scim("GET", "/Users?count=0")).json()
    assert (counted["totalResults"], counted["Resources"]) == (3, [])
    assert (await acme.scim("GET", '/Users?filter=userName sw "p"')).json()["scimType"] == (
        "invalidFilter"
    )
    taken = await acme.scim("POST", "/Users", {"userName": mail.upper()})
    assert (taken.status_code, taken.json()["scimType"]) == (409, "uniqueness")
    clash = await acme.scim("PATCH", f"/Users/{ids[0]}", _replace("userName", mail))
    assert clash.status_code == 409

    entra = {
        "Operations": [
            {"op": "Replace", "path": 'emails[type eq "work"].value', "value": "new@corp.test"},
            {"op": "Add", "value": {"name.givenName": "Pia", "title": "Lead"}},
            {
                "op": "Add",
                "path": "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User:department",
                "value": "R&D",
            },
        ]
    }
    changed = (await acme.scim("PATCH", f"/Users/{ids[0]}", entra)).json()
    assert (changed["emails"][0]["value"], changed["name"]["givenName"]) == ("new@corp.test", "Pia")
    assert changed["active"] is True and changed["userName"] == acme.address("p0")
    # A replacement that does not say whether they are active changes nothing about it.
    put = await acme.scim("PUT", f"/Users/{ids[0]}", {"userName": "p0", "active": None})
    assert (put.json()["active"], put.json()["emails"]) == (True, [])

    for body in (
        _replace("active", "perhaps"),
        _replace("userName", "x" * 300),
        _replace("userName", "nul\x00"),
        {"Operations": [{"op": "remove", "path": "active"}]},
        {"Operations": []},
        ["not an object"],
    ):
        refused = await acme.scim("PATCH", f"/Users/{ids[0]}", body)
        assert refused.status_code == 400 and refused.json()["status"] == "400"
    trimmed = await acme.scim("GET", f"/Users/{ids[1]}?excludedAttributes=groups,emails")
    assert not {"groups", "emails"} & trimmed.json().keys()
    config = (await acme.scim("GET", "/ServiceProviderConfig")).json()
    assert config["patch"]["supported"] and not config["bulk"]["supported"]


async def test_the_token_opens_one_door_until_it_is_revoked(acme: Company) -> None:
    path = "/v1/admin/identity-provider/scim-tokens"
    boss = f"adm_{acme.id}"
    await acme.person(boss, "admin")
    assert (await acme.call("POST", path, {"name": "Okta"}, user=boss)).status_code == 403
    made = (await acme.call("POST", path, {"name": "Okta"})).json()

    shown = (await acme.call("GET", "/v1/admin/identity-provider")).json()
    assert made["token"] not in str(shown) and shown["scim_url"].endswith("/v1/scim/v2")
    async with acme.db.session(tenant_org_id=acme.id) as session:
        stored = await session.get(ScimTokenModel, made["id"])
        assert stored.secret_hash not in made["token"] and len(stored.secret_hash) == 64
    assert await _who(acme, made["token"]) == 401
    _, script = await ApiTokens(acme.db).create(acme.id, acme.owner, "script", 30)
    cookie = create_session_token(acme.owner, acme.id, "x@x.test", roles=["owner"])
    for wrong in (script, cookie, made["token"] + "x", "rcscim_", "rcscim_AAA.b.c"):
        assert (await acme.scim("GET", "/Users", token=wrong)).status_code == 401
    assert (await acme.scim("GET", "/Users", token=made["token"])).status_code == 200

    assert (await acme.call("DELETE", f"{path}/{made['id']}", user=boss)).status_code == 200
    refused = await acme.scim("GET", "/Users", token=made["token"])
    assert (refused.status_code, refused.headers["www-authenticate"]) == (401, "Bearer")


@pytest.mark.parametrize("how", ["removed", "demoted", "demoted by groups"])
async def test_an_owner_who_is_none_any_more_keeps_no_working_token(
    acme: Company, how: str
) -> None:
    leo, path = _subject(), "/v1/admin/identity-provider/scim-tokens"
    await acme.gives("chiefs", role="owner")
    await acme.sign_in(leo, acme.address("leo"), groups=["chiefs"])
    known = (await acme.call("POST", path, {"name": "Okta"}, user=leo)).json()["token"]
    kept = await acme.scim_token()
    assert (await acme.scim("GET", "/Users", token=known)).status_code == 200

    page = f"/v1/admin/users/{leo}"
    if how == "removed":
        gone = await acme.call("DELETE", page)
        assert gone.json()["revoked"]["scim_tokens"] == 1
    elif how == "demoted":
        assert (
            "provisioning tokens"
            in (await acme.call("PATCH", page, {"role": "admin"})).json()["note"]
        )
    else:
        await acme.sign_in(leo, acme.address("leo"), groups=[])

    assert (await acme.scim("GET", "/Users", token=known)).status_code == 401
    assert (await acme.scim("GET", "/Users", token=kept)).status_code == 200


@pytest.mark.parametrize(
    "model",
    [
        GroupMappingModel,
        IdentityMemberModel,
        ScimTokenModel,
        ScimUserModel,
        ScimGroupModel,
        ScimGroupMemberModel,
    ],
)
async def test_each_table_is_its_organizations_alone(
    acme: Company, other: Company, model: Any
) -> None:
    await acme.gives("eng", role="member")
    person = await acme.provision("lea")
    await acme.sign_in(_subject(), acme.address("lea"), groups=["eng"])
    group = {"displayName": "eng", "members": [{"value": person}]}
    await acme.scim("POST", "/Groups", group)
    await assert_isolated(acme.db, model, acme.id, other.id)
    rows = {
        GroupMappingModel: {"id": "m1", "group_name": "g", "role": "admin", "created_by": "x"},
        IdentityMemberModel: {"user_id": acme.owner},
        ScimTokenModel: {"id": "t1", "name": "n", "secret_hash": "h", "created_by": "x"},
        ScimUserModel: {"id": "u1", "user_name": "n"},
        ScimGroupModel: {"id": "g1", "display_name": "n"},
        ScimGroupMemberModel: {"group_id": "g1", "scim_user_id": "u1"},
    }
    await assert_cannot_write_into(acme.db, other.id, model(org_id=acme.id, **rows[model]))


async def test_a_member_elsewhere_keeps_their_place_there(acme: Company, other: Company) -> None:
    """Somebody who belongs to both organizations leaves only the one whose provider says so."""
    both, mail = _subject(), acme.address("both")
    await acme.sign_in(both, mail)
    async with other.db.session(tenant_org_id=other.id) as session:
        await ensure_membership(session, both, other.id, "admin")
    person = await acme.provision("both")
    await acme.scim("DELETE", f"/Users/{person}")
    assert (await acme.role(both), await other.role(both)) == (None, "admin")


async def test_a_group_is_found_the_way_providers_ask_for_it_and_never_another_organizations(
    acme: Company, other: Company
) -> None:
    lea, max_ = await acme.provision("lea"), await acme.provision("max")

    async def push(where: Company, name: str, external_id: str, *members: str) -> str:
        said = {"displayName": name, "externalId": external_id}
        said["members"] = [{"value": member} for member in members]  # type: ignore[assignment]
        made = await where.scim("POST", "/Groups", said)
        assert made.status_code == 201, made.text
        return str(made.json()["id"])

    eng = await push(acme, "Engineering", "guid-eng", lea)
    ops = await push(acme, 'Ops "and" \\ co', "guid-ops", max_)
    theirs = await push(other, "Engineering", "guid-eng", await other.provision("lea"))

    async def found(query: str) -> list[str]:
        page = await acme.scim("GET", f"/Groups?{query}")
        assert page.status_code == 200, page.text
        assert page.json()["totalResults"] == len(page.json()["Resources"])
        return [group["id"] for group in page.json()["Resources"]]

    # Okta looks a group up by its name before it pushes it, Entra ID by either identifier.
    assert await found('filter=displayName eq "ENGINEERING"') == [eng]
    quoted = json.dumps('Ops "and" \\ co')
    assert await found(f"filter=displayName eq {quoted}") == [ops]
    assert await found('filter=externalId eq "guid-eng"&excludedAttributes=members') == [eng]
    assert await found('filter=externalId eq "GUID-ENG"') == []
    urn = "urn:ietf:params:scim:schemas:core:2.0:Group:displayName"
    assert await found(f'filter={urn} eq "Engineering"') == [eng]
    # Entra ID asks whether somebody is in a group.
    assert await found(f'filter=id eq "{eng}" and members eq "{lea}"') == [eng]
    assert await found(f'filter=id eq "{eng}" and members eq "{max_}"') == []
    assert await found(f'filter=members.value eq "{max_}"') == [ops]
    assert await found(f'filter=id eq "{theirs}"') == []
    assert await found("filter=displayName eq \"x' OR '1'='1\"") == []

    for query in ('meta.created eq "1"', 'displayName eq "Engineering" and owner eq "lea"'):
        refused = await acme.scim("GET", f"/Groups?filter={query}")
        assert (refused.status_code, refused.json()["scimType"]) == (400, "invalidFilter"), query
