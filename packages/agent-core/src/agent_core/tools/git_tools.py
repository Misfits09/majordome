"""Structured git mutation tools with checkpoint/undo support.

Interactive git operations shell out to the native ``git`` CLI inside the sandbox
(the industry-standard approach for agent harnesses, e.g. Claude Code / Codex),
while commit signing, co-authorship trailers and PR creation delegate to the
bound :class:`GitEngine` when one is available.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Literal, Protocol

from sandbox_driver.workspace import switch_branch_command

from agent_core.context import current_execution_ctx
from agent_core.tools.clamp import clamp_output
from agent_core.tools.globbing import sh_quote as _sh_quote
from specifications.interfaces.agent import AgentEvent, GitPolicy, TurnMark
from specifications.interfaces.git import (
    CoAuthor,
    CommitSpec,
    NothingToCommitError,
    OpenedPullRequest,
    PublishResult,
    PublishSpec,
    PullRequestSpec,
    SigningMode,
)
from specifications.interfaces.sandbox import ExecResult, SandboxDriverProtocol

logger = logging.getLogger(__name__)

CHECKPOINT_TAG_PREFIX = "majordome-checkpoint-"
# Where the session's own work starts in a repository: what was cloned (or, for a workspace that
# was not cloned by the platform, the first snapshot before a change). The Changes view measures
# from it, so a session that checks out a long-lived branch shows what *it* changed, not the
# branch's whole history against the default branch.
SESSION_BASE_REF = "refs/majordome/session-base"
# ``GitPolicy.signing`` as the publishing engine's modes.
ENGINE_SIGNING: dict[str, SigningMode] = {
    "github": SigningMode.GITHUB_APP,
    "member_gpg": SigningMode.GPG_KEY,
    "none": SigningMode.NONE,
}


def mark_session_base_command(revision: str = "HEAD") -> str:
    """Shell that records ``revision`` (already quoted) as the session's base, once."""
    return (
        f"git rev-parse -q --verify {SESSION_BASE_REF} >/dev/null 2>&1 "
        f"|| git update-ref {SESSION_BASE_REF} {revision} 2>/dev/null"
    )


async def mark_session_base_from_snapshot(
    driver: SandboxDriverProtocol, session_id: str, workdir: str
) -> None:
    """Record the newest checkpoint as the session's base when the repository has none yet."""
    newest = (
        "\"$(git for-each-ref --sort=-creatordate --count=1 --format='%(objectname)' "
        f'{_sh_quote("refs/tags/" + CHECKPOINT_TAG_PREFIX + "*")})"'
    )
    await _exec(driver, session_id, f"{mark_session_base_command(newest)}; true", workdir)


class CommitCapable(Protocol):
    """Minimal GitEngine surface required by the git tools."""

    async def create_commit(self, session_id: str, spec: CommitSpec) -> str: ...

    async def publish_branch(self, session_id: str, spec: PublishSpec) -> PublishResult: ...

    async def open_pull_request(
        self, published: PublishResult, publish: PublishSpec, request: PullRequestSpec
    ) -> OpenedPullRequest: ...


async def _exec(
    driver: SandboxDriverProtocol,
    session_id: str,
    command: str,
    workdir: str = "/workspace",
    timeout_seconds: int = 60,
) -> ExecResult:
    return await driver.exec_command(
        session_id=session_id, command=command, workdir=workdir, timeout_seconds=timeout_seconds
    )


def _format_result(result: ExecResult, success_message: str) -> str:
    if result.exit_code != 0:
        detail = (result.stderr or result.stdout or "unknown error").strip()
        return f"Error: {detail}"
    output = (result.stdout or "").strip()
    return f"{success_message}\n{clamp_output(output)}".strip()


def commit_spec_for_policy(
    message: str,
    branch: str | None,
    extra_co_authors: list[str] | None,
    policy: GitPolicy,
) -> CommitSpec:
    """Build the commit from the organization's git policy.

    The member commits under their own name when they sign with their key (``member_gpg``);
    otherwise the bot commits and the member is credited with a ``Co-authored-by`` trailer.
    """
    as_member = policy.commits_as_member
    co_authors = [_co_author(named) for named in (extra_co_authors or [])]
    if not as_member:
        co_authors.extend(_credited(policy))
    return CommitSpec(
        message=message,
        branch=branch or "",
        co_authors=co_authors,
        signing_mode=ENGINE_SIGNING.get(policy.signing, SigningMode.GITHUB_APP),
        gpg_key_id=policy.signing_key_id or None,
        committer_name=policy.user_name if as_member else policy.bot_name,
        committer_email=policy.user_email if as_member else policy.bot_email,
    )


