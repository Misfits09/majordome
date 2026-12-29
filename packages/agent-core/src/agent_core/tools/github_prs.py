"""Pull requests and issues on GitHub: what ``gh pr`` and ``gh issue`` do, as agent tools.

Reads use the turn's read credential; changes use the write credential the platform resolves
for the repository (``GithubAccess.actor`` says who acted). Results are short and bounded.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from agent_core.tools.clamp import clamp_output
from agent_core.tools.diff_pages import FileDiff, diff_page, file_diff
from agent_core.tools.github_checks import STATUSES_UNREAD, Check, commit_checks
from agent_core.tools.github_client import (
    MAX_PAGES,
    GithubError,
    acted_as,
    graphql,
    latest_comments,
    page_footer,
    paginate,
    request,
)
from specifications.interfaces.agent import GithubAccess

PR_READ_ACTIONS = frozenset({"list", "view", "files", "diff", "checks", "review_threads"})
PR_WRITE_ACTIONS = frozenset(
    {
        "edit",
        "ready",
        "draft",
        "request_reviewers",
        "comment",
        "review",
        "reply_to_thread",
        "resolve_thread",
        "close",
        "reopen",
        "merge",
    }
)
# Actions whose text is ``body``; "edit" takes the new description from ``body`` as well.
BODY_TEXT_ACTIONS = frozenset({"comment", "review", "reply_to_thread"})
ISSUE_WRITE_ACTIONS = frozenset({"create", "comment", "edit", "close", "reopen"})
PULLS_PER_PAGE = 20
REVIEW_EVENTS = {"comment": "COMMENT", "request_changes": "REQUEST_CHANGES", "approve": "APPROVE"}

REVIEW_THREADS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviews(last: 20) { totalCount nodes { author { login } state body } }
      reviewThreads(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id isResolved path line
          comments(last: 20) { totalCount nodes { databaseId author { login } body } }
        }
      }
    }
  }
}"""
MAX_THREAD_PAGES = 5
THREADS_PER_PAGE = 20
# What a page of review threads may hold, shared among them.
THREADS_CHARS = 16_000
COMMENT_CHARS = 600
MAX_PATH_CHARS = 200
MAX_CHECKS_LISTED = 100


def _pr_line(pull: dict[str, Any]) -> str:
    draft = " draft" if pull.get("draft") else ""
    return (
        f"#{pull.get('number')} [{pull.get('state')}{draft}] {pull.get('title')} "
        f"({pull['head']['ref']} -> {pull['base']['ref']}; by {(pull.get('user') or {}).get('login')})"
    )


VIEW_BODY_CHARS = 4000
VIEW_COMMENT_CHARS = 600


async def view(access: GithubAccess, slug: str, number: int) -> str:
    """One pull request: what it changes, its description and its latest comments.

    Read from the pull request endpoint (the *Pull requests* permission), not the issue one: a
    GitHub App token is often granted pull requests but not issues. The comments live on the
    issue endpoint, so without that permission the view says so instead of failing.
    """
    pull = await request(access, "GET", f"/repos/{slug}/pulls/{number}")
    lines = [
        _pr_line(pull),
        f"{pull.get('changed_files', '?')} files, +{pull.get('additions', '?')} "
        f"-{pull.get('deletions', '?')}; mergeable: {pull.get('mergeable_state', '?')}",
        clamp_output((pull.get("body") or "(no description)").strip(), VIEW_BODY_CHARS),
    ]
    try:
        comments, total = await latest_comments(
            access, f"/repos/{slug}/issues/{number}/comments", pull.get("comments")
        )
    except GithubError:
        lines.append("(Comments not shown: this credential may not read issues.)")
        return "\n".join(lines)
    if total > len(comments):
        lines.append(f"Latest {len(comments)} of {total} comments:")
    for comment in comments:
        who = (comment.get("user") or {}).get("login", "?")
        body = clamp_output((comment.get("body") or "").strip(), max_bytes=VIEW_COMMENT_CHARS)
        lines.append(f"--- {who}: {body}")
    return "\n".join(lines)


