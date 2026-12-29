"""Which skill a name means, one skill per name, who may change them, and deciding proposals.

Through the real application; with ``TEST_DATABASE_URL`` the stores are PostgreSQL.
"""

from __future__ import annotations

import asyncio
import io
import uuid
import zipfile
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from api.main import app
from api.services import proposals
from api.services.audit import AuditService
from api.services.proposals import BoundProposals, proposal_store
from api.services.skills_lookup import _find_visible_skill, list_visible_skills
from fastapi.testclient import TestClient

from specifications.interfaces.proposals import ChangeProposal, ProposalEdit
from tests.support.fake_source import FakeRepository, install, skill_md

PROMPT = "You answer data questions.\nAlways answer in English."


def _me(org: str) -> str:
    # A person of their own per organization: a user id belongs to one.
    return f"u_{org}"


def _as(org: str, user: str = "", role: str = "admin") -> dict[str, str]:
    return {"X-Tenant-Org-Id": org, "X-Tenant-User-Id": user or _me(org), "X-User-Role": role}


@pytest.fixture
def org() -> str:
    return f"rev_{uuid.uuid4().hex[:8]}"


@pytest.fixture
def client(org: str) -> Iterator[TestClient]:
    with TestClient(app, raise_server_exceptions=False) as c:
        # The organization exists before any test sends requests at once.
        c.get("/v1/skills", headers=_as(org))
        yield c


def _db() -> Any:
    return getattr(app.state, "db_manager", None)


def _call(client: TestClient, make: Any) -> Any:
    """On the application's own event loop: its database engine belongs to that loop."""
    assert client.portal is not None
    return client.portal.call(make)


def _save(client: TestClient, org: str, name: str, body: str, **fields: Any) -> Any:
    user, role = fields.pop("user", ""), fields.pop("role", "admin")
    return client.post(
        "/v1/skills",
        json={"title": name, "body": body, "scope": "org", **fields},
        headers=_as(org, user, role),
    )


def _team(client: TestClient, org: str, name: str) -> str:
    created = client.post("/v1/teams", json={"name": name}, headers=_as(org))
    assert created.status_code == 201, created.text
    team_id = str(created.json()["id"])
    member = client.put(
        f"/v1/teams/{team_id}/members/{_me(org)}", json={"role": "admin"}, headers=_as(org)
    )
    assert member.status_code == 200, member.text
    return team_id


def _loaded(client: TestClient, org: str, **kw: Any) -> str | None:
    async def find() -> str | None:
        found = await _find_visible_skill(_db(), org, _me(org), "deploy", **kw)
        return found.body if found else None

    return str(_call(client, find) or "") or None


def test_a_name_means_the_personal_skill_then_the_teams_then_the_organizations(
    client: TestClient, org: str
) -> None:
    ids = {"org": _save(client, org, "deploy", "from org").json()["id"]}
    team = _team(client, org, "Platform")
    assert _loaded(client, org) == "from org"
    ids["team"] = _save(client, org, "deploy", "from team", scope="team", team_id=team).json()["id"]
    assert _loaded(client, org) == "from team"
    ids["user"] = _save(client, org, "deploy", "from me", scope="user").json()["id"]
    assert _loaded(client, org) == "from me"

    # An agent's list applies before the order: it is never offered a skill it cannot load.
    assert _loaded(client, org, allowed_ids=[ids["org"]]) == "from org"
    assert _loaded(client, org, allowed_ids=[ids["org"], ids["team"]]) == "from team"

    async def listed() -> list[str]:
        found = await list_visible_skills(_db(), org, _me(org), [ids["org"]])
        return [name for name, _ in found]

    assert _call(client, listed) == ["deploy"]

    skills = {s["id"]: s for s in client.get("/v1/skills", headers=_as(org)).json()}
    assert skills[ids["user"]]["overrides"] == ["team", "org"]
    assert skills[ids["org"]]["overridden_by"] == "user"


def test_a_skill_moved_to_another_owner_does_not_show_what_it_held_before(
    client: TestClient, org: str
) -> None:
    skill_id = _save(client, org, "notes", "token: invented-not-a-secret", scope="user").json()[
        "id"
    ]
    url = f"/v1/skills/{skill_id}/versions"
    _save(client, org, "notes", "cleaned", scope="user", id=skill_id)
    assert client.get(url, headers=_as(org)).json(), "its owner can go back"

    moved = _save(client, org, "notes", "cleaned", id=skill_id)

    assert moved.status_code == 200, moved.text
    colleague = client.get(url, headers=_as(org, f"bob_{org}", "developer"))
    assert colleague.status_code == 200 and colleague.json() == []


