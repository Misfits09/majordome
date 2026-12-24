"""A team's administrators have an administrator's rights on the sessions of the team's missions,
and on no other session: not on one that a person merely shared with the team."""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest
from api.services import teams
from api.services.mission_records import RunStore

from specifications.interfaces.session import SessionRecord
from tests.support.missions import MissionDeployment


@pytest.fixture
def deployment() -> Iterator[MissionDeployment]:
    teams.reset_memory_teams()
    RunStore._MEMORY.clear()
    yield MissionDeployment()
    teams.reset_memory_teams()
    RunStore._MEMORY.clear()


async def _listed(client: httpx.AsyncClient) -> set[str]:
    return {s["session_id"] for s in (await client.get("/v1/sessions")).json()}


async def test_team_administrators_administer_their_teams_runs_only(
    deployment: MissionDeployment,
) -> None:
    org = deployment.org
    team = await teams.create_team(None, org, "Platform", "", "lead")
    other = await teams.create_team(None, org, "Sales", "", "rival")
    await teams.set_team_member(None, org, team.id, "mel", "member")
    await teams.set_team_member(None, org, team.id, "vic", "admin")
    await teams.set_team_member(None, org, other.id, "rival", "admin")
    await teams.set_team_member(None, org, team.id, "lead", "admin")

    async with (
        deployment.client("lead", "member") as lead,
        deployment.client("mel", "member") as member,
        deployment.client("rival", "member") as rival,
        deployment.client("vic", "viewer") as viewer,
    ):
        body = {"name": "Digest", "scope": "team", "team_id": team.id}
        mission = (await lead.post("/v1/missions", json=body)).json()
        run = (await lead.post(f"/v1/missions/{mission['id']}/run", json={})).json()
        await deployment.quiet()
        path = f"/v1/sessions/{run['session_id']}"
        nobody = {"org_wide": False, "emails": [], "team_ids": []}

        # The run's session belongs to the mission's service member, so nobody owns it.
        for refused in (member, rival, viewer):
            assert (await refused.put(f"{path}/sharing", json=nobody)).status_code == 403
            assert (await refused.delete(path)).status_code == 403
        assert run["session_id"] in await _listed(member)

        assert (await lead.put(f"{path}/sharing", json=nobody)).status_code == 200
        assert run["session_id"] in await _listed(lead), "no longer shared, still administered"
        for refused in (member, rival, viewer):
            assert run["session_id"] not in await _listed(refused)
            assert (await refused.get(path)).status_code == 403
        supervised = await lead.patch(path, json={"metadata": {"permission_mode": "plan"}})
        assert supervised.status_code == 200, supervised.text

        # Someone's own session, shared with the team: theirs to share and delete.
        await deployment.state.session_store.create_session(
            SessionRecord("s_mine", org, "mel", "Mine", metadata={"shared_teams": [team.id]})
        )
        assert (await lead.get("/v1/sessions/s_mine")).status_code == 200
        assert (await lead.delete("/v1/sessions/s_mine")).status_code == 403
        assert (await lead.put("/v1/sessions/s_mine/sharing", json=nobody)).status_code == 403

        assert (await lead.delete(path)).status_code == 200
        assert (await lead.get(path)).status_code == 404