async def list_pulls(access: GithubAccess, slug: str, state: str, page: int = 1) -> str:
    pulls = await request(
        access,
        "GET",
        f"/repos/{slug}/pulls",
        params={"state": state, "per_page": PULLS_PER_PAGE, "page": page},
    )
    if not pulls:
        return f"No {state} pull requests in {slug}" + (f" on page {page}." if page > 1 else ".")
    footer = page_footer("pull requests", page, PULLS_PER_PAGE, len(pulls), None)
    return "\n".join(_pr_line(p) for p in pulls) + "\n" + footer


async def files(access: GithubAccess, slug: str, number: int) -> str:
    changed = await paginate(access, f"/repos/{slug}/pulls/{number}/files")
    lines = [
        f"{f.get('status')}  {f.get('filename')}  +{f.get('additions')} -{f.get('deletions')}"
        for f in changed
    ]
    return f"{len(changed)} files changed in #{number}:\n" + "\n".join(lines)


async def diff(
    access: GithubAccess, slug: str, number: int, page: int, file: str | None = None
) -> str:
    changed = await paginate(access, f"/repos/{slug}/pulls/{number}/files")
    files = [
        FileDiff(str(f.get("filename")), str(f.get("status") or ""), str(f.get("patch") or ""))
        for f in changed
    ]
    if file:
        return file_diff(number, files, file, page)
    shown = diff_page(number, files, page)
    if len(files) >= MAX_PAGES * 100:
        shown += f"\nOnly the first {len(files)} changed files are listed here."
    return shown


def _check_line(check: Check) -> str:
    where = f"  (check run {check.id})" if check.id else ""
    return f"{check.detail}  {check.name[:200]}{where}"


async def checks(access: GithubAccess, slug: str, number: int) -> str:
    pull = await request(access, "GET", f"/repos/{slug}/pulls/{number}")
    sha = pull["head"]["sha"]
    found = await commit_checks(access, slug, sha)
    unread = "" if found.statuses_read else f"\n{STATUSES_UNREAD}"
    if not found.checks:
        return f"No checks reported on {sha[:8]} yet.{unread}"
    failing, running = len(found.failed), sum(1 for c in found.checks if c.state == "pending")
    hint = " Use github_actions job_logs on a failing job to see why." if failing else ""
    # Failures first, then what still runs: they are what is left when the list is cut.
    order = {"failed": 0, "pending": 1, "passed": 2}
    listed = sorted(found.checks, key=lambda check: order[check.state])
    lines = [_check_line(check) for check in listed[:MAX_CHECKS_LISTED]]
    if len(listed) > MAX_CHECKS_LISTED:
        lines.append(f"... and {len(listed) - MAX_CHECKS_LISTED} more, none failing first")
    if not found.complete:
        lines.append("GitHub holds more results than were read.")
    head = f"Checks on {sha[:8]}: {len(listed)} results, {failing} failing, {running} unfinished."
    return head + hint + "\n" + "\n".join(lines) + unread


def _cut(text: str | None, limit: int) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else f"{flat[:limit]}… [cut]"


def _thread_block(thread: dict[str, Any], budget: int) -> str:
    state = "resolved" if thread["isResolved"] else "open"
    path = str(thread.get("path"))
    # A long path keeps its end, where the file's name is.
    path = path if len(path) <= MAX_PATH_CHARS else f"…{path[-MAX_PATH_CHARS:]}"
    head = f"thread {thread['id']} [{state}] {path}:{thread.get('line')}"
    nodes = thread["comments"]["nodes"]
    total = thread["comments"].get("totalCount") or len(nodes)
    lines: list[str] = []
    # Newest first: they are what is left to answer when the thread is cut.
    for comment in reversed(nodes):
        who = (comment.get("author") or {}).get("login")
        line = f"  comment {comment['databaseId']} by {who}: "
        line += _cut(comment.get("body"), min(COMMENT_CHARS, budget))
        if lines and budget < len(line):
            break
        budget -= len(line)
        lines.append(line)
    if total > len(lines):
        lines.append(f"  [{total - len(lines)} earlier comment(s) not shown]")
    return "\n".join([head, *reversed(lines)])