_CO_AUTHOR = re.compile(r"([^<>\r\n]+?)\s*<([^<>\s]+@[^<>\s]+)>")


def _co_author(named: str) -> CoAuthor:
    """``Name <email>``: git credits nobody without an address."""
    match = _CO_AUTHOR.fullmatch(named.strip())
    if match is None:
        raise ValueError(
            f"nothing was committed: the co-author '{named[:100]}' has no e-mail address. Write "
            "each as 'Name <email>', or leave out the ones you have no address for."
        )
    return CoAuthor(name=match[1], email=match[2])


def publish_spec_for_policy(
    policy: GitPolicy,
    branch: str | None = None,
    force_with_lease: bool = False,
    path: str | None = None,
) -> PublishSpec:
    """How the branch leaves the sandbox under the member's effective policy.

    GitHub-signed commits (``github``) are re-created by the App, crediting the member. Locally
    made commits (``member_gpg``, ``none``) are pushed with the member's token, else the App's.
    """
    signing = ENGINE_SIGNING.get(policy.signing, SigningMode.NONE)
    signed_by_github = signing == SigningMode.GITHUB_APP
    own = tuple(e.lower() for e in (policy.bot_email, policy.user_email) if e)
    return PublishSpec(
        branch=branch or "",
        signing_mode=signing,
        token=None if signed_by_github else policy.user_token,
        fallback_token=policy.user_token,
        path=path or "",
        installations=policy.app_installations,
        app_may_act_on=policy.app_may_act_on,
        identities=(*own, SUBAGENT_EMAIL) if own else (),
        default_branch=policy.default_branch,
        force_with_lease=force_with_lease,
        signing_key=policy.signing_key if signing == SigningMode.GPG_KEY else None,
        co_authors=_credited(policy) if signed_by_github else (),
        forge_tokens=policy.forge_tokens,
    )


def _credited(policy: GitPolicy) -> tuple[CoAuthor, ...]:
    """The member, credited on the commits the bot makes."""
    if policy.user_name and policy.user_email:
        return (CoAuthor(name=policy.user_name, email=policy.user_email),)
    return ()


async def git_commit(
    driver: SandboxDriverProtocol,
    session_id: str,
    message: str,
    branch: str | None = None,
    co_authors: list[str] | None = None,
    git_engine: CommitCapable | None = None,
    policy: GitPolicy | None = None,
    workdir: str = "/workspace",
    amend: bool = False,
) -> str:
    """Create (or amend) a commit that follows the organization's authorship and signing policy."""
    try:
        spec = commit_spec_for_policy(message, branch, co_authors, policy or GitPolicy())
    except ValueError as err:
        return f"Error: {err}"
    spec.path = workdir
    spec.amend = amend
    publish_hint = " Publish it with `git_push` and `force_with_lease: true`." if amend else ""
    if git_engine is not None:
        try:
            sha = await git_engine.create_commit(session_id, spec)
            verb = "Amended" if amend else "Committed"
            return (
                f"{verb} via GitEngine ({spec.signing_mode.value} signing). SHA: {sha}."
                + publish_hint
            )
        except NothingToCommitError as err:
            return _nothing_to_commit(str(err))
        except Exception as err:
            return clamp_output(f"Error: git commit failed via GitEngine: {err}")

    if branch:
        switched = await _exec(driver, session_id, switch_branch_command(branch), workdir)
        if switched.exit_code != 0:
            return _format_result(switched, "")
    await _exec(driver, session_id, "git add -A", workdir)
    flag = " --amend" if amend else ""
    result = await _exec(driver, session_id, f"git commit{flag} -m {_sh_quote(message)}", workdir)
    combined = f"{result.stdout or ''}{result.stderr or ''}"
    if result.exit_code != 0 and "nothing to commit" in combined:
        rev = await _exec(driver, session_id, "git rev-parse HEAD", workdir)
        return _nothing_to_commit((rev.stdout or "").strip())
    rev = await _exec(driver, session_id, "git rev-parse HEAD", workdir)
    verb = "Amended" if amend else "Committed"
    return _format_result(result, f"{verb}. SHA: {(rev.stdout or '').strip()}.{publish_hint}")


