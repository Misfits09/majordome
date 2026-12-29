"""The ``forge_*`` tools: pull and merge requests, CI and issues on GitLab and Bitbucket.

GitHub has its own tools (``builtin/github.py``). A call is a read or a change depending on its
action (``agent_core.permissions``), like theirs.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import Field

from agent_core.tools import forge
from agent_core.tools.builtin.github import InlineComment
from specifications.interfaces.git_host import ForgeError

if TYPE_CHECKING:
    from agent_core.tools.registry import ToolRegistry

Repository = Annotated[
    str, Field(description="The repository's https URL, e.g. https://gitlab.com/group/app.")
]


async def _guarded(work: Any) -> str:
    # ``ValueError``: a URL that is not a repository's.
    try:
        return str(await work)
    except (ForgeError, ValueError) as err:
        return f"Error: {err}"


def register(registry: ToolRegistry) -> None:
    _register_change_requests(registry)
    _register_ci(registry)
    _register_issues(registry)


async def target_of(registry: ToolRegistry, repository: str) -> forge.ForgeTarget:
    host = registry.forge_of(repository)
    if host is None:
        raise ForgeError(
            "Give the https URL of a GitLab or Bitbucket repository. For GitHub, use the "
            "github_* tools."
        )
    resolve = registry._turn_callback("forge_access")
    if resolve is None:
        raise ForgeError("This forge is not available in this session.")
    return forge.ForgeTarget(host, host.repository_of(repository), await resolve(host.kind))


def _register_change_requests(registry: ToolRegistry) -> None:
    @registry._tool(
        description=(
            "Work with a GitLab merge request or a Bitbucket pull request. Actions run in order. "
            "Reads: list, view, diff (paged by file), checks, threads. Writes: comment, reply and "
            "resolve (thread_id), review (event comment|approve|request_changes, with inline "
            "review_comments on changed lines), edit (title/body/base), close, merge. Open one "
            "with git_open_pr. For GitHub use github_pull_request."
        )
    )
    async def forge_change_request(
        repository: Repository,
        actions: Annotated[
            list[
                Literal[
                    "list", "view", "diff", "checks", "threads", "comment", "reply", "resolve",
                    "review", "edit", "close", "merge",
                ]
            ],
            Field(description="What to do, in order.", min_length=1),
        ],
        number: Annotated[int | None, Field(description="Its number.")] = None,
        body: Annotated[
            str | None, Field(description="Text: comment, reply, review or new description.")
        ] = None,
        thread_id: Annotated[str | None, Field(description="Thread id, from threads.")] = None,
        event: Annotated[
            str | None, Field(description="comment, approve or request_changes (review).")
        ] = None,
        review_comments: Annotated[
            list[InlineComment] | None, Field(description="Inline comments of the review.")
        ] = None,
        title: Annotated[str | None, Field(description="New title (edit).")] = None,
        base: Annotated[str | None, Field(description="New target branch (edit).")] = None,
        merge_method: Annotated[str | None, Field(description="squash (default) or merge.")] = None,
        state: Annotated[str, Field(description="open, merged or closed (list).")] = "open",
        page: Annotated[int, Field(description="Page of list or diff.", ge=1)] = 1,
        file: Annotated[str | None, Field(description="diff: this file alone, in full.")] = None,
    ) -> str:  # fmt: skip
        fields = {
            "body": body, "thread_id": thread_id, "event": event, "title": title, "base": base,
            "merge_method": merge_method,
            "review_comments": [c.model_dump() for c in review_comments or []], "file": file,
        }  # fmt: skip
        return await _guarded(
            _change_request(registry, repository, list(actions), number, fields, state, page)
        )


async def _change_request(
    registry: ToolRegistry,
    repository: str,
    actions: list[str],
    number: int | None,
    fields: dict[str, Any],
    state: str,
    page: int,
) -> str:
    forge.check_single_body_use(actions)
    target = await target_of(registry, repository)
    results: list[str] = []
    for action in actions:
        if action == "list":
            results.append(await forge.list_changes(target, state, page))
        elif number is None:
            raise ForgeError("Give the pull or merge request number.")
        elif action == "diff":
            results.append(await forge.diff(target, number, page, fields.get("file")))
        elif action in _READS:
            results.append(await _READS[action](target, number))
        else:
            results.append(await forge.change_write(target, number, action, fields))
    return "\n\n".join(results)


_READS = {"view": forge.view, "checks": forge.checks, "threads": forge.threads}


def _register_ci(registry: ToolRegistry) -> None:
    @registry._tool(
        description=(
            "CI on GitLab or Bitbucket. Read: jobs (of the latest run on a commit), job_log (the "
            "end of a job's log, where failures are). Change: retry. For GitHub use "
            "github_actions."
        )
    )
    async def forge_ci(
        repository: Repository,
        action: Annotated[Literal["jobs", "job_log", "retry"], Field(description="What to do.")],
        sha: Annotated[str | None, Field(description="Full commit hash (jobs).")] = None,
        job_id: Annotated[
            str | None, Field(description="Job id, from jobs (job_log, retry).")
        ] = None,
    ) -> str:
        return await _guarded(_ci(registry, repository, action, sha, job_id))


async def _ci(
    registry: ToolRegistry, repository: str, action: str, sha: str | None, job_id: str | None
) -> str:
    fields = {"sha": sha, "job_id": job_id}
    needed = forge.required(fields, "sha" if action == "jobs" else "job_id")
    target = await target_of(registry, repository)
    if action == "jobs":
        return await forge.jobs(target, needed)
    if action == "job_log":
        return await forge.job_log(target, needed)
    return await forge.retry_job(target, needed)


def _register_issues(registry: ToolRegistry) -> None:
    @registry._tool(
        description=(
            "Issues of a GitLab project. Read: list (optionally a search), view. Change: create, "
            "comment, close, reopen. For GitHub use github_issues."
        )
    )
    async def forge_issues(
        repository: Repository,
        action: Annotated[
            Literal["list", "view", "create", "comment", "close", "reopen"],
            Field(description="What to do."),
        ],
        number: Annotated[int | None, Field(description="Issue number.")] = None,
        title: Annotated[str | None, Field(description="Title (create).")] = None,
        body: Annotated[str | None, Field(description="Description or comment.")] = None,
        labels: Annotated[list[str] | None, Field(description="Labels (create).")] = None,
        query: Annotated[str | None, Field(description="Words to search for (list).")] = None,
        state: Annotated[str, Field(description="open, closed or all (list).")] = "open",
    ) -> str:
        fields = {"title": title, "body": body, "labels": labels}
        return await _guarded(_issues(registry, repository, action, number, fields, query, state))

    @registry._tool(
        description=(
            "Read a file of a GitLab or Bitbucket repository without a sandbox or a clone. For "
            "GitHub use github_read_file."
        )
    )
    async def forge_read_file(
        repository: Repository,
        path: Annotated[str, Field(description="File path in the repository.")],
        ref: Annotated[
            str | None, Field(description="Branch, tag or commit (default branch).")
        ] = None,
    ) -> str:
        async def read() -> str:
            return await forge.read_file(await target_of(registry, repository), path, ref or "")

        return await _guarded(read())


async def _issues(
    registry: ToolRegistry,
    repository: str,
    action: str,
    number: int | None,
    fields: dict[str, Any],
    query: str | None,
    state: str,
) -> str:
    target = await target_of(registry, repository)
    if action == "list":
        return await forge.list_issues(target, state, query or "")
    if action == "view":
        if number is None:
            raise ForgeError("Give the issue number.")
        return await forge.view_issue(target, number)
    return await forge.write_issue(target, action, number, fields)
