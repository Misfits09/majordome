"""Getting source code into a blank sandbox: validate a repository, install git, clone it.

A cloud sandbox starts empty. The agent works out which repositories a task needs (from the
request, the knowledge bases and the skills it can read) and clones them with the
``clone_repository`` tool, which is built on these helpers; the API's repository-first sessions
use the same ones for a repository chosen up front, so there is one set of rules.
"""

from __future__ import annotations

import logging
import re
import shlex
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urlparse

from agent_core.context import current_execution_ctx
from agent_core.tools.clamp import clamp_output
from agent_core.tools.git_tools import mark_session_base_command
from agent_core.tools.project_instructions import (
    announce_cut,
    instruction_paths,
    read_root_instructions,
)
from specifications.interfaces.agent import TurnPolicy
from specifications.interfaces.git import is_valid_branch
from specifications.interfaces.git_host import (
    FORGE_LABELS,
    ForgeApiProtocol,
    github_web_url,
)
from specifications.interfaces.sandbox import SandboxDriverProtocol, SandboxStatus

logger = logging.getLogger(__name__)

_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9_.-]{1,100}$")
_FOLDER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
CLONE_TIMEOUT_SECONDS = 900
INSTALL_TIMEOUT_SECONDS = 300
WORKSPACE = "/workspace"

# Minimal images (python:*-slim, node:*-slim) ship without git or CA certificates, and a clone
# over https needs both. Package installation needs root, so a hardened non-root sandbox
# reports the gap instead of failing with "git: not found".
_ENSURE_GIT = (
    "command -v git >/dev/null 2>&1 || ("
    "(apt-get update -qq && apt-get install -y -qq --no-install-recommends git ca-certificates)"
    " || apk add --no-cache git ca-certificates"
    ") >/dev/null 2>&1; command -v git >/dev/null 2>&1"
)
_ACCESS_DENIED = re.compile(
    r"authentication failed|could not read (username|password)|repository not found"
    r"|invalid username or token|permission denied|returned error: 40[134]",
    re.IGNORECASE,
)


class InvalidRepositoryError(ValueError):
    """The repository or branch is not something a session may check out."""


@dataclass(frozen=True)
class RepoRef:
    url: str
    slug: str  # owner/name (GitLab: group/subgroup/name)
    forge: str = "github"


def parse_repository(raw: str) -> RepoRef:
    """Accept ``owner/name`` or an ``https`` URL on the deployment's GitHub; refuse the rest.

    The URL is passed to ``git clone`` inside the sandbox, so schemes that read the local
    filesystem (``file://``, plain paths) or carry credentials in the URL are refused here.
    """
    web = github_web_url()
    text = raw.strip()
    if _SLUG.match(text):
        slug = text
    else:
        parsed, github = urlparse(text), urlparse(web)
        if parsed.scheme != "https" or (parsed.hostname or "") != github.hostname:
            raise InvalidRepositoryError(f"Use owner/name or a {web}/owner/name URL.")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise InvalidRepositoryError("The repository URL must not carry credentials or query.")
        slug = parsed.path.strip("/").removesuffix(".git")
        if not _SLUG.match(slug):
            raise InvalidRepositoryError(f"Use owner/name or a {web}/owner/name URL.")
    return RepoRef(url=f"{web}/{slug}.git", slug=slug)


def parse_any_repository(
    raw: str, forge_of: Callable[[str], ForgeApiProtocol | None] | None = None
) -> RepoRef:
    """``parse_repository`` for GitHub, or the https URL of a repository on another forge."""
    text = raw.strip()
    forge = forge_of(text) if forge_of is not None and "://" in text else None
    if forge is None:
        return parse_repository(raw)
    parsed = urlparse(text)
    if parsed.scheme != "https" or "@" in parsed.netloc or parsed.query or parsed.fragment:
        raise InvalidRepositoryError(
            "Use the repository's https URL, without credentials or query."
        )
    try:
        slug = forge.repository_of(text.rstrip("/"))
    except RuntimeError as err:  # the publisher's refusal of a URL that is no repository's
        raise InvalidRepositoryError(str(err)) from err
    return RepoRef(url=f"{forge.web_url}/{slug}.git", slug=slug, forge=forge.kind)


def validate_branch(name: str) -> str:
    cleaned = name.strip()
    if not is_valid_branch(cleaned):
        raise InvalidRepositoryError(f"'{name}' is not a usable branch name.")
    return cleaned