def _nothing_to_commit(head: str) -> str:
    return (
        "Nothing to commit: no commit was made. The files are as in the last commit"
        f"{f' ({head[:12]})' if head else ''}; a change you expected here is in another folder, "
        "or .gitignore excludes it."
    )


async def git_branch(
    driver: SandboxDriverProtocol,
    session_id: str,
    name: str,
    from_ref: str | None = None,
    workdir: str = "/workspace",
) -> str:
    """Create and switch to a new branch, optionally from a specific ref."""
    base = f" {_sh_quote(from_ref)}" if from_ref else ""
    result = await _exec(driver, session_id, f"git checkout -b {_sh_quote(name)}{base}", workdir)
    return _format_result(result, f"Switched to new branch '{name}'.")


MAX_CHECKPOINTS = 50
RestoreMode = Literal["files", "exact", "hard"]
_CHECKPOINT_NAME = re.compile(rf"{CHECKPOINT_TAG_PREFIX}(\d{{1,9}})(?:-(.*))?")
_CHECKPOINT_TURN = re.compile(r"\(turn (\d+)\.(\d+)\)$")
_CHECKPOINT_EMAIL = "checkpoint@majordome.fly"
# Who commits an isolated subagent's work: the session's own commits once merged.
SUBAGENT_EMAIL = "subagent@majordome.invalid"
# Stands where a message's snapshot could not be taken. No person can give this label
# (``_safe_label``): it holds no files, and is neither listed nor restored.
MISSED_LABEL = "+missed"
_RESTORE_TIMEOUT_SECONDS = 120

# Shell (without a single quote) that sets ``in_the_way`` to the file or link standing where
# ``$name`` needs a folder, if any: testing ``$name`` alone would say that nothing is there.
IN_THE_WAY = r"""above=$name in_the_way=
      while [ "$above" != "${above%/*}" ]; do
        above=${above%/*}
        if [ -L "$above" ] || [ -f "$above" ]; then in_the_way=$above; fi
      done"""

# ``save_state <suffix> <subject>`` snapshots the *whole* working tree (tracked, modified and new
# files, honouring .gitignore) into a commit without touching the real index, branch or worktree,
# then tags that commit. Tagging HEAD alone would silently omit the very edits a person wants to
# be able to go back to. Numbers only grow and a tag is created, never replaced, so pruning the
# oldest or a concurrent checkpoint (a subagent's worktree shares the tags) loses none of them.
# ``$target``, when set, is the commit about to be restored: what it would overwrite is saved
# even where .gitignore hides it now, also a file where it has a folder and the reverse.
_SAVE_STATE = (
    r"""
set -e
cd "$(git rev-parse --show-toplevel)"
own_index=$(git rev-parse --git-path index)
index=$(mktemp)
trap 'rm -f "$index" "$index.lock"' EXIT
export GIT_INDEX_FILE="$index"
checkpoint_names() {
  git for-each-ref --format='%(refname:strip=2)' "refs/tags/${prefix}*" \
    | sed -n "s/^${prefix}0*\([0-9]\{1,9\}\)\(-.*\)\{0,1\}$/\1 &/p" | sort -k1,1nr
}
# A file of ``$target`` that ``$tree`` lacks may still have something in its place.
add_what_blocks_target() {
  git diff-tree -r -z --name-only --diff-filter=A "$tree" "$target" | xargs -0 sh -c '
    for name; do
      """
    + IN_THE_WAY
    + r"""
      if [ -n "$in_the_way" ]; then printf "%s\0" "$in_the_way"
      elif [ -L "$name" ] || [ -f "$name" ]; then printf "%s\0" "$name"
      elif [ -d "$name" ]; then find "./$name" \( -type f -o -type l \) -print0; fi
    done' sh | LC_ALL=C sort -zu | git update-index -z --add --stdin
}
# HEAD's files, with what the repository's own index knows of the ones that did not change since
# git last read them: an index made from HEAD alone has git read every file again. The copy keeps
# its date, which git compares with the files'. An index told to assume that files are unchanged
# (a lower-case letter) would leave their changes out of the snapshot: it is not used.
start_from_head() {
  if cp -p "$own_index" "$index" 2>/dev/null \
    && ! git ls-files -v | grep -q '^[a-z]' && git read-tree --reset HEAD 2>/dev/null; then
    return
  fi
  git read-tree HEAD
}
save_state() {
  parent=$(git rev-parse -q --verify HEAD || true)
  if [ -n "$parent" ]; then start_from_head; else git read-tree --empty; fi
  git add -A
  tree=$(git write-tree)
  if [ -n "$target" ]; then
    add_what_blocks_target
    tree=$(git write-tree)
  fi
  record "$@"
}
# ``record <suffix> <subject>`` commits ``$tree`` and tags it with the next number.
record() {
  commit=$(git -c user.name=majordome -c user.email="$email" \
    commit-tree "$tree" ${parent:+-p "$parent"} -m "$2")
  number=$(checkpoint_names | head -n 1 | cut -d' ' -f1)
  number=$(( ${number:-0} + 1 ))
  last=$(( number + 20 ))
  until git update-ref "refs/tags/${prefix}${number}$1" "$commit" ""; do
    number=$(( number + 1 ))
    [ "$number" -le "$last" ]
  done
  saved="${prefix}${number}$1"
  checkpoint_names | tail -n "+$(( keep + 1 ))" | while read -r _ name; do
    git update-ref -d "refs/tags/$name" || true
  done
}
"""
)

