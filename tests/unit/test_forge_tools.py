"""The ``forge_*`` tools on GitLab and Bitbucket: bounded whatever the forge sends, refused
without a credential, and classed like GitHub's for approvals and read-only runs."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import re
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from agent_core.context import ExecutionContext, current_execution_ctx
from agent_core.dispatcher import ToolDispatcher
from agent_core.permissions import approval_needed, changes_forge
from agent_core.tools.forge import FORGE_TOOLS
from agent_core.tools.registry import ToolRegistry
from agent_core.tools.repository import InvalidRepositoryError, parse_any_repository
from api.services.ci_state import forge_verdict
from api.services.forge_access import forge_access_of
from api.services.git_credentials import GitCredentialBundle, resolve_session_git_credentials
from git_engine import forge_http
from git_engine.bitbucket import BitbucketHost, BitbucketSettings
from git_engine.config import GitEngineSettings
from git_engine.engine import GitEngine
from git_engine.gitlab import GitLabHost, GitLabSettings
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.agent import TurnCallbacks
from specifications.interfaces.automation import unmarked_comment

GITLAB = "https://gitlab.example.com/group/sub/app"
BITBUCKET = "https://bitbucket.org/acme/app"
Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture
def serve(monkeypatch: pytest.MonkeyPatch) -> Callable[[Handler], None]:
    def use(handler: Handler) -> None:
        real = httpx.AsyncClient
        monkeypatch.setattr(
            forge_http.httpx,
            "AsyncClient",
            lambda **kwargs: real(transport=httpx.MockTransport(handler), **kwargs),
        )

    return use


def _engine(token: str = "") -> GitEngine:
    engine = GitEngine(settings=GitEngineSettings())
    engine.forges = {
        "gitlab": GitLabHost(GitLabSettings(url="https://gitlab.example.com", token=token)),
        "bitbucket": BitbucketHost(BitbucketSettings(webhook_secret="s")),
    }
    return engine


async def _call(tool: str, arguments: dict[str, Any], tokens: dict[str, str] | None = None) -> str:
    bundle = GitCredentialBundle(None, "public", "A", "a@x.io")
    bundle.forge_tokens = {"gitlab": "t", "bitbucket": "t"} if tokens is None else tokens
    registry = ToolRegistry(driver=FakeSandboxDriver(), session_id="s1")
    registry.bind_git_engine(_engine())
    context = ExecutionContext(
        session_id="s1",
        event_queue=asyncio.Queue(),
        parent_model="m",
        callbacks=TurnCallbacks(forge_access=forge_access_of(bundle)),
    )
    token = current_execution_ctx.set(context)
    try:
        offered = {t.name for t in registry.get_tool_definitions()}
        assert bool(offered & FORGE_TOOLS) is bool(bundle.forge_tokens)
        return str(await registry.call_tool(tool, arguments))
    finally:
        current_execution_ctx.reset(token)


# As gitlab.com's runner 19.7 writes it.
GITLAB_TRACE = (
    "2026-12-13T09:56:23.594824Z 01O \x1b[32;1mSkipping Git submodules setup\x1b[0;m\n"
    "2026-12-13T09:56:23.870504Z 00O section_end:1797155783:get_sources\r\x1b[0K\n"
    "2026-12-13T09:56:23.871188Z 00O+section_start:1797155783:step_script\r\x1b[0K\n"
    '2026-12-13T09:56:23.871196Z 00O+\x1b[0K\x1b[36;1mExecuting "step_script"\x1b[0;m\x1b[0;m\n'
    "2026-12-13T09:56:24.070099Z 01O \x1b[32;1m$ pytest\x1b[0;m\n"
    "2026-12-13T09:56:24.070100Z 01E     indented 2026-12-13T09:56:24Z stays\n"
    "2026-12-13T09:56:24.504244Z 00O \x1b[31;1mERROR: Job failed: exit code 1\x1b[0;m\n"
)


async def test_a_gitlab_log_is_only_what_the_job_said(
    serve: Callable[[Handler], None],
) -> None:
    serve(lambda _request: httpx.Response(200, text=GITLAB_TRACE))
    log = await _call("forge_ci", {"repository": GITLAB, "action": "job_log", "job_id": "9"})
    assert log.splitlines() == [
        "Skipping Git submodules setup",
        'Executing "step_script"',
        "$ pytest",
        "    indented 2026-12-13T09:56:24Z stays",
        "ERROR: Job failed: exit code 1",
    ]


@pytest.mark.parametrize(
    ("status", "bridge", "verdict"),
    [("failed", "failed", "failed"), ("failed", None, "failed"), ("running", None, "pending")],
)
async def test_a_gitlab_pipeline_that_has_not_succeeded_never_reads_as_passed(
    serve: Callable[[Handler], None], status: str, bridge: str | None, verdict: str
) -> None:
    """A child pipeline is reached through a trigger job, which the job list leaves out."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/pipelines"):
            return httpx.Response(200, json=[{"id": 5, "status": status}])
        if path.endswith("/bridges"):
            found = [{"id": 2, "stage": "test", "name": "child", "status": bridge}]
            return httpx.Response(200, json=found if bridge else [])
        return httpx.Response(200, json=[{"id": 1, "name": "lint", "status": "success"}])

    serve(handler)
    jobs = await _engine().forges["gitlab"].jobs("group/sub/app", "a" * 40, "t")

    assert forge_verdict(jobs).state == verdict
    if bridge:
        assert [(job.id, job.name) for job in jobs if job.state == "failure"] == [
            ("", "test/child")
        ]