async def ensure_git_available(driver: SandboxDriverProtocol, session_id: str) -> str | None:
    """Make sure ``git`` exists in the sandbox; returns why not, or ``None`` when it does."""
    result = await driver.exec_command(
        session_id, _ENSURE_GIT, timeout_seconds=INSTALL_TIMEOUT_SECONDS
    )
    if result.exit_code == 0:
        return None
    return (
        "git is not installed in this sandbox image and could not be installed "
        "(a non-root sandbox cannot install packages); use an image that includes git"
    )


def _folders_for(repo: RepoRef, directory: str | None) -> list[str]:
    """Where the clone may go, the first choice first: ``<name>``, then ``<owner>-<name>`` when
    another repository has that name. A folder that was asked for has no second choice."""
    names = [directory.strip()] if directory else [repo.slug.rsplit("/", 1)[-1]]
    if not _FOLDER.match(names[0]) or ".." in names[0]:
        raise InvalidRepositoryError(
            f"'{names[0]}' is not a usable folder name; use a single plain name like 'my-app'."
        )
    if not directory:
        names.append(repo.slug.lower().replace("/", "-")[:100])
    return [f"{WORKSPACE}/{name}" for name in names]


_LFS_MARKER = "--- git lfs"
_MAX_LFS_PATTERNS = 5
_SUMMARY = (
    "git rev-parse --abbrev-ref HEAD; git log -1 --format='%h %s (%cr)'; echo '--- top level'; "
    "ls -1A | head -40; "
    f"echo '{_LFS_MARKER}'; git grep -h -e '^[^#]*filter=lfs' -- '*.gitattributes' "
    f"| sed 's/[[:space:]].*//' | sort -u | head -n {_MAX_LFS_PATTERNS}"
)

_LFS_NOTICE = (
    "Git LFS is not available here, and this repository keeps files in it ({patterns}). They are "
    "small text pointers instead of their content: do not edit them, and do not add or replace "
    "files with these names (their content would be committed as ordinary files). If the task "
    "needs them, tell the person."
)


def _described(output: str) -> str:
    """What ``_SUMMARY`` printed, with a warning when some files are only LFS pointers."""
    summary, _, patterns = output.partition(_LFS_MARKER)
    if found := patterns.split():
        return f"{summary.strip()}\n{_LFS_NOTICE.format(patterns=', '.join(found)[:200])}"
    return summary.strip()


_NO_ACCESS = (
    "GitHub refused access to {slug}. Either the name is wrong or no credential with access "
    "to it is available to this sandbox (the member's linked GitHub account or the GitHub App "
    "installation must be able to read it). Do not retry or hunt for tokens. Check the name "
    "with github_find_repositories; if it still fails, carry on without that repository where "
    "you can, and say in your answer which repository you needed and that the user should link "
    "GitHub in Settings > Git & version control."
)


_NO_FORGE_ACCESS = (
    "{label} refused access to {slug}. Either the name is wrong or this session has no {label} "
    "token that can read it. Do not retry or hunt for tokens: carry on without it where you can, "
    "and say in your answer which repository you needed and that the user should add a {label} "
    "token in Settings > Git identity."
)


# One line per cloned folder: "<folder> <origin url>". The URL may carry a credential, so it is
# matched here and never returned to the model.
_LIST_CLONES = (
    'for d in /workspace/*/; do [ -d "${d}.git" ] || continue; '
    # As configured: ``remote get-url`` would answer the git gateway's address.
    'echo "$d $(git -C "$d" config --get remote.origin.url 2>/dev/null)"; done'
)


def _place_of(remote_url: str) -> str:
    """``host/owner/name`` of a remote, to compare two spellings of one repository."""
    text = remote_url.strip()
    scp = re.match(r"^[^@/\s]+@([^:/]+):(.+)$", text)
    parsed = urlparse(text)
    host, path = (scp[1], scp[2]) if scp else (parsed.hostname or "", parsed.path)
    return f"{host}/{path.strip('/').removesuffix('.git')}".lower()


async def local_clone_of(
    driver: SandboxDriverProtocol, session_id: str, repository: str
) -> str | None:
    """The sandbox folder holding a clone of ``repository``, or ``None``.

    Only looks while the sandbox is already running: asking must never start one.
    """
    try:
        wanted = _place_of(parse_repository(repository).url)
    except InvalidRepositoryError:
        return None
    if await driver.get_status(session_id) != SandboxStatus.RUNNING:
        return None
    result = await driver.exec_command(session_id, _LIST_CLONES, timeout_seconds=15)
    for line in (result.stdout or "").splitlines():
        folder, _, origin = line.partition(" ")
        if _place_of(origin) == wanted:
            return folder.rstrip("/")
    return None