_CHECKPOINT_SCRIPT = (
    _SAVE_STATE
    + r"""
target=
save_state "$suffix" "$subject"
echo "$saved $commit"
"""
)

_MISSED_SCRIPT = (
    _SAVE_STATE
    + r"""
parent=
tree=$(git mktree </dev/null)
record "$suffix" "$subject"
"""
)

# The restored commit is resolved before the save, whose pruning may drop its tag. Every mode
# leaves the restored work uncommitted and unstaged: a checkpoint's commit is the platform's own
# and must never end up in a branch that is published.
_RESTORE_SCRIPT = (
    _SAVE_STATE
    + r"""
target=$(git rev-parse -q --verify "$reference^{commit}") \
  || { echo "there is no checkpoint or commit '$reference'" >&2; exit 1; }
export target
if [ "$(git -c log.showSignature=false show -s --format=%ce "$target")" != "$email" ] && [ "$mode" = hard ]; then
  mode=reset
fi
save_state -before-restore "Majordome checkpoint before restoring $reference"
case "$mode" in
  files)
    git read-tree "$target"
    git diff-tree -r -z --name-only --diff-filter=d "$tree" "$target" \
      | git checkout-index -z -f --stdin ;;
  exact | hard)
    # A file ignored when the snapshot was taken is not in it, though it may have been there:
    # it is not "new since" and stays. The ignore rules asked are the snapshot's own.
    gitdir=$(git rev-parse --absolute-git-dir)
    rules=$(mktemp -d)
    trap 'rm -rf "$index" "$index.lock" "$rules"' EXIT
    git ls-tree -r -z --name-only "$target" | xargs -0 sh -c '
      for f; do
        case "/$f" in */.gitignore)
          mkdir -p "$0/$(dirname -- "$f")"
          git cat-file blob "$target:$f" > "$0/$f" ;;
        esac
      done' "$rules"
    git diff-tree -r -z --name-only --diff-filter=D "$tree" "$target" \
      | (cd "$rules" && GIT_DIR="$gitdir" GIT_WORK_TREE="$rules" \
           git check-ignore --no-index -z --stdin || true) \
      | git update-index -z --force-remove --stdin
    # Except where the snapshot needs their place: they are saved, and make way.
    add_what_blocks_target
    git read-tree -m -u "$(git write-tree)" "$target" ;;
esac
unset GIT_INDEX_FILE
if [ "$mode" = reset ]; then
  git reset -q --hard "$target"
elif [ "$mode" = hard ] && base=$(git rev-parse -q --verify "$target^"); then
  git reset -q "$base"
elif [ "$mode" = hard ] && [ -n "$parent" ]; then
  git update-ref -d HEAD
  git read-tree --empty
elif ! git rev-parse -q --verify MERGE_HEAD >/dev/null \
  && ! git rev-parse -q --verify CHERRY_PICK_HEAD >/dev/null \
  && ! git rev-parse -q --verify REVERT_HEAD >/dev/null; then
  # Resetting the index would also forget an unfinished merge: its next commit would not be one.
  git reset -q
fi
echo "$saved"
"""
)


@dataclass(frozen=True)
class Checkpoint:
    name: str
    sha: str
    created_at: int
    number: int = 0
    label: str = ""
    # The message whose turn was about to change the workspace (``None``: taken by a person, or
    # by a version that did not record it).
    turn: TurnMark | None = None