def test_an_owner_has_one_skill_per_name_however_many_save_it_at_once(
    client: TestClient, org: str
) -> None:
    async def together() -> list[int]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            body = {"title": "alpha", "body": "# Steps", "scope": "org"}
            answers = await asyncio.gather(
                *(http.post("/v1/skills", json=body, headers=_as(org)) for _ in range(4))
            )
        return [answer.status_code for answer in answers]

    assert _call(client, together) == [200, 200, 200, 200]
    names = [s["name"] for s in client.get("/v1/skills", headers=_as(org)).json()]
    assert names == ["alpha"]

    other = _save(client, org, "beta", "b").json()
    renamed = _save(client, org, "alpha", "b", id=other["id"])
    assert renamed.status_code == 409 and "alpha" in renamed.json()["detail"]
    assert _save(client, org, "beta", "again").json()["id"] == other["id"]


def test_imports_of_one_skill_at_once_leave_one(client: TestClient, org: str) -> None:
    repo = FakeRepository()
    repo.commit({"a/SKILL.md": skill_md("alpha", "A")})
    install(app, repo)
    source = client.post(
        "/v1/external-sources", json={"repository": repo.repository}, headers=_as(org)
    ).json()

    async def together() -> list[int]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            url = f"/v1/external-sources/{source['id']}/import"
            body = {"paths": ["a"], "scope": "org"}
            answers = await asyncio.gather(
                *(http.post(url, json=body, headers=_as(org)) for _ in range(4))
            )
        return [answer.status_code for answer in answers]

    statuses = _call(client, together)
    assert 200 in statuses and set(statuses) <= {200, 409, 422}, statuses
    assert [s["name"] for s in client.get("/v1/skills", headers=_as(org)).json()] == ["alpha"]


def test_a_viewer_changes_neither_sources_nor_skills(client: TestClient, org: str) -> None:
    repo = FakeRepository()
    repo.commit({"a/SKILL.md": skill_md("alpha", "A")})
    install(app, repo)
    mine = _save(client, org, "mine", "x", scope="user").json()
    viewer = _as(org, role="viewer")
    markdown = skill_md("new", "N")
    refused = [
        ("POST", "/v1/external-sources", {"repository": repo.repository, "scope": "user"}),
        ("PUT", "/v1/external-sources/src_x", {"name": "n"}),
        ("DELETE", "/v1/external-sources/src_x", None),
        ("POST", "/v1/external-sources/src_x/sync", None),
        ("POST", "/v1/external-sources/src_x/import", {"paths": ["a"]}),
        ("POST", "/v1/skills", {"title": "n", "body": "b", "scope": "user"}),
        ("POST", "/v1/skills/import", {"markdown": markdown, "scope": "user"}),
        ("DELETE", f"/v1/skills/{mine['id']}", None),
        ("POST", f"/v1/skills/{mine['id']}/change-request", {"body": "b", "description": ""}),
        ("POST", f"/v1/skills/{mine['id']}/versions/skv_x/restore", None),
        ("POST", "/v1/proposals/prop_x/approve", {}),
        ("POST", "/v1/proposals/prop_x/reject", {}),
    ]
    for method, path, body in refused:
        response = client.request(method, path, json=body, headers=viewer)
        assert response.status_code == 403, f"{method} {path}: {response.status_code}"
    assert client.get("/v1/skills", headers=viewer).status_code == 200


def _archive(flag_bits: int = 0, compression: int = 0) -> bytes:
    """A zip whose entry claims to be encrypted, or compressed by a method Python lacks."""
    held = io.BytesIO()
    with zipfile.ZipFile(held, "w") as archive:
        archive.writestr("SKILL.md", skill_md("z", "Z"))
    data = bytearray(held.getvalue())
    for signature, flags, method in ((b"PK\x03\x04", 6, 8), (b"PK\x01\x02", 8, 10)):
        at = data.index(signature)
        data[at + flags] |= flag_bits
        if compression:
            data[at + method] = compression
    return bytes(data)


@pytest.mark.parametrize(
    "data", [_archive(flag_bits=1), _archive(compression=97)], ids=["password", "method"]
)
def test_an_archive_that_cannot_be_unpacked_is_refused_with_the_reason(
    client: TestClient, org: str, data: bytes
) -> None:
    response = client.post("/v1/skills/parse", files={"file": ("s.zip", data)}, headers=_as(org))
    assert response.status_code == 422, response.text
    assert "cannot be read" in response.json()["detail"]


# -- proposals -------------------------------------------------------------------------------


def _agent(client: TestClient, org: str, prompt: str = PROMPT, **fields: Any) -> str:
    created = client.post(
        "/v1/agents",
        json={
            "id": f"persona-{org}",
            "name": "Data assistant",
            "role_title": "Data assistant",
            "system_prompt": prompt,
            "model": "",
            "scope": "org",
            "proposes_changes": True,
            **fields,
        },
        headers=_as(org),
    )
    assert created.status_code == 200, created.text
    return str(created.json()["id"])


