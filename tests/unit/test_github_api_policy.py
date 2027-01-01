"""``github_api`` is judged on what GitHub will receive, however the call is spelled.

Driven through the registry with GitHub recorded (``httpx.MockTransport``): a change is never
taken for a read, a forbidden endpoint is never reached through another spelling, a person is
asked before what cannot be taken back, and nobody is asked about a call that is refused.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from agent_core.context import ExecutionContext, current_execution_ctx
from agent_core.permissions import approval_needed
from agent_core.tools import github_client
from agent_core.tools.registry import ToolRegistry

from specifications.interfaces.agent import GithubAccess, GitPolicy, TurnCallbacks, TurnPolicy

READ, WRITE = "ghs_read_token", "ghs_write_token"
MERGE = 'mergePullRequest(input: {pullRequestId: "PR_1"}) { clientMutationId }'


class Session:
    """One turn's registry, with what reached GitHub and what a person was asked."""

    def __init__(self, mode: str, forge_writes: bool = True) -> None:
        self.sent: list[tuple[str, str, str, Any]] = []
        self.asked: list[tuple[str, str]] = []
        ctx = ExecutionContext(
            session_id="s",
            event_queue=asyncio.Queue(),
            parent_model="m",
            plan_mode=mode == "plan",
            policy=TurnPolicy(permission_mode=mode, git=GitPolicy(forge_writes=forge_writes)),
            callbacks=TurnCallbacks(
                github_access=self._read, github_write_access=self._write, approval=self._deny
            ),
        )
        # Each test runs in its own context copy, so the turn ends with it.
        current_execution_ctx.set(ctx)
        self.registry = ToolRegistry()

    async def _read(self) -> GithubAccess:
        return GithubAccess(READ)

    async def _write(self, repository: str) -> GithubAccess:
        return GithubAccess(WRITE)

    async def _deny(
        self, action_type: str, description: str, risk_level: str, details: object = None
    ) -> str:
        self.asked.append((description, risk_level))
        return "Denied by the user."

    def receive(self, request: httpx.Request) -> httpx.Response:
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        body = json.loads(request.content) if request.content else None
        self.sent.append((request.method, request.url.raw_path.decode(), token, body))
        return httpx.Response(200, json={"data": {}})

    async def github_api(self, **arguments: Any) -> str:
        return str(await self.registry.call_tool("github_api", arguments))


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Session]:
    real = httpx.AsyncClient

    def start(mode: str, forge_writes: bool = True) -> Session:
        made = Session(mode, forge_writes)
        monkeypatch.setattr(
            github_client.httpx,
            "AsyncClient",
            lambda **kwargs: real(transport=httpx.MockTransport(made.receive), **kwargs),
        )
        return made

    return start


DISGUISED_MUTATIONS = {
    "comment": f"# read\nmutation {{ {MERGE} }}",
    "comma": f",mutation {{ {MERGE} }}",
    "byte order mark": f"\ufeffmutation {{ {MERGE} }}",
    "after a query": f"query Q {{ viewer {{ login }} }} mutation M {{ {MERGE} }}",
    "fragment first": f"fragment F on PullRequest {{ id }} mutation {{ {MERGE} }}",
    "alias": f"mutation {{ viewer: {MERGE} }}",
    "root fragment": f"mutation {{ ...F }} fragment F on Mutation {{ {MERGE} }}",
    "inline fragment": f"mutation {{ ... on Mutation {{ {MERGE} }} }}",
    "not GraphQL": "mutation { mergePullRequest(",
    "subscription": "subscription { viewer { login } }",
}


@pytest.mark.parametrize("name", DISGUISED_MUTATIONS)
@pytest.mark.parametrize("mode, forge_writes", [("ask", True), ("plan", True), ("auto", False)])
async def test_a_disguised_mutation_never_runs_unasked(
    session: Any, name: str, mode: str, forge_writes: bool
) -> None:
    turn = session(mode, forge_writes)

    await turn.github_api(graphql=DISGUISED_MUTATIONS[name], repository="acme/app")

    assert turn.sent == []


async def test_a_query_holding_mutation_words_stays_a_read(session: Any) -> None:
    turn = session("ask")
    query = (
        '# mutation { deleteRef }\nquery { search(query: "} mutation { deleteSecret {", '
        "type: ISSUE, first: 1) { issueCount } }"
    )

    await turn.github_api(graphql=query)

    assert turn.asked == []
    [(method, _, token, body)] = turn.sent
    assert (method, token) == ("POST", READ)
    # What is sent is the document that was judged: no comment left to be read differently.
    assert "#" not in body["query"] and "} mutation { deleteSecret {" in body["query"]