async def test_a_token_without_a_scope_is_told_which_one(
    serve: Callable[[Handler], None],
) -> None:
    """Bitbucket's write scopes do not include reading, which its answer says."""
    error = {
        "message": "Your credentials lack one or more required privilege scopes.",
        "detail": {
            "required": ["read:repository:bitbucket"],
            "granted": ["write:repository:bitbucket", "read:user:bitbucket"],
        },
    }
    answers = [
        httpx.Response(403, json={"type": "error", "error": error}),
        httpx.Response(403, text="<html>blocked</html>"),
    ]
    serve(lambda _request: answers.pop(0))
    said = await _call("forge_read_file", {"repository": BITBUCKET, "path": "README.md"})
    assert "the token lacks read:repository:bitbucket" in said

    said = await _call("forge_read_file", {"repository": BITBUCKET, "path": "README.md"})
    assert "missing, expired or not allowed" in said


async def test_the_largest_answers_stay_bounded(serve: Callable[[Handler], None]) -> None:
    huge = "x" * 30_000

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        page = int(request.url.params.get("page", 1))
        if path.endswith("/trace"):
            return httpx.Response(200, text=huge + "\nAssertionError: the cause")
        if path.endswith("/diffs"):
            many = [{"new_path": f"f{page}_{i}.py", "diff": huge} for i in range(100)]
            return httpx.Response(200, json=many)
        if path.endswith("/discussions"):
            note = {"body": huge, "author": {"username": "eve"}}
            many = [{"id": f"d{page}_{i}", "notes": [note] * 60} for i in range(100)]
            return httpx.Response(200, json=many)
        return httpx.Response(
            200, json={"iid": 1, "title": huge, "description": huge, "sha": "c1", "state": "opened"}
        )

    serve(handler)
    log = await _call("forge_ci", {"repository": GITLAB, "action": "job_log", "job_id": "9"})
    assert log.endswith("AssertionError: the cause") and len(log) < 13_000
    for action in ("view", "diff", "threads"):
        text = await _call(
            "forge_change_request", {"repository": GITLAB, "number": 1, "actions": [action]}
        )
        assert 0 < len(text) < 25_000, action
    assert "10 of" in await _call(
        "forge_change_request", {"repository": GITLAB, "number": 1, "actions": ["diff"]}
    )


async def test_a_bitbucket_page_elsewhere_never_gets_the_credential(
    serve: Callable[[Handler], None],
) -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        comment = {"id": 1, "content": {"raw": "hi"}, "user": {"nickname": "bob"}}
        return httpx.Response(
            200, json={"values": [comment], "next": "https://evil.example/2.0/steal"}
        )

    serve(handler)
    text = await _call(
        "forge_change_request", {"repository": BITBUCKET, "number": 1, "actions": ["threads"]}
    )
    assert "bob: hi" in text and set(asked) == {"api.bitbucket.org"}


async def test_a_comment_on_an_unchanged_line_is_kept_in_the_review(
    serve: Callable[[Handler], None],
) -> None:
    posted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"iid": 1, "diff_refs": {"head_sha": "h"}})
        body = json.loads(request.content or b"{}")
        if request.url.path.endswith("/discussions") and body["position"]["new_line"] == 99:
            return httpx.Response(400, json={"message": "line_code can't be blank"})
        posted.append(body.get("body", request.url.path))
        return httpx.Response(201, json={"id": 1})

    serve(handler)
    comments = [{"path": "a.py", "line": n, "body": f"about {n}"} for n in (2, 99)]
    said = await _call(
        "forge_change_request",
        {"repository": GITLAB, "number": 1, "actions": ["review"], "event": "request_changes",
         "body": "Two things.", "review_comments": comments},
    )  # fmt: skip
    assert "1 inline; 1 on lines the diff does not change" in said
    assert unmarked_comment(posted[0]) == "about 2"
    assert "Changes requested" in posted[1] and "`a.py:99` about 99" in posted[1]