def _script(script: str, **values: str) -> str:
    """``script`` with its variables set first, each quoted."""
    known = {"prefix": CHECKPOINT_TAG_PREFIX, "email": _CHECKPOINT_EMAIL, "keep": MAX_CHECKPOINTS}
    assigned = {**known, **values}
    return "\n".join(f"{key}={_sh_quote(str(value))}" for key, value in assigned.items()) + script


async def git_checkpoint(
    driver: SandboxDriverProtocol,
    session_id: str,
    label: str | None = None,
    workdir: str = "/workspace",
    turn: TurnMark | None = None,
) -> str:
    """Snapshot the workspace (including uncommitted work) as a restorable checkpoint."""
    cleaned = _safe_label(label) if label else ""
    script = _script(
        _CHECKPOINT_SCRIPT,
        suffix=f"-{cleaned}" if cleaned else "",
        subject=_subject(cleaned, turn),
    )
    result = await _exec(driver, session_id, script, workdir)
    lines = (result.stdout or "").strip().splitlines()
    tag, _, sha = (lines[-1] if lines else "").partition(" ")
    return _format_result(replace(result, stdout=""), f"Checkpoint '{tag}' created at {sha[:12]}.")


async def checkpoint_message(
    driver: SandboxDriverProtocol,
    session_id: str,
    workdir: str,
    label: str,
    turn: TurnMark | None,
) -> bool:
    """Snapshot the repository before message ``turn`` changes it; False when it could not be.

    The repository then keeps a mark in its place: without one, a later message's snapshot would
    pass for the state before this one.
    """
    try:
        said = await git_checkpoint(driver, session_id, label, workdir, turn)
    except Exception as err:
        said = f"Error: {err}"
    if not said.startswith("Error:"):
        return True
    logger.warning("No checkpoint of %s in %s: %s", workdir, session_id, said)
    announce_no_checkpoint(workdir, said)
    script = _script(
        _MISSED_SCRIPT, suffix=f"-{MISSED_LABEL}", subject=_subject(MISSED_LABEL, turn)
    )
    await _exec(driver, session_id, script, workdir)
    return False


MAX_REASON_CHARS = 200


def announce_no_checkpoint(path: str, reason: str) -> None:
    """Tell the person, once a turn, that what is about to change in ``path`` cannot be undone."""
    ctx = current_execution_ctx.get()
    ctx = ctx and (ctx.checkpoint_owner or ctx)
    if ctx is not None and ctx.event_queue is not None and path not in ctx.checkpoint_failures:
        ctx.checkpoint_failures.add(path)
        said = reason.removeprefix("Error:").strip()[:MAX_REASON_CHARS]
        payload = {"path": path, "reason": said}
        ctx.event_queue.put_nowait(
            AgentEvent(event_type="checkpoint_failed", session_id=ctx.session_id, payload=payload)
        )


def _subject(label: str, turn: TurnMark | None) -> str:
    subject = f"Majordome checkpoint {label}".strip()
    return subject if turn is None else f"{subject} (turn {turn.rewinds}.{turn.index})"


def _safe_label(label: str) -> str:
    """A label that is a valid ref component: letters, digits, dash, underscore, dot."""
    cleaned = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in label.strip())
    return cleaned.strip("-.")[:40]


async def list_checkpoints(
    driver: SandboxDriverProtocol,
    session_id: str,
    workdir: str = "/workspace",
    missed: bool = False,
) -> list[Checkpoint]:
    """Checkpoints of the repository in ``workdir``, newest first (empty outside a repository);
    with ``missed``, also the marks left where one could not be taken."""
    result = await _exec(
        driver,
        session_id,
        "git for-each-ref --sort=-creatordate "
        "--format='%(refname:strip=2)\t%(objectname:short)\t%(creatordate:unix)\t%(subject)' "
        f"{_sh_quote('refs/tags/' + CHECKPOINT_TAG_PREFIX + '*')}",
        workdir,
    )
    if result.exit_code != 0:
        return []
    read = [_checkpoint_of(line) for line in (result.stdout or "").splitlines()]
    found = [c for c in read if c is not None and (missed or c.label != MISSED_LABEL)]
    # By number, not by time: several checkpoints can share a second.
    return sorted(found, key=lambda c: (c.number, c.created_at), reverse=True)