async def test_a_refused_mutation_is_judged_by_its_fields_not_its_text(session: Any) -> None:
    turn = session("bypass")

    refused = await turn.github_api(
        graphql="mutation { x: deleteRepository(input: {}) { clientMutationId } }",
        repository="acme/app",
    )
    await turn.github_api(
        graphql='mutation { updateIssue(input: {body: "updateRepository"}) { x } }',
        repository="acme/app",
    )

    assert "available to the agent" in refused
    assert [token for _, _, token, _ in turn.sent] == [WRITE]


OUTSIDE_A_REPOSITORYS_WORK = [
    "createRepository",
    "cloneTemplateRepository",
    "createSponsorship",
    "createProjectV2",
    "transferIssue",
    "createCheckRun",
]


@pytest.mark.parametrize("name", OUTSIDE_A_REPOSITORYS_WORK)
async def test_only_mutations_on_a_repositorys_work_are_run(session: Any, name: str) -> None:
    turn = session("bypass")
    allowed = "createCommitOnBranch(input: {}) { x }"

    refused = await turn.github_api(
        graphql=f"mutation {{ {allowed} harmless: {name}(input: {{}}) {{ x }} }}",
        repository="acme/app",
    )
    await turn.github_api(graphql=f"mutation {{ {allowed} }}", repository="acme/app")

    assert "Only GraphQL mutations on pull requests" in refused
    assert [token for _, _, token, _ in turn.sent] == [WRITE]


FORBIDDEN = [
    ("POST", "/repos/o/r/hooks#"),
    ("POST", "/repos/o/r/hooks%23"),
    ("GET", "/repos/o/r/actions/secrets#"),
    ("GET", "/repos/o/r/actions/secrets%23"),
    ("GET", "/repos/o/r%23/contents/x"),
    ("GET", "/repos/o/r/contents/x#y"),
    ("GET", "/repos/o/r/contents/%2523"),
    ("PUT", "/repos/o/r/branches/main%23/protection"),
    ("GET", "/repos/o/r/%68ooks"),
    ("GET", "/repos/o/r/HOOKS"),
    ("PUT", "/repos/o/r/issues/%2e%2e/collaborators/evil"),
    ("PUT", "/repos/o/r/issues/%252e%252e/collaborators/evil"),
    ("PUT", "/repos/o/r/issues/..%2Fcollaborators/evil"),
    ("PUT", "/repos/o/r/issues/./../collaborators/evil"),
    ("PUT", "/repos/o/r/issues\\..\\collaborators/evil"),
    ("PUT", "/repos/o/r/issues/%2e%2e/branches/main/protection"),
    ("POST", "/repos/o/r/%2e%2e/%2e%2e/%2e%2e/user/keys"),
    ("GET", "/repositories/1/hooks"),
    ("GET", "/repositories/1/actions/variables"),
    ("GET", "/organizations/1/actions/secrets"),
    ("POST", "/repos/o/r/actions/runners/registration-token"),
    ("PUT", "/repos/o/r/actions/permissions"),
    ("PUT", "/repos/o/r/environments/production"),
    ("PUT", "/repos/o/r%2Fissues/x"),
    ("PUT", "/repos/o/r/branches/feature/rename/protection"),
    ("PUT", "/repos/o/r/branches/feature%2Frename/protection"),
    ("DELETE", "/repos/o/r/branches/rename/rename/protection"),
    ("PATCH", "/repos/o/r/code-scanning/default-setup"),
    ("PUT", "/repos/o/r/pages"),
    ("GET", "/apps/x/installations"),
    ("POST", "/repos/o/r/hooks\n"),
    ("POST", "/repos/o/r/ho\toks"),
    ("GET", "/repos/o/r/environments/prod%2Feu/variables"),
    ("GET", "/repos/o/r/environments/prod%2feu/secrets"),
    ("GET", "/repos/o/r/environments/prod/eu/secrets"),
    ("GET", "/repos/o/r/environments/a%2Fsecrets"),
    ("GET", "/repos/o/r%2Fx/environments/prod%2Feu/variables"),
    ("GET", "/repos/o%2Fx/r/hooks"),
    ("GET", "/repos/o/r%2Factions%2Fsecrets"),
    ("GET", "/orgs/o%2Fx/actions/secrets"),
]


@pytest.mark.parametrize("method, path", FORBIDDEN)
async def test_a_forbidden_endpoint_is_not_reached_by_another_spelling(
    session: Any, method: str, path: str
) -> None:
    turn = session("bypass")

    out = await turn.github_api(method=method, path=path)

    # A trailing newline is only whitespace around the path: the call is still the refused one.
    assert turn.sent == [] and out.startswith("Error:")