@dataclass(frozen=True)
class CloneOutcome:
    """What a clone attempt produced: the text the agent reads and, on success, where."""

    message: str
    folder: str | None = None
    # The repository's own AGENTS.md / CLAUDE.md of a fresh clone, as a prompt section. Kept apart
    # from the message: a tool result is clamped and pruned, instructions are meant to stay.
    instructions: str | None = None


async def clone_repository(
    driver: SandboxDriverProtocol,
    session_id: str,
    repository: str,
    branch: str | None = None,
    directory: str | None = None,
    depth: int | None = None,
) -> str:
    outcome = await clone_into_workspace(driver, session_id, repository, branch, directory, depth)
    return f"{outcome.message}\n{outcome.instructions}" if outcome.instructions else outcome.message


async def root_instructions(
    driver: SandboxDriverProtocol, session_id: str, folder: str
) -> str | None:
    ctx = current_execution_ctx.get()
    policy = ctx.policy if ctx else TurnPolicy()
    if ctx is not None:
        ctx.instruction_folders.add(folder)
    return await read_root_instructions(
        driver,
        session_id,
        folder,
        instruction_paths(folder),
        policy.instructions_max_bytes,
        announce_cut,
        policy.review_base,
    )


async def clone_into_workspace(
    driver: SandboxDriverProtocol,
    session_id: str,
    repository: str,
    branch: str | None = None,
    directory: str | None = None,
    depth: int | None = None,
    forge_of: Callable[[str], ForgeApiProtocol | None] | None = None,
    opening: Callable[[str, str | None], Awaitable[None]] | None = None,
) -> CloneOutcome:
    """Clone ``repository`` into ``/workspace/<name>`` and describe what is there.

    Idempotent: an existing clone is refreshed with ``git fetch`` instead of failing, so the
    agent can call this whenever it is unsure the code is present. Another repository of the same
    name goes to ``/workspace/<owner>-<name>``. Returns a plain-language result (errors included)
    because the agent, not a person, reads it.

    A blobless partial clone of one branch: the whole history (so ``git log`` and ``git blame``
    work) with file contents fetched when first needed, which costs about what a shallow clone
    did. ``depth`` makes it shallow as well, for very large repositories.
    """
    try:
        repo = parse_any_repository(repository, forge_of)
        branch_name = validate_branch(branch) if branch else None
        targets = _folders_for(repo, directory)
    except InvalidRepositoryError as err:
        return CloneOutcome(f"Error: {err}")
    if (missing := await ensure_git_available(driver, session_id)) is not None:
        return CloneOutcome(f"Error: {missing}.")
    if opening is not None:
        await opening(repo.slug if repo.forge == "github" else repo.url, branch_name)

    shallow = f"--depth {max(1, int(depth))} " if depth else ""
    taken: list[str] = []
    for target in targets:
        exit_code, output = await _clone_unless_there(
            driver, session_id, repo, target, branch_name, shallow
        )
        if exit_code != 0:
            return _refused(repo, session_id, output)
        found, _, origin = output.partition("\n")[0].partition(" ")
        if found != _ALREADY_CLONED:
            break
        if _place_of(origin) == _place_of(repo.url):
            refreshed = await _refresh(driver, session_id, target, branch_name, shallow)
            return CloneOutcome(f"Already cloned {repo.slug} in {target}{refreshed}", target)
        taken.append(f"{target} holds {_place_of(origin).strip('/') or 'another repository'}")
    else:
        return CloneOutcome(
            f"Error: {repo.slug} was not cloned: {'; '.join(taken)}. Give another `directory`."
        )
    aside = f" ({taken[0]})" if taken else ""
    output, renamed = renamed_note(output, repo)
    aside += renamed
    message = (
        f"Cloned {repo.slug} into {target}{aside}\nbranch / last commit / top level:\n"
        f"{_described(output)}"
    )
    # The repository's own instructions come with a fresh clone, once: a repeat call would only
    # repeat what the agent already has in its context.
    return CloneOutcome(message, target, await root_instructions(driver, session_id, target))


_ALREADY_CLONED = "ALREADY_CLONED"


# Git's warning when a forge answered a repository's old name with its new address; it says so
# only when not ``--quiet``, so a clone's own chatter is dropped here instead.
_REDIRECTED = re.compile(r"^warning: redirecting to (\S+?)/?$\n?", re.MULTILINE)
_CHATTER = re.compile(r"^(Cloning into .*|done\.)$\n?", re.MULTILINE)