def _reviews_block(reviews: dict[str, Any]) -> str:
    """What each submitted review concluded and wrote, the latest ones."""
    nodes = [
        r
        for r in reviews.get("nodes") or []
        if (r.get("body") or "").strip() or r.get("state") != "COMMENTED"
    ]
    if not nodes:
        return ""
    lines = [
        f"review by {(r.get('author') or {}).get('login')}: {r.get('state')} "
        f"{_cut(r.get('body'), COMMENT_CHARS)}".rstrip()
        for r in nodes[-10:]
    ]
    total = reviews.get("totalCount") or len(nodes)
    if total > len(reviews.get("nodes") or []) or len(nodes) > 10:
        lines.insert(0, f"Latest of {total} reviews:")
    return "\n".join(lines)


async def _all_threads(
    access: GithubAccess, slug: str, number: int
) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
    """The reviews, every review thread, and whether that is all of them."""
    owner, name = slug.split("/", 1)
    variables: dict[str, Any] = {"owner": owner, "name": name, "number": number, "after": None}
    threads: list[dict[str, Any]] = []
    reviews: dict[str, Any] = {}
    for _ in range(MAX_THREAD_PAGES):
        data = await graphql(access, REVIEW_THREADS_QUERY, variables)
        pull = data["repository"]["pullRequest"]
        reviews = reviews or pull.get("reviews") or {}
        threads.extend(pull["reviewThreads"]["nodes"])
        info = pull["reviewThreads"].get("pageInfo") or {}
        if not info.get("hasNextPage"):
            return reviews, threads, True
        variables = {**variables, "after": info.get("endCursor")}
    return reviews, threads, False