@pytest.mark.parametrize(
    "method, path",
    [
        ("POST", "/repos/o/r/branches/feature/x/rename"),
        ("POST", "/repos/o/r/pages/builds"),
        ("POST", "/repos/o/r/generate"),
        ("POST", "/repos/o/r/code-scanning/sarifs"),
        ("POST", "/repos/o/r/dependency-graph/snapshots"),
        ("GET", "/repos/o/r/contents/C%23/x.cs"),
        ("DELETE", "/repos/o/r/issues/1/labels/C%23"),
        ("GET", "/repos/o/r/branches/fix%23123"),
        ("PATCH", "/repos/o/r/secret-scanning/alerts/2"),
        ("GET", "/installation/repositories"),
        ("GET", "/apps/some-app"),
    ],
)
async def test_an_ordinary_call_outside_the_usual_resources_still_works(
    session: Any, method: str, path: str
) -> None:
    turn = session("bypass")

    await turn.github_api(method=method, path=path)

    assert [sent for _, sent, _, _ in turn.sent] == [path]


async def test_an_ordinary_escape_is_sent_in_the_spelling_that_was_judged(session: Any) -> None:
    turn = session("bypass")

    await turn.github_api(method="DELETE", path="/repos/o/r/issues/1/labels/good first%20issue")
    await turn.github_api(path="/repos/o/r/branches/feature%2Fx?per_page=1")

    assert [path for _, path, _, _ in turn.sent] == [
        "/repos/o/r/issues/1/labels/good%20first%20issue",
        "/repos/o/r/branches/feature%2Fx",
    ]


SAME_EFFECT = [
    {"method": "PUT", "path": "/repos/acme/app/pulls/1/merge"},
    {"method": "PUT", "path": "/repos/acme/app/pulls/1%2Fx/merge"},
    {"method": "put", "path": "/repos/acme/app/pulls/1/%6Derge/"},
    {"method": "POST", "path": "/repos/acme/app/merges", "body": {"base": "main", "head": "x"}},
    {"method": "POST", "path": "/repos/acme/app/merge-upstream", "body": {"branch": "main"}},
    {"method": "PATCH", "path": "/repos/acme/app/git/refs/heads/main", "body": {"force": True}},
    {"method": "PATCH", "path": "/repos/acme/app/git/refs/heads/main", "body": {"force": "true"}},
    {"method": "PATCH", "path": "/repos/acme/app/git/refs/heads/main", "body": {"sha": "abc"}},
    {"method": "PATCH", "path": "/repos/acme/app/code-scanning/alerts/1", "body": {}},
    {"method": "PATCH", "path": "/repos/acme/app/dependabot/alerts/1", "body": {}},
    {"method": "POST", "path": "/repos/acme/app/generate", "body": {"name": "copy"}},
    {"method": "POST", "path": "/repos/acme/app/code-scanning/sarifs", "body": {}},
    {"method": "POST", "path": "/repos/acme/app/dependency-graph/snapshots", "body": {}},
    {"method": "DELETE", "path": "/repos/acme/app/git/refs/heads/x"},
    {"graphql": f"mutation {{ {MERGE} }}", "repository": "acme/app"},
    {"graphql": f"mutation {{ done: {MERGE} }}", "repository": "acme/app"},
    {"graphql": "mutation { deleteRef(input: {}) { x } }", "repository": "acme/app"},
    {"graphql": "mutation { updateRefs(input: {}) { x } }", "repository": "acme/app"},
    {"graphql": "mutation { enablePullRequestAutoMerge(input: {}) { x } }", "repository": "a/b"},
    {"graphql": "mutation { mergeBranch(input: {}) { x } }", "repository": "acme/app"},
]


@pytest.mark.parametrize("arguments", SAME_EFFECT)
async def test_merging_and_deleting_ask_in_the_default_mode_however_they_are_done(
    session: Any, arguments: dict[str, Any]
) -> None:
    turn = session("auto")

    await turn.github_api(**arguments)

    assert turn.sent == []
    assert [risk for _, risk in turn.asked] == ["critical"]
    merge = approval_needed("auto", "github_pull_request", {"actions": ["merge"]})
    assert merge is not None and merge.risk_level == "critical"


async def test_the_person_is_asked_about_the_call_that_will_be_sent(session: Any) -> None:
    turn = session("ask")

    await turn.github_api(method="POST", path="/repos/acme/app/iss%75es/?x=1", body={"t": 1})
    await turn.github_api(
        graphql="mutation { harmless: addReaction(input: {}) { x } }", repository="acme/app"
    )
    await turn.github_api(method="POST", path="/repos/acme/app/hooks", body={})

    assert [description for description, _ in turn.asked] == [
        "github_api: POST /repos/acme/app/issues",
        "github_api: GraphQL mutation addReaction on acme/app",
    ]