async def test_a_review_is_written_answered_and_settled_on_bitbucket(
    serve: Callable[[Handler], None],
) -> None:
    """Over what Bitbucket keeps: the agent reads back the threads its review opened."""
    pull = "/2.0/repositories/acme/app/pullrequests/7"
    kept: list[dict[str, Any]] = []
    verdicts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"]
        what = request.url.path.removeprefix(pull)
        if request.method == "GET" and what == "/comments":
            return httpx.Response(200, json={"values": kept})
        if request.method == "POST" and what == "/comments":
            body = json.loads(request.content)
            if (body.get("inline") or {}).get("to") == 99:
                return httpx.Response(400, json={"error": {"message": "not in the diff"}})
            kept.append({"id": len(kept) + 1, "user": {"nickname": "bot"}, **body})
            return httpx.Response(201, json=kept[-1])
        if request.method == "POST" and what in ("/approve", "/request-changes"):
            verdicts.append(what)
            return httpx.Response(200, json={})
        if request.method == "POST" and (named := re.fullmatch(r"/comments/(\d+)/resolve", what)):
            kept[int(named[1]) - 1]["resolution"] = {"type": "comment_resolution"}
            return httpx.Response(200, json={})
        return httpx.Response(404, json={"error": {"message": f"{request.method} {what}"}})

    async def change(action: str, **fields: Any) -> str:
        return await _call(
            "forge_change_request",
            {"repository": BITBUCKET, "number": 7, "actions": [action], **fields},
        )

    serve(handler)
    comments = [{"path": "a.py", "line": n, "body": f"about {n}"} for n in (2, 5, 99)]
    said = await change(
        "review", event="request_changes", body="Three things.", review_comments=comments
    )
    assert "2 inline; 1 on lines the diff does not change" in said
    assert verdicts == ["/request-changes"]

    await change("reply", thread_id="1", body="Fixed.")
    await change("resolve", thread_id="1")
    assert "Give the thread id" in await change("reply", thread_id="../7/merge", body="x")

    read = (await change("threads")).split("thread ")
    assert [block.split("\n")[0] for block in read[1:]] == [
        "2 [open] a.py:5", "3 [open]", "1 [resolved] a.py:2",
    ]  # fmt: skip
    assert "Three things." in read[2] and "`a.py:99` about 99" in read[2]
    assert "about 2" in read[3] and "Fixed." in read[3]

    await change("review", event="approve")
    assert verdicts[1:] == ["/approve"] and len(kept) == 4, "an approval needs no words"


async def test_without_a_credential_nothing_is_sent(serve: Callable[[Handler], None]) -> None:
    serve(lambda request: pytest.fail("a request left without a credential"))
    read = {"repository": BITBUCKET, "number": 1, "actions": ["view"]}
    assert "no Bitbucket credential" in await _call("forge_change_request", read, {"gitlab": "t"})
    assert "not available" in await _call("forge_change_request", read, {})
    github = {**read, "repository": "https://github.com/acme/app"}
    assert "github_* tools" in await _call("forge_change_request", github)


def test_a_batch_is_as_risky_as_its_riskiest_action() -> None:
    def call(*actions: str) -> dict[str, Any]:
        return {"repository": GITLAB, "actions": list(actions)}

    tool = "forge_change_request"
    assert not changes_forge(tool, call("view", "threads", "diff"))
    assert changes_forge(tool, call("threads", "reply"))
    assert approval_needed("ask", tool, call("threads")) is None
    assert approval_needed("auto", tool, call("threads", "reply")) is None
    merge = approval_needed("auto", tool, call("view", "merge"))
    assert merge is not None and merge.risk_level == "critical"
    assert changes_forge("forge_ci", {"action": "retry"})
    assert changes_forge("git_push", {}) and not changes_forge("git_commit", {})
    assert not changes_forge("forge_issues", {"action": "view"})


