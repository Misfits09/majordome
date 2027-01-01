"""``github_api``: any GitHub REST or GraphQL call the dedicated tools do not cover (``gh api``).

Reads (REST ``GET``/``HEAD``, GraphQL queries) use the turn's read credential. Anything else is
a change, made with the write credential the platform resolves for the repository in the path,
and only on the repository resources listed here. Administrative endpoints are refused whatever
the mode: secrets, deploy keys, webhooks, runners, branch protection and rulesets, collaborators
and teams, organization membership and billing, App installations and tokens, and deleting,
transferring or reconfiguring a repository. A session whose own verdict gates a commit
(``checks_refusal``) may not write check runs or commit statuses either. How a call is read is in
``github_request``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

from agent_core.tools.clamp import clamp_output
from agent_core.tools.github_client import GithubError, acted_as, graphql, paginate, request
from agent_core.tools.github_request import (
    READ_METHODS,
    REPOSITORY_NAME,
    GithubCall,
    GraphqlCall,
    RestCall,
    read_call,
)
from specifications.interfaces.agent import GithubAccess

# What the tool reaches at all. Numeric spellings of the same resources (``/repositories/{id}``,
# ``/organizations/{id}``, ``/teams/{id}``) are left out: the rules below name their resources.
_API_FAMILIES = frozenset(
    {
        "advisories", "codes_of_conduct", "emojis", "events", "gists", "gitignore", "issues",
        "licenses", "markdown", "meta", "notifications", "orgs", "rate_limit", "repos", "search",
        "user", "users", "versions",
    }
)  # fmt: skip
_REPO = r"/repos/[^/]+/[^/]+"
# What a change may touch inside a repository; anything else is its settings.
_WRITABLE = re.compile(
    rf"^{_REPO}/(actions/(artifacts|caches|jobs|runs|workflows)|branches/.+/rename$|check-runs|"
    r"check-suites|comments|commits|contents|deployments|dispatches|forks|git|issues|labels|"
    r"merge-upstream|merges|milestones|notifications|pulls|releases|statuses|subscription)(/|$)",
    re.IGNORECASE,
)
# Reads and single changes outside those families and resources that are safe to make.
_ALSO_READABLE = re.compile(r"^/(installation/repositories|apps/[^/]+)$", re.IGNORECASE)
_ALSO_WRITABLE = (
    ("PATCH", re.compile(rf"^{_REPO}/(code-scanning|dependabot|secret-scanning)/alerts/\d+$")),
    (
        "POST",
        re.compile(
            rf"^{_REPO}/(pages/builds|generate|code-scanning/sarifs|dependency-graph/snapshots)$"
        ),
    ),
)
# Refused for every method: reading them is already more than an agent needs.
_ALWAYS_DENIED = [
    rf"^{_REPO}/(actions|dependabot|codespaces|agents)/(secrets|variables|organization-secrets|"
    r"organization-variables)(/|$)",
    # An environment's name may hold a slash.
    rf"^{_REPO}/environments/.+/(secrets|variables)(/|$)",
    r"^/orgs/[^/]+/(actions|dependabot|codespaces|agents)/(secrets|variables)(/|$)",
    rf"^{_REPO}/(keys|hooks)(/|$)",
    r"^/orgs/[^/]+/hooks(/|$)",
    r"^/user/(installations|keys|gpg_keys|ssh_signing_keys|emails|social_accounts|codespaces)(/|$)",
]
# The mutations that only change a repository's pull requests, issues, labels, branches or
# commits. A mutation not named here (one that creates a repository, say) is refused.
_ALLOWED_MUTATIONS = frozenset(
    """
    createPullRequest updatePullRequest closePullRequest reopenPullRequest mergePullRequest
    revertPullRequest updatePullRequestBranch enablePullRequestAutoMerge
    disablePullRequestAutoMerge enqueuePullRequest dequeuePullRequest
    markPullRequestReadyForReview convertPullRequestToDraft requestReviews requestReviewsByLogin
    resolveReviewThread unresolveReviewThread dismissPullRequestReview deletePullRequestReview
    updatePullRequestReview updatePullRequestReviewComment deletePullRequestReviewComment
    markFileAsViewed unmarkFileAsViewed
    createIssue updateIssue closeIssue reopenIssue deleteIssue pinIssue unpinIssue
    markIssueAsDuplicate unmarkIssueAsDuplicate addSubIssue removeSubIssue reprioritizeSubIssue
    addAssigneesToAssignable removeAssigneesFromAssignable lockLockable unlockLockable
    updateIssueComment deleteIssueComment minimizeComment unminimizeComment
    addReaction removeReaction
    createLabel updateLabel deleteLabel addLabelsToLabelable removeLabelsFromLabelable
    clearLabelsFromLabelable
    createRef updateRef updateRefs deleteRef mergeBranch createLinkedBranch deleteLinkedBranch
    createCommitOnBranch
    """.split()
)
_COMMENT_MUTATIONS = re.compile(
    r"^(addComment|addPullRequestReview\w*|submitPullRequestReview)$", re.IGNORECASE
)
_CHECK_WRITES = re.compile(rf"^{_REPO}/(check-runs|check-suites|statuses)(/|$)", re.IGNORECASE)
_NOT_AVAILABLE = (
    "This endpoint (secrets, keys, webhooks, installations, administration) is never "
    "available to the agent."
)
_NO_CHANGE = (
    "Changing repository settings, access, protection or organization resources is not "
    "available to the agent."
)


def refusal(call: GithubCall) -> str | None:
    """Why the platform refuses this call whoever approves it, or None."""
    if isinstance(call, GraphqlCall):
        return _graphql_refusal(call)
    if call.is_read and all(_ALSO_READABLE.match(path) for path in call.forms):
        return None
    families = {path.split("/")[1].lower() for path in call.forms}
    if not families <= _API_FAMILIES | {""} or _matches_any(_ALWAYS_DENIED, call):
        return _NOT_AVAILABLE
    if call.is_read:
        return None
    if families != {"repos"}:
        return "github_api changes only repository resources (/repos/owner/name/...)."
    if not all(_writable(call.method, path) for path in call.forms):
        return _NO_CHANGE
    return None


def _matches_any(patterns: list[str], call: RestCall) -> bool:
    return any(re.search(p, path, re.IGNORECASE) for p in patterns for path in call.forms)


def _writable(method: str, path: str) -> bool:
    return bool(_WRITABLE.match(path)) or any(
        method == verb and pattern.match(path) for verb, pattern in _ALSO_WRITABLE
    )


def _graphql_refusal(call: GraphqlCall) -> str | None:
    if call.is_read:
        return None
    if any(_COMMENT_MUTATIONS.match(name) for name in call.mutations):
        # Only a REST or github_pull_request comment carries the mark that keeps it from
        # starting the mission that wrote it.
        return (
            "Post comments and reviews with github_pull_request (comment, review, "
            "reply_to_thread) or the REST endpoint, not with a GraphQL mutation."
        )
    if not _ALLOWED_MUTATIONS.issuperset(call.mutations):
        return (
            "Only GraphQL mutations on pull requests, issues, labels, branches and commits are "
            "available to the agent."
        )
    if not REPOSITORY_NAME.match(call.repository):
        return "A GraphQL mutation needs the repository it changes (owner/name)."
    return None


def refusal_of(arguments: dict[str, Any]) -> str | None:
    """``refusal`` for a tool call's arguments, unreadable ones included."""
    try:
        return refusal(read_call(arguments))
    except GithubError as err:
        return str(err)