def renamed_note(output: str, repo: RepoRef) -> tuple[str, str]:
    """``output`` without git's redirect warning, and the sentence saying the new name."""
    output = _CHATTER.sub("", output)
    found = _REDIRECTED.search(output)
    if found is None:
        return output, ""
    path = urlparse(found[1]).path
    # Through the gateway the path is ``…/git/[<forge>/]<name>``.
    path = path.split("/git/", 1)[-1].strip("/").removesuffix(".git")
    if repo.forge != "github":
        path = path.removeprefix(f"{repo.forge}/")
    note = f"\nNote: {repo.slug} has been renamed to {path[:200]}: use the new name from now on."
    return _REDIRECTED.sub("", output), note


async def _clone_unless_there(
    driver: SandboxDriverProtocol,
    session_id: str,
    repo: RepoRef,
    target: str,
    branch: str | None,
    shallow: str,
) -> tuple[int, str]:
    """Clone into ``target``; when it is a repository already, only say so and name its origin."""
    folder = shlex.quote(target)
    branch_option = f"--branch {shlex.quote(branch)} " if branch else ""
    command = (
        f"if [ -e {folder}/.git ]; then "
        f'echo "{_ALREADY_CLONED} $(git -C {folder} config --get remote.origin.url)"; '
        f"else git clone --no-progress --filter=blob:none --no-tags {shallow}{branch_option}"
        f"{shlex.quote(repo.url)} {folder} 2>&1 "
        # Grouped: without the parentheses the summary's own `;` would run even after a failed clone.
        f"&& cd {folder} && ( {mark_session_base_command()}; {_SUMMARY} ); fi"
    )
    result = await driver.exec_command(session_id, command, timeout_seconds=CLONE_TIMEOUT_SECONDS)
    return result.exit_code, (result.stdout or "") + (result.stderr or "")


def _refused(repo: RepoRef, session_id: str, output: str) -> CloneOutcome:
    logger.warning("Agent clone of %s in %s failed: %s", repo.slug, session_id, output[-300:])
    if _ACCESS_DENIED.search(output):
        if repo.forge != "github":
            label = FORGE_LABELS[repo.forge]
            return CloneOutcome(_NO_FORGE_ACCESS.format(slug=repo.slug, label=label))
        return CloneOutcome(_NO_ACCESS.format(slug=repo.slug))
    return CloneOutcome(
        f"Error: could not clone {repo.slug}.\n{clamp_output(output.strip(), 1500)}"
    )


# What the refresh could not do, one line each before the summary.
_NOTE = "NOTE "


async def _refresh(
    driver: SandboxDriverProtocol, session_id: str, target: str, branch: str | None, shallow: str
) -> str:
    """Fetch an existing clone and check out ``branch`` when nothing uncommitted is in the way;
    what it is at now, and what was not done."""
    steps = [
        "git config remote.origin.fetch '+refs/heads/*:refs/remotes/origin/*'",
        f'said=$(git fetch {shallow}origin 2>&1) || echo "{_NOTE}The fetch failed, so this may '
        'be out of date: $(echo "$said" | tail -n 3 | tr "\\n" " ")"',
    ]
    if branch:
        name = shlex.quote(branch)
        kept = f"{_NOTE}The branch asked for was not checked out:"
        steps.append(
            f'if [ "$(git branch --show-current)" = {name} ]; then :; '
            'elif [ -n "$(git status --porcelain --untracked-files=no)" ]; then '
            f'echo "{kept} there are uncommitted changes."; '
            f"else said=$(git checkout -q {name} -- 2>&1) "
            f'|| echo "{kept} $(echo "$said" | tail -n 3 | tr "\\n" " ")"; fi'
        )
    steps.append(
        "behind=$(git rev-list --count 'HEAD..@{upstream}' 2>/dev/null || echo 0); "
        f'[ "$behind" = 0 ] || echo "{_NOTE}The checked-out branch is $behind commit(s) behind '
        'its remote: git merge --ff-only @{upstream} brings them."'
    )
    command = f"cd {shlex.quote(target)} && {{ {'; '.join([*steps, mark_session_base_command()])}; {_SUMMARY}; }}"
    result = await driver.exec_command(session_id, command, timeout_seconds=CLONE_TIMEOUT_SECONDS)
    lines = ((result.stdout or "") + (result.stderr or "")).splitlines()
    notes = [line.removeprefix(_NOTE)[:500] for line in lines if line.startswith(_NOTE)]
    summary = "\n".join(line for line in lines if not line.startswith(_NOTE))
    fetched = "" if any("fetch failed" in note for note in notes) else " (fetched the latest)"
    return "\n".join([fetched, *notes, "branch / last commit / top level:", _described(summary)])