async def test_the_deployments_token_is_its_organizations_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def tokens(org: str) -> dict[str, str]:
        bundle = await resolve_session_git_credentials("u1", org, _engine(token="shared"), None, {})
        return bundle.forge_tokens

    assert await tokens("org-a") == {"gitlab": "shared"}
    monkeypatch.setenv("FORGE_TOKENS_ORG_ID", "org-a")
    assert await tokens("org-a") == {"gitlab": "shared"}
    assert await tokens("org-b") == {}


def test_a_repository_is_taken_from_a_known_forge_only() -> None:
    forge_of = _engine().forge_of
    assert parse_any_repository(f"{GITLAB}.git", forge_of).slug == "group/sub/app"
    assert parse_any_repository("acme/app", forge_of).url == "https://github.com/acme/app.git"
    for refused in (
        "https://evil.example/acme/app",
        "http://gitlab.example.com/group/app",
        "https://u:p@gitlab.example.com/group/app",
        "https://gitlab.example.com/group/app?x=1",
        "https://gitlab.example.com/../../etc/passwd",
        "file:///etc/passwd",
    ):
        with pytest.raises(InvalidRepositoryError):
            parse_any_repository(refused, forge_of)


def _bitbucket_event(key: str, payload: dict[str, Any]) -> tuple[bytes, dict[str, str]]:
    body = json.dumps(payload).encode()
    signature = hmac.new(b"s", body, hashlib.sha256).hexdigest()
    return body, {"X-Event-Key": key, "X-Hub-Signature": f"sha256={signature}"}


def _pull(source: str = "acme/app", head: str = "c1") -> dict[str, Any]:
    return {
        "actor": {"nickname": "ada"},
        "repository": {"full_name": "Acme/App", "is_private": True},
        "pullrequest": {
            "id": 4,
            "title": "T",
            "source": {
                "branch": {"name": "feat"},
                "commit": {"hash": head},
                "repository": {"full_name": source},
            },
        },
    }


def test_bitbucket_events_start_work_once_per_commit_and_never_from_a_fork() -> None:
    host = BitbucketHost(BitbucketSettings(webhook_secret="s"))

    def event(**kwargs: str) -> Any:
        return host.trigger_event(*_bitbucket_event("pullrequest:updated", _pull(**kwargs)))

    assert event().trusted and event().repository_url == "https://bitbucket.org/acme/app"
    assert event().delivery_id == event().delivery_id != event(head="c2").delivery_id
    assert not event(source="mallory/app").trusted
    body, headers = _bitbucket_event("pullrequest:updated", _pull())
    with pytest.raises(ValueError, match="Invalid"):
        host.trigger_event(body + b" ", headers)
    with pytest.raises(ValueError, match="not configured"):
        BitbucketHost(BitbucketSettings()).trigger_event(body, headers)


def test_an_api_token_goes_with_its_e_mail() -> None:
    from git_engine.bitbucket_api import authorization

    basic = base64.b64encode(b"ada@x.io:ATATT").decode()
    assert authorization("ada@x.io:ATATT") == {"Authorization": f"Basic {basic}"}
    assert authorization("repo-token") == {"Authorization": "Bearer repo-token"}


async def test_a_diff_page_reaches_the_agent_whole(serve: Callable[[Handler], None]) -> None:
    patch = "\n".join(f"+value_{n:03} = compute({n})" for n in range(300))
    many = [{"new_path": f"f{i}.py", "diff": patch} for i in range(10)]
    serve(lambda _request: httpx.Response(200, json=many))
    bundle = GitCredentialBundle(None, "public", "A", "a@x.io")
    bundle.forge_tokens = {"gitlab": "t"}
    registry = ToolRegistry(driver=FakeSandboxDriver(), session_id="s1")
    registry.bind_git_engine(_engine())
    dispatcher = ToolDispatcher(registry=registry)
    token = current_execution_ctx.set(
        ExecutionContext(
            session_id="s1",
            event_queue=asyncio.Queue(),
            parent_model="m",
            callbacks=TurnCallbacks(forge_access=forge_access_of(bundle)),
        )
    )

    async def read(**more: Any) -> str:
        arguments = {"repository": GITLAB, "number": 1, "actions": ["diff"], **more}
        call = {"id": "c", "name": "forge_change_request", "arguments": json.dumps(arguments)}
        return (await dispatcher.execute_single_tool("s1", call, asyncio.Queue()))[2]

    try:
        page = await read()
        whole = "\n".join([await read(file="f3.py", page=n) for n in (1, 2)])
    finally:
        current_execution_ctx.reset(token)

    assert all(f"--- f{i}.py" in page for i in range(10))
    assert set(patch.splitlines()) <= set(whole.splitlines())