def call_is_read(arguments: dict[str, Any]) -> bool:
    try:
        return read_call(arguments).is_read
    except GithubError:
        # A REST call reads or writes by its method; a document that cannot be read may do both.
        return not arguments.get("graphql") and _method(arguments) in READ_METHODS


def call_is_critical(arguments: dict[str, Any]) -> bool:
    try:
        return read_call(arguments).critical
    except GithubError:
        return bool(arguments.get("graphql")) or _method(arguments) == "DELETE"


def _method(arguments: dict[str, Any]) -> str:
    return str(arguments.get("method") or "GET").strip().upper()


def call_summary(arguments: dict[str, Any]) -> str:
    """What the call does, in the words the decision was taken on."""
    try:
        call = read_call(arguments)
    except GithubError:
        return ""
    if isinstance(call, RestCall):
        return f"{call.method} {call.path}"
    if call.is_read:
        return "GraphQL query"
    return f"GraphQL mutation {', '.join(call.mutations)} on {call.repository}"


def call_repository(arguments: dict[str, Any]) -> str:
    """``owner/name`` the call acts in, ``""`` when it names none."""
    try:
        return read_call(arguments).repository
    except GithubError:
        return ""


async def call(
    read: GithubAccess,
    write_for: Callable[[str], Awaitable[GithubAccess]] | None,
    arguments: dict[str, Any],
) -> str:
    request_call = read_call(arguments)
    if reason := refusal(request_call):
        raise GithubError(reason)
    if isinstance(request_call, GraphqlCall):
        return await _graphql_call(read, write_for, request_call, arguments)
    method, path = request_call.method, request_call.path
    if request_call.is_read:
        if arguments.get("paginate"):
            result: Any = await paginate(read, path, arguments.get("query"))
        else:
            result = await request(read, method, path, params=arguments.get("query"))
        return _render(result)
    access = await _write_access(write_for, request_call.repository)
    if access.checks_refusal and any(map(_CHECK_WRITES.match, request_call.forms)):
        raise GithubError(access.checks_refusal)
    result = await request(
        access, method, path, params=arguments.get("query"), body=arguments.get("body")
    )
    return f"{method} {path} done{acted_as(access)}.\n" + _render(result)


async def _write_access(
    write_for: Callable[[str], Awaitable[GithubAccess]] | None, repository: str
) -> GithubAccess:
    if not REPOSITORY_NAME.match(repository):
        raise GithubError("github_api changes only repository resources (/repos/owner/name/...).")
    if write_for is None:
        raise GithubError("Changes on GitHub are not available in this session.")
    return await write_for(repository)


async def _graphql_call(
    read: GithubAccess,
    write_for: Callable[[str], Awaitable[GithubAccess]] | None,
    parsed: GraphqlCall,
    arguments: dict[str, Any],
) -> str:
    variables = arguments.get("variables") or {}
    if parsed.is_read:
        return _render(await graphql(read, parsed.document, variables))
    access = await _write_access(write_for, parsed.repository)
    result = await graphql(access, parsed.document, variables)
    return f"Mutation done{acted_as(access)}.\n" + _render(result)


def _render(result: Any) -> str:
    if result is None:
        return "(no content)"
    text = result if isinstance(result, str) else json.dumps(result, indent=1, default=str)
    return clamp_output(text, hint="narrow the query or use paginate=false with page/per_page")