def _checkpoint_of(line: str) -> Checkpoint | None:
    name, sha, created, subject = [*line.split("\t", 3), "", "", ""][:4]
    named = _CHECKPOINT_NAME.fullmatch(name)
    if named is None or not created.isdigit():
        return None
    marked = _CHECKPOINT_TURN.search(subject)
    turn = TurnMark(rewinds=int(marked[1]), index=int(marked[2])) if marked else None
    return Checkpoint(name, sha, int(created), int(named[1]), named[2] or "", turn)


async def repository_appeared_at(
    driver: SandboxDriverProtocol, session_id: str, workdir: str
) -> int | None:
    """When the repository was cloned or got its first commit here (epoch seconds); ``None``
    when its own log of the branch no longer says."""
    result = await _exec(
        driver, session_id, "git reflog show --date=unix --format=%gd HEAD | tail -n 1", workdir
    )
    oldest = re.search(r"@\{(\d+)\}\s*$", result.stdout or "")
    return int(oldest[1]) if oldest else None


async def restore_checkpoint(
    driver: SandboxDriverProtocol,
    session_id: str,
    reference: str,
    workdir: str,
    mode: RestoreMode,
) -> tuple[bool, str]:
    """Bring the files of ``reference`` back, after saving the current state as a checkpoint.

    ``files`` writes its files and keeps the ones created since; ``exact`` also removes those,
    but never one the snapshot's ignore rules covered; ``hard`` is ``exact`` with the branch
    back on the commit it was on. Nothing changes when the current state cannot be saved.
    Returns whether it was restored, and the checkpoint holding the state before (or why not,
    and what may have changed).
    """
    script = _script(_RESTORE_SCRIPT, reference=reference, mode=mode)
    taken = await list_checkpoints(driver, session_id, workdir)
    newest = max((c.number for c in taken), default=0)
    try:
        result = await _exec(driver, session_id, script, workdir, _RESTORE_TIMEOUT_SECONDS)
    except Exception as err:
        said = str(err)
    else:
        if result.exit_code == 0:
            return True, (result.stdout or "").strip().splitlines()[-1]
        said = _format_result(result, "").removeprefix("Error: ")
    # The state is saved before anything is written: without that save, nothing was.
    saved = [
        c.name
        for c in await list_checkpoints(driver, session_id, workdir)
        if c.number > newest and c.label == "before-restore"
    ]
    if not saved:
        return False, f"Nothing was changed: {said}"
    return False, (
        f"Some files may have been changed before it failed. The state before is saved as "
        f"checkpoint {saved[-1]}. {said}"
    )


async def git_revert(
    driver: SandboxDriverProtocol,
    session_id: str,
    reference: str,
    mode: str = "files",
    workdir: str = "/workspace",
) -> str:
    """Restore the workspace to a checkpoint/commit; the state before is saved as a checkpoint.

    ``mode='files'`` restores files only (safe). ``mode='hard'`` also moves the branch and
    MUST only be reached after human approval.
    """
    hard = mode == "hard"
    restored, detail = await restore_checkpoint(
        driver, session_id, reference, workdir, "hard" if hard else "files"
    )
    if not restored:
        return f"Error: {detail}"
    done = f"Hard reset to {reference}" if hard else f"Restored the files of {reference}"
    return f"{done}. The state before is saved as checkpoint '{detail}'."


async def git_push(
    session_id: str,
    branch: str | None = None,
    force_with_lease: bool = False,
    git_engine: CommitCapable | None = None,
    policy: GitPolicy | None = None,
    path: str | None = None,
    published: Callable[[str, str, str, str], Awaitable[None]] | None = None,
) -> str:
    """Publish the branch: the one way commits leave the sandbox (see ``BranchPublisher``)."""
    if git_engine is None:
        return "Error: GitHub is not configured; cannot publish the branch."
    spec = publish_spec_for_policy(policy or GitPolicy(), branch, force_with_lease, path)
    try:
        result = await git_engine.publish_branch(session_id, spec)
    except Exception as err:
        return f"Error: could not publish the branch: {err}"
    await _report_head(published, session_id, result)
    return describe_publication(result)


async def _report_head(
    published: Callable[[str, str, str, str], Awaitable[None]] | None,
    session_id: str,
    result: PublishResult,
) -> None:
    """The commit the remote branch is at, which the session's CI events are then about."""
    if published is not None and result.head_sha:
        await published(session_id, result.repository, result.branch, result.head_sha)


MAX_LISTED_COMMITS = 20
MAX_NOTICE_CHARS = 400