async def review_threads(access: GithubAccess, slug: str, number: int, page: int = 1) -> str:
    reviews, threads, complete = await _all_threads(access, slug, number)
    blocks = [block] if (block := _reviews_block(reviews)) else []
    if not threads:
        return "\n".join([*blocks, f"No review threads on #{number}."])
    ordered = sorted(threads, key=lambda thread: bool(thread["isResolved"]))
    start = (page - 1) * THREADS_PER_PAGE
    window = ordered[start : start + THREADS_PER_PAGE]
    if not window:
        return f"#{number} has {len(threads)} review threads; page {page} is past the end."
    budget = max(300, THREADS_CHARS // len(window))
    blocks += [_thread_block(thread, budget) for thread in window]
    total = f"{len(threads)}" if complete else f"more than {len(threads)}"
    more = f"; page={page + 1} for more" if start + len(window) < len(ordered) else ""
    blocks.append(
        f"[review threads {start + 1}-{start + len(window)} of {total}, open ones first{more}]"
    )
    return "\n".join(blocks)


async def _node_id(access: GithubAccess, slug: str, number: int) -> str:
    return str((await request(access, "GET", f"/repos/{slug}/pulls/{number}"))["node_id"])


def check_single_body_use(actions: Sequence[str]) -> None:
    """Refuse a call where ``body`` would be both the new description and a comment's text."""
    if "edit" in actions and BODY_TEXT_ACTIONS.intersection(actions):
        raise GithubError(
            "`body` would be both the new description (edit) and the text of "
            f"{', '.join(sorted(BODY_TEXT_ACTIONS.intersection(actions)))}: make them in two "
            "calls. Nothing was changed."
        )


async def write_pull(
    access: GithubAccess, slug: str, number: int, action: str, fields: dict[str, Any]
) -> str:
    """One change to a pull request; returns what happened and who did it."""
    handler = _PULL_WRITES[action]
    done = await handler(access, slug, number, fields)
    return f"{done}{acted_as(access)}"


async def _edit(access: GithubAccess, slug: str, number: int, f: dict[str, Any]) -> str:
    body = {k: f[k] for k in ("title", "body", "base") if f.get(k)}
    if not body:
        raise GithubError("Nothing to change: give a title, a body or a base branch.")
    await request(access, "PATCH", f"/repos/{slug}/pulls/{number}", body=body)
    return f"Updated #{number} ({', '.join(body)})"


async def _ready(access: GithubAccess, slug: str, number: int, f: dict[str, Any]) -> str:
    mutation = "mutation($id: ID!) { markPullRequestReadyForReview(input: {pullRequestId: $id}) { clientMutationId } }"
    await graphql(access, mutation, {"id": await _node_id(access, slug, number)})
    return f"Marked #{number} ready for review"


async def _draft(access: GithubAccess, slug: str, number: int, f: dict[str, Any]) -> str:
    mutation = "mutation($id: ID!) { convertPullRequestToDraft(input: {pullRequestId: $id}) { clientMutationId } }"
    await graphql(access, mutation, {"id": await _node_id(access, slug, number)})
    return f"Turned #{number} back into a draft"


async def _reviewers(access: GithubAccess, slug: str, number: int, f: dict[str, Any]) -> str:
    people = [r for r in f.get("reviewers") or [] if r]
    if not people:
        raise GithubError("Name at least one reviewer (GitHub login).")
    await request(
        access,
        "POST",
        f"/repos/{slug}/pulls/{number}/requested_reviewers",
        body={"reviewers": people},
    )
    return f"Requested reviews on #{number} from {', '.join(people)}"


async def _comment(access: GithubAccess, slug: str, number: int, f: dict[str, Any]) -> str:
    return await post_comment(access, slug, number, _required(f, "body"))


async def post_comment(access: GithubAccess, slug: str, number: int, text: str) -> str:
    """Comment on an issue or pull request (the platform's own posts use it too)."""
    made = await request(
        access, "POST", f"/repos/{slug}/issues/{number}/comments", body={"body": text}
    )
    return f"Commented on #{number}: {made.get('html_url', '')}"


# GitHub accepts many inline comments in one review; a bounded number keeps a review readable
# and the request small.
MAX_REVIEW_COMMENTS = 50


async def _review(access: GithubAccess, slug: str, number: int, f: dict[str, Any]) -> str:
    return await submit_review(
        access,
        slug,
        number,
        event=str(f.get("event") or "comment"),
        body=str(f.get("body") or ""),
        comments=list(f.get("review_comments") or []),
    )


async def submit_review(
    access: GithubAccess,
    slug: str,
    number: int,
    *,
    event: str,
    body: str,
    comments: list[dict[str, Any]],
) -> str:
    """Submit one review with its inline comments (the platform's own posts use it too)."""
    verdict = REVIEW_EVENTS.get(event or "comment")
    if verdict is None:
        raise GithubError("The review event is one of: comment, request_changes, approve.")
    inline = [
        {
            "path": str(c["path"]),
            "line": int(c["line"]),
            "side": str(c.get("side") or "RIGHT"),
            "body": str(c["body"])[:4000],
        }
        for c in comments[:MAX_REVIEW_COMMENTS]
    ]
    review: dict[str, Any] = {"event": verdict, "body": body}
    if inline:
        review["comments"] = inline
    await request(access, "POST", f"/repos/{slug}/pulls/{number}/reviews", body=review)
    count = f" with {len(inline)} inline comment{'s' if len(inline) != 1 else ''}" if inline else ""
    return f"Submitted a {verdict.lower().replace('_', ' ')} review on #{number}{count}"


def _check_output(title: str, summary: str) -> dict[str, str]:
    # GitHub refuses a title over 255 or a summary over 65,535 characters.
    return {"title": title[:255], "summary": summary[:65_000]}


async def base_branch(access: GithubAccess, slug: str, number: int) -> str:
    """The branch the pull request merges into now."""
    pull = await request(access, "GET", f"/repos/{slug}/pulls/{number}")
    return str(((pull or {}).get("base") or {}).get("ref") or "")


async def open_check_run(
    access: GithubAccess,
    slug: str,
    *,
    name: str,
    head_sha: str,
    title: str,
    summary: str,
    details_url: str = "",
) -> int:
    """Create a check run ``in_progress`` on ``head_sha``; its id (the platform's own checks)."""
    body: dict[str, Any] = {
        "name": name,
        "head_sha": head_sha,
        "status": "in_progress",
        "output": _check_output(title, summary),
    }
    if details_url:
        body["details_url"] = details_url
    made = await request(access, "POST", f"/repos/{slug}/check-runs", body=body)
    return int((made or {}).get("id") or 0)


async def complete_check_run(
    access: GithubAccess,
    slug: str,
    *,
    name: str,
    head_sha: str,
    conclusion: str,
    title: str,
    summary: str,
    check_run_id: int = 0,
    details_url: str = "",
) -> int:
    """Complete the check run ``check_run_id`` with ``conclusion``, or create it completed when
    there is none (it could not be opened when the run started); the check run's id."""
    body: dict[str, Any] = {
        "name": name,
        "status": "completed",
        "conclusion": conclusion,
        "output": _check_output(title, summary),
    }
    if details_url:
        body["details_url"] = details_url
    if check_run_id:
        await request(access, "PATCH", f"/repos/{slug}/check-runs/{check_run_id}", body=body)
        return check_run_id
    made = await request(
        access, "POST", f"/repos/{slug}/check-runs", body={**body, "head_sha": head_sha}
    )
    return int((made or {}).get("id") or 0)


async def _reply(access: GithubAccess, slug: str, number: int, f: dict[str, Any]) -> str:
    comment_id = f.get("comment_id")
    if not comment_id:
        raise GithubError("Give the comment_id to reply to (from review_threads).")
    await request(
        access,
        "POST",
        f"/repos/{slug}/pulls/{number}/comments/{int(comment_id)}/replies",
        body={"body": _required(f, "body")},
    )
    return f"Replied to review comment {comment_id} on #{number}"


async def _resolve(access: GithubAccess, slug: str, number: int, f: dict[str, Any]) -> str:
    thread = _required(f, "thread_id")
    mutation = "mutation($id: ID!) { resolveReviewThread(input: {threadId: $id}) { thread { isResolved } } }"
    await graphql(access, mutation, {"id": thread})
    return f"Resolved review thread {thread} on #{number}"


async def _state(access: GithubAccess, slug: str, number: int, state: str) -> str:
    await request(access, "PATCH", f"/repos/{slug}/pulls/{number}", body={"state": state})
    return f"{'Closed' if state == 'closed' else 'Reopened'} #{number}"


async def _close(access: GithubAccess, slug: str, number: int, f: dict[str, Any]) -> str:
    return await _state(access, slug, number, "closed")


async def _reopen(access: GithubAccess, slug: str, number: int, f: dict[str, Any]) -> str:
    return await _state(access, slug, number, "open")


async def _merge(access: GithubAccess, slug: str, number: int, f: dict[str, Any]) -> str:
    method = str(f.get("merge_method") or "squash")
    if method not in ("merge", "squash", "rebase"):
        raise GithubError("merge_method is one of: merge, squash, rebase.")
    result = await request(
        access, "PUT", f"/repos/{slug}/pulls/{number}/merge", body={"merge_method": method}
    )
    return f"Merged #{number} ({method}): {str((result or {}).get('sha', ''))[:12]}"


def _required(fields: dict[str, Any], key: str) -> str:
    value = str(fields.get(key) or "").strip()
    if not value:
        raise GithubError(f"'{key}' is required for this action.")
    return value


_PULL_WRITES = {
    "edit": _edit,
    "ready": _ready,
    "draft": _draft,
    "request_reviewers": _reviewers,
    "comment": _comment,
    "review": _review,
    "reply_to_thread": _reply,
    "resolve_thread": _resolve,
    "close": _close,
    "reopen": _reopen,
    "merge": _merge,
}


async def write_issue(
    access: GithubAccess, slug: str, number: int | None, action: str, fields: dict[str, Any]
) -> str:
    """Create, comment on, edit, close or reopen an issue."""
    if action == "create":
        body = {"title": _required(fields, "title"), "body": fields.get("body") or ""}
        for key in ("labels", "assignees"):
            if fields.get(key):
                body[key] = fields[key]
        made = await request(access, "POST", f"/repos/{slug}/issues", body=body)
        return f"Opened issue #{made.get('number')}: {made.get('html_url', '')}{acted_as(access)}"
    if number is None:
        raise GithubError("Give the issue number.")
    if action == "comment":
        return await write_pull(access, slug, number, "comment", fields)
    if action in ("close", "reopen"):
        state = "closed" if action == "close" else "open"
        await request(access, "PATCH", f"/repos/{slug}/issues/{number}", body={"state": state})
        return f"{'Closed' if state == 'closed' else 'Reopened'} #{number}{acted_as(access)}"
    body = {k: fields[k] for k in ("title", "body", "labels", "assignees") if fields.get(k)}
    if not body:
        raise GithubError("Nothing to change: give a title, body, labels or assignees.")
    await request(access, "PATCH", f"/repos/{slug}/issues/{number}", body=body)
    return f"Updated issue #{number} ({', '.join(body)}){acted_as(access)}"