def _stage(client: TestClient, org: str, agent_id: str, skill: str = "") -> str:
    async def propose() -> str:
        old = "Use the replica." if skill else "Always answer in English."
        return await BoundProposals(
            db_mgr=_db(),
            org_id=org,
            agent_id=agent_id,
            session_id=None,
            requested_by=_me(org),
            audit=AuditService(None),
        ).propose(
            "skill" if skill else "instructions",
            skill,
            [ProposalEdit(old, "Reply briefly.")],
            "s",
            "r",
        )

    message = str(_call(client, propose))
    assert "waiting for review" in message, message
    return message.split()[1]


@pytest.mark.parametrize("target", ["instructions", "skill"])
def test_an_edited_approval_made_against_an_older_text_is_refused(
    client: TestClient, org: str, target: str
) -> None:
    skill = _save(client, org, "queries", "Use the replica.").json()
    agent_id = _agent(client, org)
    proposal_id = _stage(client, org, agent_id, "queries" if target == "skill" else "")
    url = f"/v1/proposals/{proposal_id}"
    opened = client.get(url, headers=_as(org)).json()

    # Someone adds a safety rule after the reviewer opened the proposal.
    newer = opened["current_content"] + "\nNEVER run destructive queries."
    if target == "skill":
        assert _save(client, org, "queries", newer, id=skill["id"]).status_code == 200
    else:
        _agent(client, org, prompt=newer)

    for base_version in (None, opened["current_version"]):
        stale = client.post(
            f"{url}/approve",
            json={"content": "Reply briefly.", "base_version": base_version},
            headers=_as(org),
        )
        assert stale.status_code == 409, stale.text

    reopened = client.get(url, headers=_as(org)).json()
    assert reopened["current_content"] == newer and reopened["status"] == "pending"
    assert reopened["decided_by"] is None
    approved = client.post(
        f"{url}/approve",
        json={"content": "Reviewed.", "base_version": reopened["current_version"]},
        headers=_as(org),
    )
    assert approved.status_code == 200, approved.text


@pytest.mark.parametrize("second", ["approve", "reject"])
def test_of_two_reviewers_deciding_at_once_one_takes_effect(
    client: TestClient, org: str, second: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_id = _agent(client, org)
    proposal_id = _stage(client, org, agent_id)
    apply, applied = proposals._apply, []

    async def slow(*args: Any) -> str:
        applied.append(1)
        await asyncio.sleep(0.3)  # opening a pull request takes a while
        return await apply(*args)

    monkeypatch.setattr(proposals, "_apply", slow)

    async def together() -> list[int]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            url = f"/v1/proposals/{proposal_id}"

            async def later() -> httpx.Response:
                await asyncio.sleep(0.1)
                return await http.post(f"{url}/{second}", json={}, headers=_as(org, "u2"))

            answers = await asyncio.gather(
                http.post(f"{url}/approve", json={}, headers=_as(org)), later()
            )
        return [answer.status_code for answer in answers]

    assert _call(client, together) == [200, 409]
    assert applied == [1]
    decided = client.get(f"/v1/proposals/{proposal_id}", headers=_as(org)).json()
    assert decided["status"] == "approved" and decided["decided_by"] == _me(org)


def test_a_change_that_fails_leaves_the_proposal_to_be_decided(
    client: TestClient, org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    proposal_id = _stage(client, org, _agent(client, org))

    async def failing(*args: Any) -> str:
        raise RuntimeError("the store went away")

    monkeypatch.setattr(proposals, "_apply", failing)
    url = f"/v1/proposals/{proposal_id}"
    assert client.post(f"{url}/approve", json={}, headers=_as(org)).status_code == 500
    monkeypatch.undo()
    assert client.post(f"{url}/approve", json={}, headers=_as(org)).status_code == 200


def test_newer_proposals_of_others_do_not_hide_an_older_one(client: TestClient, org: str) -> None:
    mine = _save(client, org, "mine", "Use the replica.", scope="user", user="bob", role="member")
    assert mine.status_code == 200, mine.text

    def proposal(number: int, target: str) -> ChangeProposal:
        return ChangeProposal(
            id=f"prop_{org}_{number}",
            org_id=org,
            agent_id="a",
            target_kind="skill",
            target_id=target,
            target_name="t",
            summary=str(number),
            rationale="",
            base_content="",
            proposed_content="",
            edits=[],
            requested_by="bob",
            created_at=1000 + number,
        )

    theirs = _save(client, org, "theirs", "x").json()["id"]

    async def fill() -> None:
        store = proposal_store(_db())
        await store.create(proposal(0, mine.json()["id"]))
        for number in range(1, 151):
            await store.create(proposal(number, theirs))

    _call(client, fill)
    listed = client.get("/v1/proposals", headers=_as(org, "bob", "member")).json()["proposals"]
    assert [p["id"] for p in listed] == [f"prop_{org}_0"]