def describe_publication(result: PublishResult) -> str:
    where = f"{result.repository}@{result.branch}"
    if not result.moved:
        if not result.head_sha:
            return f"Nothing to publish: {result.branch} has no commit of its own."
        return f"Nothing to publish: {result.branch} is already up to date on {result.repository}."
    if result.via == "github_api" and result.rewritten:
        signed = "" if result.unsigned else ", so GitHub signed them"
        how = f"created through GitHub's API{signed}"
        lines = [
            f"Published {result.commits} commit(s) to {where} ({how}). Head: {result.head_sha[:12]}."
        ]
    else:
        lines = [f"Pushed {where}. Head: {result.head_sha[:12]}."]
    lines.extend(notice[:MAX_NOTICE_CHARS] for notice in result.notices)
    if result.rewritten:
        # The agent must not keep using hashes that no longer exist (in a message, a revert,
        # a later rebase): it is told which commit became which.
        lines.append(
            f"The commits were re-created on publication, so their hashes changed; your local "
            f"branch {result.branch} now points at the published history:"
        )
        listed = result.rewritten[-MAX_LISTED_COMMITS:]
        if len(listed) < len(result.rewritten):
            lines.append(f"  ({len(result.rewritten) - len(listed)} earlier ones: see git_log)")
        lines.extend(f"  {old[:12]} -> {new[:12]}" for old, new in listed)
    return "\n".join(lines)


# How the result of ``git_open_pr`` starts when the commits are online and nothing asks for review.
PUBLISHED_WITHOUT_PULL_REQUEST = "Error: the branch is published, but no pull request was opened"


async def git_open_pr(
    driver: SandboxDriverProtocol,
    session_id: str,
    title: str,
    body: str,
    target_branch: str | None = None,
    git_engine: CommitCapable | None = None,
    policy: GitPolicy | None = None,
    path: str | None = None,
    target_repository: str | None = None,
    published: Callable[[str, str, str, str], Awaitable[None]] | None = None,
) -> str:
    """Push the working branch and open a pull request per the organization's PR policy."""
    if git_engine is None:
        return "Error: GitHub App credentials are not configured; cannot open a pull request."
    if refusal := await _branch_is_the_base(driver, session_id, target_branch, path):
        return refusal
    effective = policy or GitPolicy()
    spec = publish_spec_for_policy(effective, path=path)
    try:
        result = await git_engine.publish_branch(session_id, spec)
    except Exception as err:
        return f"Error: could not publish the branch: {err}"
    await _report_head(published, session_id, result)
    if not result.head_sha:
        return f"Error: no pull request was opened. {describe_publication(result)}"
    request = PullRequestSpec(
        title=title,
        body=body,
        base=target_branch or "",
        repository=target_repository or "",
        token=effective.user_token if effective.publishes_as_member else None,
    )
    try:
        opened = await git_engine.open_pull_request(result, spec, request)
    except Exception as err:
        return (
            f"{PUBLISHED_WITHOUT_PULL_REQUEST}: {str(err)[:MAX_NOTICE_CHARS]}\n"
            f"{describe_publication(result)}\nDo not publish it again or on another branch: once "
            "the cause is settled, git_open_pr opens it from what is online."
        )
    head = f"{PULL_REQUEST_CREATED}{opened.url}"
    if not opened.created:
        head = (
            f"Pull request opened earlier: {opened.url} (this branch already had it; its title and "
            "description were left as they are)"
        )
    return "\n".join([head, *opened.notices, describe_publication(result)])


async def current_branch(driver: SandboxDriverProtocol, session_id: str, path: str | None) -> str:
    """The branch checked out in ``path``, or ""."""
    found = await _exec(driver, session_id, "git branch --show-current", path or "/workspace")
    return found.stdout.strip() if found.exit_code == 0 else ""


async def _branch_is_the_base(
    driver: SandboxDriverProtocol, session_id: str, target_branch: str | None, path: str | None
) -> str | None:
    """The refusal when the checked-out branch is the pull request's base.

    Checked before publishing: publishing would push commits made there straight onto the base
    branch, and GitHub then refuses the pull request with a bare "No commits between" (422).
    """
    workdir = path or "/workspace"
    branch = await current_branch(driver, session_id, path)
    base = target_branch
    if not base:
        remote_head = await _exec(
            driver, session_id, "git symbolic-ref --short refs/remotes/origin/HEAD", workdir
        )
        base = (
            remote_head.stdout.strip().removeprefix("origin/") if remote_head.exit_code == 0 else ""
        )
    if not branch or branch != base:
        return None
    return (
        f"Error: {branch} is checked out, and it is the pull request's base: nothing was "
        "published. Commit your changes on a new branch with git_commit (its `branch` argument), "
        "then call git_open_pr again."
    )


# How the result begins when the pull request is new, not one the branch already had.
PULL_REQUEST_CREATED = "Pull request opened: "
_PULL_REQUEST_URL = re.compile(r"https://[^/\s]+/([\w.-]+/[\w.-]+)/pull/(\d+)")
# A GitLab merge request: its project may sit in nested groups.
_MERGE_REQUEST_URL = re.compile(r"https://[^/\s]+/([\w.-]+(?:/[\w.-]+)+)/-/merge_requests/(\d+)")
_BITBUCKET_URL = re.compile(r"https://[^/\s]+/([\w.-]+/[\w.-]+)/pull-requests/(\d+)")


def _pull_request_in(text: str) -> re.Match[str] | None:
    if not text.startswith("Pull request opened"):
        return None
    return (
        _PULL_REQUEST_URL.search(text)
        or _MERGE_REQUEST_URL.search(text)
        or _BITBUCKET_URL.search(text)
    )


def parse_pull_request_url(text: str) -> tuple[str, int] | None:
    """``(owner/name, number)`` of the pull request a ``git_open_pr`` result links to."""
    match = _pull_request_in(text)
    return (match.group(1), int(match.group(2))) if match else None


def pull_request_url(text: str) -> str:
    """The address of the pull request a ``git_open_pr`` result links to, or ""."""
    match = _pull_request_in(text)
    return match.group(0) if match else ""


_RISKY_GIT_OPERATIONS = (
    ("rebase", r"\bgit\s+(?:-[^\s]+\s+)*rebase\b"),
    ("reset_hard", r"\bgit\s+(?:-[^\s]+\s+)*reset\b.*--(?:hard|merge)\b"),
    ("merge", r"\bgit\s+(?:-[^\s]+\s+)*merge\b"),
    ("cherry_pick", r"\bgit\s+(?:-[^\s]+\s+)*cherry-pick\b"),
    ("filter_branch", r"\bgit\s+(?:-[^\s]+\s+)*filter-branch\b"),
    ("force_push", r"\bgit\s+(?:-[^\s]+\s+)*push\s+.*--(?:force|force-with-lease)\b"),
    ("force_push", r"\bgit\s+(?:-[^\s]+\s+)*push\s+.*-[a-zA-Z]*f\b"),
)


def classify_risky_git_operation(command: str) -> str | None:
    """Return the operation name if the command rewrites history or discards changes, else None."""
    cmd = command.strip().lower()
    if "--abort" in cmd:
        return None
    for name, pattern in _RISKY_GIT_OPERATIONS:
        if re.search(pattern, cmd):
            return name
    return None


_MANUAL_GITHUB_WRITE_NOTICES = (
    (
        r"\bgit\s+(?:-[^\s]+\s+)*push\b",
        "Direct 'git push' from the sandbox shell cannot authenticate because the sandbox holds no credentials. "
        "Use the native 'git_push' tool (or 'git_open_pr') instead. It pushes your branch through Majordome's "
        "authenticated GitEngine, applies GitHub App tokens, and signs commits automatically.",
    ),
    (
        r"\bgh\s+pr\s+(?:create|merge|close|edit|reopen|review)\b",
        "The 'gh' CLI is not authenticated in the sandbox. Use the native 'git_open_pr' tool to open pull requests, "
        "or 'github_pull_request' for reviews and checks.",
    ),
    (
        r"\bgh\s+issue\s+(?:create|close|edit|reopen|comment|delete)\b",
        "The 'gh' CLI is not authenticated in the sandbox. Use the native 'github_issues' tool instead.",
    ),
    (
        r"\bgh\s+release\s+(?:create|delete|edit|upload)\b",
        "The 'gh' CLI is not authenticated in the sandbox. Use the native 'github_releases' tool instead.",
    ),
)


def notice_for_manual_github_write(command: str) -> str | None:
    """Return an instructional notice if the command attempts git push or gh CLI write operations."""
    cmd = command.strip().lower()
    for pattern, guidance in _MANUAL_GITHUB_WRITE_NOTICES:
        if re.search(pattern, cmd):
            return f"[Platform Guidance: {guidance}]"
    return None
