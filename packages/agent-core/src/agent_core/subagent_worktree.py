"""Where an isolated child works and how its changes come back: a git worktree on a branch of
its own, or a sandbox of its own whose changes return as that same kind of branch.

Every isolated child ends with a ``subagent/<id>`` branch in the parent's repository and a base
ref ``refs/majordome/subagent-base/<id>``: the diff between the two is exactly what the child did
(the parent's uncommitted and untracked files at the start are in the base, not in the diff).
The branch always descends from the base, wherever the child left ``HEAD``: work it made on
another commit (``git checkout -b fix main``) is first carried over to the base, since comparing
that commit with the base would show the parent's own files as removed. Work it left on several
commits comes back as several such branches (``subagent/<id>-2``), and the parent is told.
Merging is a three-way merge of that diff with the parent's working tree as it is now, edits and
new files included: it applies whole or, on a conflict, not at all, and commits nothing on the
parent's behalf. A child's tree is only removed once its branch holds the work; otherwise it is
kept, and ``collect_kept`` brings it back later.
"""

from __future__ import annotations

import hashlib
import logging
import posixpath
import re
import shlex
from dataclasses import dataclass, replace
from typing import Literal

from sandbox_driver.blobs import read_bytes, write_bytes
from sandbox_driver.seeding import seed_workspace_from

from agent_core.tools.git_tools import IN_THE_WAY, SUBAGENT_EMAIL
from specifications.interfaces.sandbox import (
    ExecResult,
    SandboxDriverProtocol,
    SandboxStatus,
    WorkspaceSpec,
)

logger = logging.getLogger(__name__)

WORKTREES_DIR = "/workspace/.majordome/worktrees"
# Never signed: the commits are the platform's own, and a key that cannot sign must not lose work.
_GIT_IDENTITY = (
    f"-c user.name='Majordome subagent' -c user.email={SUBAGENT_EMAIL} -c commit.gpgSign=false"
)
# Files in the git folder of a child's tree: what was there as it started, and the commit it was
# on once its work was put on its branches.
_KNOWN_COMMITS = "majordome-known-commits"
_COLLECTED = "majordome-collected"
# And the top folder of the tree a worktree stands for.
_MAIN_TREE = "majordome-main-tree"
SETUP_TIMEOUT_SECONDS = 60
BUNDLE_TIMEOUT_SECONDS = 120
DIFF_STAT_CHARS = 4_000
MERGE_DIFF_CHARS = 60_000
CONFLICT_CHARS = 6_000
OTHERS_SHOWN = 5
# A child's own commits, without what the session's repository already holds.
MAX_BUNDLE_BYTES = 200 * 1024 * 1024
# What a Kubernetes pod and its volume can carry of a sandbox id without shortening it.
MAX_SANDBOX_ID_CHARS = 50
# Between a session id and its child's. A subagent id holds neither "--" nor "."; a session id may.
_CHILD = "--"
_CUT = f"{_CHILD}."
_CUT_CHILD = re.compile(rf"{re.escape(_CUT)}[0-9a-f]{{16}}$")


class IsolationError(RuntimeError):
    """The child's own tree could not be prepared (it does not run, rather than writing to the
    parent's tree unannounced), or its work could not be brought back (its tree is kept)."""


@dataclass(frozen=True)
class Worktree:
    directory: str
    branch: str
    base_ref: str
    repository: str
    root: str = ""  # the top folder of ``repository``, which the tree stands for
    linked: tuple[str, ...] = ()  # dependency folders shared with it
    unlinked: tuple[str, ...] = ()  # virtual environments it has to make for itself


def branch_of(subagent_id: str) -> str:
    return f"subagent/{subagent_id}"


def base_ref_of(subagent_id: str) -> str:
    return f"refs/majordome/subagent-base/{subagent_id}"


def worktree_of(repository: str, subagent_id: str) -> Worktree:
    return Worktree(
        directory=posixpath.join(WORKTREES_DIR, subagent_id),
        branch=branch_of(subagent_id),
        base_ref=base_ref_of(subagent_id),
        repository=repository,
    )


def _note_known_commits(tree: str) -> str:
    """Shell that records what ``tree``'s repository holds as its child starts, in the git folder
    that goes away with it: any other commit found there later is the child's."""
    where = shlex.quote(tree)
    return (
        f"git -C {where} for-each-ref --format='^%(objectname)' "
        f'> "$(git -C {where} rev-parse --absolute-git-dir)/{_KNOWN_COMMITS}"'
    )


# A worktree holds no ignored file, so none of the installed dependencies. Each known folder of
# them that git ignores is made again as a folder of links to the session's own entries: a
# folder, so that ignore rules written for one (``node_modules/``) match it, and ignored by a file
# of its own, so that no commit ever takes the links.
_DEPENDENCY_FOLDERS = r"(^|/)(node_modules|\.venv|venv|vendor)/$"
MAX_LINKED_FOLDERS = 40
# Where a Python environment records what was installed from a local folder.
_LOCAL_INSTALLS = " ".join(
    f'"$from"/lib*/python*/site-packages/{name}'
    for name in ("*.pth", "*.egg-link", "*.dist-info/direct_url.json")
)
# A Python environment that holds something installed from the repository, or that ``uv run``
# would sync (it does before running), is not linked: what a child's tools write through the
# links would point the main tree's environment at a tree that is about to be removed.
_OWN_ENVIRONMENT = (
    '[ -f "$from/pyvenv.cfg" ] && { [ -f "$(dirname "$from")/uv.lock" ] || '
    f'grep -hF -- "$TOP" {_LOCAL_INSTALLS} 2>/dev/null | grep -qvF -- "$TOP/$dir/"; }}'
)
# Composer's autoloader finds the sources from its own real folder: linked, a child's tests
# would load the main tree's classes. These parts are copied instead.
_COMPOSER_COPIES = (
    '{ [ ! -f "$from/composer/installed.json" ] || for part in autoload.php composer bin; do '
    '[ ! -e "$to/$part" ] || { rm "$to/$part" && cp -R "$from/$part" "$to/$part"; }; done; }'
)


def _link_dependencies(repository: str, directory: str) -> str:
    """Shell that prints the repository's top folder (and notes it in the tree's git folder),
    then links its dependency folders."""
    repo, tree = shlex.quote(repository), shlex.quote(directory)
    return (
        f'TOP="$(git -C {repo} rev-parse --show-toplevel)" && echo "top=$TOP" && '
        f'echo "$TOP" > "$(git -C {tree} rev-parse --absolute-git-dir)/{_MAIN_TREE}" && '
        f'{{ git -C "$TOP" ls-files --others --ignored --exclude-standard --directory 2>/dev/null '
        f"| grep -E {shlex.quote(_DEPENDENCY_FOLDERS)} | head -n {MAX_LINKED_FOLDERS} "
        "| while IFS= read -r dir; do "
        f'dir="${{dir%/}}"; from="$TOP/$dir"; to={tree}"/$dir"; '
        'if [ -d "$from" ] && [ ! -L "$from" ] && [ -d "$(dirname "$to")" ] && '
        '[ ! -e "$to" ] && [ ! -L "$to" ]; then '
        f'if {_OWN_ENVIRONMENT}; then echo "own=$dir"; else '
        'mkdir "$to" && find "$from" -mindepth 1 -maxdepth 1 ! -name .gitignore '
        """-exec sh -c 'ln -s "$@" "$0"' "$to/" {} + && """
        f"{_COMPOSER_COPIES} && "
        'printf \'*\\n\' > "$to/.gitignore" && echo "link=$dir"; '
        "fi; fi; done; true; }"
    )


def _setup_command(repository: str, directory: str, branch: str, base_ref: str) -> str:
    repo, tree = shlex.quote(repository), shlex.quote(directory)
    return " && ".join(
        [
            f"mkdir -p {shlex.quote(WORKTREES_DIR)}",
            f'BASE="$(git -C {repo} stash create 2>/dev/null)"',
            f'BASE="${{BASE:-$(git -C {repo} rev-parse HEAD)}}"',
            f'git -C {repo} worktree add -q -b {shlex.quote(branch)} {tree} "$BASE"',
            # Untracked files go into the base commit, so they are the starting point and never
            # show as the child's changes.
            f"( (git -C {repo} ls-files --others --exclude-standard -z | "
            f"tar -C {repo} --null -T - -cf - | tar -C {tree} -xf -) || true )",
            f"git -C {tree} add -A",
            f"git {_GIT_IDENTITY} -C {tree} commit -q --allow-empty --no-verify -m 'subagent base'",
            f"git -C {tree} update-ref {shlex.quote(base_ref)} HEAD",
            _note_known_commits(directory),
            _link_dependencies(repository, directory),
        ]
    )


async def setup_worktree(
    driver: SandboxDriverProtocol, session_id: str, repository: str, subagent_id: str
) -> Worktree:
    """A worktree of ``repository`` with its uncommitted and untracked files and its installed
    dependencies, on its own branch."""
    worktree = worktree_of(repository, subagent_id)
    command = _setup_command(repository, worktree.directory, worktree.branch, worktree.base_ref)
    result = await driver.exec_command(session_id, command, timeout_seconds=SETUP_TIMEOUT_SECONDS)
    if result.exit_code != 0:
        detail = (result.stderr or result.stdout or "").strip()[-500:]
        raise IsolationError(f"could not create a worktree of {repository}: {detail}")
    said = [line.partition("=") for line in (result.stdout or "").splitlines()]
    return replace(
        worktree,
        root=next((value for name, _, value in said if name == "top"), repository),
        linked=tuple(value for name, _, value in said if name == "link"),
        unlinked=tuple(value for name, _, value in said if name == "own"),
    )


# ``three_way <base> <ours> <theirs>`` merges trees in the temporary index ``$index`` and folder
# ``$folder``; it fails on a conflict, which stays there to be shown. ``git-merge-one-file`` does
# it with any git; ``merge-tree`` needs a recent one. For a file both sides added it reads the
# empty blob, which it names without writing it: so it is written first.
_THREE_WAY = r"""
three_way() {
  git hash-object -w --stdin </dev/null >/dev/null &&
    rm -rf "$folder" && mkdir "$folder" && git read-tree "$2" && git read-tree -i -m --aggressive "$1" "$2" "$3" &&
    GIT_DIR=$(git rev-parse --absolute-git-dir) GIT_WORK_TREE="$folder" \
      git merge-index -o git-merge-one-file -a >"$index.said" 2>&1
}
"""

# Every line of work the child left is brought back, each as a branch of its own that descends
# from the base: they are never mixed (one may be a first try the other replaces) and never
# dropped. Work is on the child's branch, on the commit it ended on, or on a branch it was on
# and left. ``subagent/<id>`` gets the branch it ended on if it committed there, else its own,
# else another it committed on, else the files it left on a commit that was there before; the
# others that hold something more become ``subagent/<id>-2`` and so on, merged by that id.
# Work that does not descend from the base is what the child did since the last commit it did not
# make; that is merged into the base, or, where the two conflict, gets a base of its own, for the
# parent to see the conflict when it merges.
_COMMIT_SCRIPT = (
    r"""
set -e
cd "$tree"
gitdir=$(git rev-parse --absolute-git-dir)
at=$(git rev-parse -q --verify HEAD || true)
# A command that names the main tree runs on this one (``own_tree``): where it wrote this tree's
# path into a file, the main tree's goes back, or the merged file would name a removed folder.
main_tree=$(cat "$gitdir/"""
    + _MAIN_TREE
    + r"""" 2>/dev/null || true)
if [ -n "$main_tree" ]; then
  git -c core.quotePath=false grep -lIF --untracked -e "$tree" | while IFS= read -r file; do
    sed "s|$tree|$main_tree|g" "$file" > "$gitdir/rewritten" && cat "$gitdir/rewritten" > "$file"
  done
fi
git add -A
if ! git diff --cached --quiet; then
  git """
    + _GIT_IDENTITY
    + r""" commit -q --no-verify -m "$message"
elif [ -n "$at" ] && [ "$at" = "$(cat "$gitdir/"""
    + _COLLECTED
    + r"""" 2>/dev/null)" ]; then
  exit 0  # Tried again: its branches hold everything already.
fi
start=$(git rev-parse -q --verify "$base^{commit}")
its_own() {
  { cat "$gitdir/"""
    + _KNOWN_COMMITS
    + r"""" 2>/dev/null || true; echo "^$start"; } \
    | git rev-list --ignore-missing --stdin "$@"
}
commit_tree() { git """
    + _GIT_IDENTITY
    + r""" commit-tree "$@"; }
index=$(mktemp)
export GIT_INDEX_FILE="$index"
folder=$(mktemp -d)
trap 'rm -rf "$index" "$index.lock" "$index.said" "$folder"' EXIT

# ``carry <commit>``: its work is the change from ``$from`` to ``$to``, a descendant of it.
carry() {
  from=$start to=$1
  if git merge-base --is-ancestor "$from" "$to"; then return; fi
  left=$(its_own --first-parent --boundary "$to" | sed -n 's/^-//p' | head -n 1)
  if [ -n "$left" ]; then left="$left^{tree}"; else left=$(git mktree </dev/null); fi
  if three_way "$left" "$start^{tree}" "$to^{tree}"; then
    merged=$(git write-tree)
  else
    merged="$to^{tree}"
    from=$(commit_tree "$left" -m 'subagent base')
  fi
  to=$(commit_tree "$merged" -p "$from" -m "$message")
}

head=$(git rev-parse -q --verify HEAD || true)
here=$(git symbolic-ref -q HEAD || true)
tips=$(git rev-parse -q --verify "$branch^{commit}" || true)
last=
if [ -z "$at" ] || [ -z "$(its_own -n 1 "$at")" ]; then
  last=$head  # It committed nothing there: it may only have looked, and left files behind.
elif [ -n "$here" ]; then
  tips="$head $tips"
else
  tips="$tips $head"
fi
# In a worktree the other branches are the session's too: the child's are those it was on.
visited=$(git log -g --format=%H HEAD 2>/dev/null || true)
elsewhere=
refs=$(git for-each-ref --format='%(objectname) %(refname) %(worktreepath)' \
  --sort=-committerdate refs/heads)
while read -r tip name where; do
  case "$name" in "$here" | "$branch" | "$branch"-*) continue ;; esac
  if [ -n "$where" ]; then
    elsewhere="$elsewhere $tip"
  else
    case "$visited" in *"$tip"*) tips="$tips $tip" ;; esac
  fi
done <<REFS
$refs
REFS
work=
main=
for tip in $tips $last; do
  if [ -z "$(its_own -n 1 "$tip")" ]; then continue; fi
  work="$work $tip"
  if [ -z "$main" ] || git merge-base --is-ancestor "$main" "$tip"; then main=$tip; fi
done
carry "${main:-$start}"
main_from=$from main_to=$to
if [ -n "$work" ]; then work=$(git merge-base --independent $work); fi
for tip in $work; do
  # Not what it only looked at: a commit it fetched, or one made meanwhile in another tree.
  if [ "$tip" = "$main" ] || [ -z "$(its_own -n 1 "$tip" --not --remotes $elsewhere)" ]; then
    continue
  fi
  carry "$tip"
  if three_way "$from^{tree}" "$main_to^{tree}" "$to^{tree}" &&
    [ "$(git write-tree)" = "$(git rev-parse "$main_to^{tree}")" ]; then
    continue
  fi
  n=2
  while git rev-parse -q --verify "$branch-$n" >/dev/null; do n=$((n + 1)); done
  git update-ref "$base-$n" "$from"
  git update-ref "$branch-$n" "$to"
done
# Detached first: its files are those of ``HEAD``, not of the commit the branch may move to.
if [ -n "$head" ]; then git update-ref --no-deref HEAD "$head"; fi
git update-ref "$base" "$main_from"
git update-ref "$branch" "$main_to"
echo "$head" > "$gitdir/"""
    + _COLLECTED
    + r""""
"""
)


def _assign(**values: str) -> str:
    return "\n".join(f"{name}={shlex.quote(value)}" for name, value in values.items())


async def _commit_work(
    driver: SandboxDriverProtocol, sandbox_id: str, tree: str, subagent_id: str, role: str
) -> None:
    """Commit everything in ``tree`` and leave the child's branch on its work."""
    values = _assign(
        tree=tree,
        branch=f"refs/heads/{branch_of(subagent_id)}",
        base=base_ref_of(subagent_id),
        message=f"{role} subagent changes",
    )
    result = await driver.exec_command(
        sandbox_id,
        f"{values}\n{_THREE_WAY}{_COMMIT_SCRIPT}",
        timeout_seconds=BUNDLE_TIMEOUT_SECONDS,
    )
    if result.exit_code != 0:
        raise IsolationError(f"its changes could not be committed: {_said(result)}")


def _said(result: ExecResult) -> str:
    return (result.stderr or result.stdout or "no output").strip()[-500:]


async def other_branches(
    driver: SandboxDriverProtocol, session_id: str, repository: str, subagent_id: str
) -> list[str]:
    """The ids that name the work a child left apart from its branch, to merge like a child's."""
    result = await driver.exec_command(
        session_id,
        f"git -C {shlex.quote(repository)} for-each-ref --format='%(refname)' "
        f"{shlex.quote(f'refs/heads/{branch_of(subagent_id)}-*')}",
        timeout_seconds=30,
    )
    prefix = f"refs/heads/{branch_of('')}"
    lines = (result.stdout or "").splitlines()
    return [line.removeprefix(prefix) for line in lines if line.startswith(prefix)]


def other_work_note(subagent_id: str, others: list[str]) -> str:
    """What the parent is told of ``other_branches`` ("" for none)."""
    if not others:
        return ""
    more = f" and {len(others) - OTHERS_SHOWN} more" if len(others) > OTHERS_SHOWN else ""
    return (
        f"Subagent {subagent_id} also left work on other commits, which is not part of "
        f"{branch_of(subagent_id)}: it may add to it or be another version of it. Review and "
        "merge it with `merge_subagent_branch`, subagent_id "
        f"{', '.join(others[:OTHERS_SHOWN])}{more}."
    )


async def commit_worktree(
    driver: SandboxDriverProtocol, session_id: str, worktree: Worktree, role: str
) -> None:
    subagent_id = worktree.branch.removeprefix(branch_of(""))
    await _commit_work(driver, session_id, worktree.directory, subagent_id, role)


async def changed_files(
    driver: SandboxDriverProtocol, session_id: str, repository: str, subagent_id: str
) -> tuple[str, list[str]]:
    """The diff stat and the files the child changed, from git (edits made through a shell
    command count as much as the edit tools')."""
    repo = shlex.quote(repository)
    span = f"{shlex.quote(base_ref_of(subagent_id))} {shlex.quote(branch_of(subagent_id))}"
    stat = await driver.exec_command(
        session_id, f"git -C {repo} diff --stat {span}", timeout_seconds=30
    )
    names = await driver.exec_command(
        session_id, f"git -C {repo} diff --name-only {span}", timeout_seconds=30
    )
    files = [line.strip() for line in (names.stdout or "").splitlines() if line.strip()]
    return (stat.stdout or "").strip()[-DIFF_STAT_CHARS:], files


async def uncommitted_files(
    driver: SandboxDriverProtocol, session_id: str, repository: str
) -> list[str]:
    """Files changed in a tree since its last commit (a child that shared the parent's tree)."""
    result = await driver.exec_command(
        session_id,
        f"git -C {shlex.quote(repository)} status --porcelain --untracked-files=all",
        timeout_seconds=30,
    )
    return [line[3:].strip() for line in (result.stdout or "").splitlines() if len(line) > 3]


async def drop_branch(
    driver: SandboxDriverProtocol, session_id: str, repository: str, subagent_id: str
) -> None:
    """Delete a child's branch and the refs that go with it, once nothing is left to merge from
    them. A branch someone checked out is left as it is, and its refs with it."""
    branch = shlex.quote(branch_of(subagent_id))
    refs = " && ".join(
        f"git update-ref -d {shlex.quote(ref)}"
        for ref in (base_ref_of(subagent_id), start_ref_of(subagent_id))
    )
    await driver.exec_command(
        session_id,
        f"cd {shlex.quote(repository)} && "
        f"{{ ! git rev-parse -q --verify refs/heads/{branch} >/dev/null || "
        f"git branch -q -D {branch}; }} && {refs}",
        timeout_seconds=30,
    )


async def tree_state(driver: SandboxDriverProtocol, session_id: str, repository: str) -> str:
    """The git tree of ``repository``'s files as they are now (``""`` when it cannot be read),
    without touching its index."""
    result = await driver.exec_command(
        session_id,
        f"cd {shlex.quote(repository)} && index=$(mktemp) && trap 'rm -f \"$index\"' EXIT && "
        '{ cp "$(git rev-parse --git-path index)" "$index" 2>/dev/null || rm -f "$index"; } && '
        'export GIT_INDEX_FILE="$index" && git add -A && git write-tree',
        timeout_seconds=SETUP_TIMEOUT_SECONDS,
    )
    return (result.stdout or "").strip() if result.exit_code == 0 else ""


async def changed_since(
    driver: SandboxDriverProtocol, session_id: str, repository: str, before: str
) -> list[str]:
    """The files of ``repository`` that differ from ``tree_state`` as it was."""
    now = await tree_state(driver, session_id, repository)
    if not before or not now or now == before:
        return []
    result = await driver.exec_command(
        session_id,
        f"git -C {shlex.quote(repository)} -c core.quotePath=false "
        f"diff --name-only {shlex.quote(before)} {shlex.quote(now)}",
        timeout_seconds=30,
    )
    return [line for line in (result.stdout or "").splitlines() if line]


async def remove_worktree(
    driver: SandboxDriverProtocol, session_id: str, worktree: Worktree
) -> None:
    tree = shlex.quote(worktree.directory)
    await driver.exec_command(
        session_id,
        f"git -C {shlex.quote(worktree.repository)} worktree remove --force {tree} 2>/dev/null "
        f"|| rm -rf {tree}",
        timeout_seconds=SETUP_TIMEOUT_SECONDS,
    )


async def branch_diff(
    driver: SandboxDriverProtocol, session_id: str, repository: str, subagent_id: str
) -> str:
    """The child's whole change as a unified diff, clamped for an approval card."""
    span = f"{shlex.quote(base_ref_of(subagent_id))} {shlex.quote(branch_of(subagent_id))}"
    result = await driver.exec_command(
        session_id, f"git -C {shlex.quote(repository)} diff {span}", timeout_seconds=30
    )
    if result.exit_code != 0:
        return ""
    diff = result.stdout or ""
    if len(diff) > MERGE_DIFF_CHARS:
        return f"{diff[:MERGE_DIFF_CHARS]}\n[... diff cut at {MERGE_DIFF_CHARS} characters]"
    return diff


# A three-way merge in a temporary index and folder, so a conflict leaves nothing behind: base is
# where the child started, ours the parent's tree as it is (edits and new files, committed or
# not). Only the files that differ are written, and never over a file git ignores here (it is in
# neither tree, and ``read-tree`` takes ignored files for expendable).
_MERGE_SCRIPT = (
    _THREE_WAY
    + r"""
set -e
cd "$repository"
cd "$(git rev-parse --show-toplevel)"
index=$(mktemp)
folder=$(mktemp -d)
writing=
# Until it writes, however it fails, the tree is as it was: that is exit status 1.
trap 'code=$?; rm -rf "$index" "$index.lock" "$folder"
  if [ -z "$writing" ] && [ "$code" -ne 0 ]; then exit 1; fi' EXIT
export GIT_INDEX_FILE="$index"
if git rev-parse -q --verify HEAD >/dev/null; then git read-tree HEAD; else git read-tree --empty; fi
git add -A
ours=$(git write-tree)
if ! three_way "$base" "$ours" "$theirs"; then
  git -c core.quotePath=false ls-files -u | cut -f 2 | sort -u | while IFS= read -r name; do
    echo "Conflict in $name:"
    sed -n -e 's/^<<<<<<< .*/<<<<<<< your tree/' -e 's/^>>>>>>> .*/>>>>>>> the subagent/' \
      -e '/^<<<<<<< /,/^>>>>>>> /p' "$folder/$name" 2>/dev/null || true
    grep -F -- "$name" "$index.said" || true
  done
  rm -f "$index.said"
  exit 1
fi
rm -f "$index.said"
merged=$(git write-tree)
git read-tree "$ours"
git update-index -q --refresh || true
git diff-tree -r -z --name-only --diff-filter=A "$ours" "$merged" | xargs -0 sh -c '
  for name; do
    """
    + IN_THE_WAY
    + r"""
    # One of the tree itself is there no more in the merge: the child made it a folder.
    if [ -n "$in_the_way" ] && ! git cat-file -e "$0:$in_the_way" 2>/dev/null; then
      name=$in_the_way
    elif [ -n "$in_the_way" ] || { [ ! -e "$name" ] && [ ! -L "$name" ]; }; then
      continue
    elif [ -d "$name" ] && [ ! -L "$name" ]; then
      # A folder the child replaced: what goes with it and is in no tree is what git ignores.
      name=$(git -c core.quotePath=false --literal-pathspecs ls-files --others -- "$name" \
        | head -n 1)
      [ -n "$name" ] || continue
    fi
    echo "$name exists here, and git ignores it: it would be overwritten"
    exit 1
  done' "$ours"
writing=1
git read-tree -m -u "$ours" "$merged" || {
  echo "Your tree as it was is git tree $ours"
  exit 3
}
"""
)


# ``refused``: the tree is as it was. ``partial``: writing it failed, or was cut short.
MergeOutcome = Literal["merged", "refused", "partial"]


async def apply_branch(
    driver: SandboxDriverProtocol, session_id: str, repository: str, subagent_id: str
) -> tuple[MergeOutcome, str]:
    """Merge the child's change into the parent's working tree; how it went, and what git said
    when it did not merge."""
    assigned = _assign(
        repository=repository,
        base=f"{base_ref_of(subagent_id)}^{{tree}}",
        theirs=f"refs/heads/{branch_of(subagent_id)}^{{tree}}",
    )
    try:
        result = await driver.exec_command(
            session_id, assigned + _MERGE_SCRIPT, timeout_seconds=SETUP_TIMEOUT_SECONDS
        )
    except Exception as err:
        return "partial", str(err)[:CONFLICT_CHARS]
    said = (result.stdout + result.stderr).strip()
    if len(said) > CONFLICT_CHARS:
        said = f"{said[:CONFLICT_CHARS]}\n[... cut at {CONFLICT_CHARS} characters]"
    if result.exit_code == 0:
        return "merged", said
    return ("refused" if result.exit_code == 1 else "partial"), said


# --- a sandbox of its own ---------------------------------------------------------------------


def child_sandbox_id(session_id: str, subagent_id: str) -> str:
    """A sandbox id of the child's own. A session id too long to be carried whole (a mission's)
    is cut, and a digest keeps the child apart from its session and from its siblings."""
    named = f"{session_id}{_CHILD}{subagent_id}"
    if len(named) <= MAX_SANDBOX_ID_CHARS:
        return named
    digest = hashlib.sha256(named.encode()).hexdigest()[:16]
    return f"{session_id[: MAX_SANDBOX_ID_CHARS - len(_CUT) - len(digest)]}{_CUT}{digest}"


def cut_session_id(sandbox_id: str) -> str | None:
    """The start of the session id in a child's id that had to be cut; ``None`` for any other."""
    cut = _CUT_CHILD.search(sandbox_id)
    return sandbox_id[: cut.start()] if cut else None


def start_ref_of(subagent_id: str) -> str:
    return f"refs/majordome/subagent-start/{subagent_id}"


def _start_command(repository: str, subagent_id: str) -> str:
    """Shell that commits the tree of ``repository`` as it is, touching neither index nor branch."""
    repo, ref = shlex.quote(repository), shlex.quote(start_ref_of(subagent_id))
    return (
        f"cd {repo} && index=$(mktemp) && trap 'rm -f \"$index\"' EXIT && "
        'export GIT_INDEX_FILE="$index" && '
        "parent=$(git rev-parse -q --verify HEAD || true) && "
        'if [ -n "$parent" ]; then git read-tree HEAD; else git read-tree --empty; fi && '
        "git add -A && tree=$(git write-tree) && "
        f'commit=$(git {_GIT_IDENTITY} commit-tree "$tree" ${{parent:+-p "$parent"}} '
        "-m 'subagent start') && "
        f'git update-ref {ref} "$commit"'
    )


def session_of_sandbox(sandbox_id: str) -> str | None:
    """The session a sandbox works for: its own, or the one whose subagent it is. ``None`` when
    a child's id had to be cut and no longer says.

    Only a reading of the id: a session's own id may contain ``--`` (a chat thread's does), so
    a caller that can look the session up tries the whole id first."""
    if cut_session_id(sandbox_id) is not None:
        return None
    return sandbox_id.rpartition(_CHILD)[0] or sandbox_id


async def provision_child_sandbox(
    driver: SandboxDriverProtocol,
    session_id: str,
    spec: WorkspaceSpec,
    repository: str,
    subagent_id: str,
) -> None:
    """A sandbox seeded from the session's workspace (as a fork seeds its own)."""
    # The state the child starts from, recorded in both repositories: only what the child does
    # on top of it has to travel back.
    marked = await driver.exec_command(
        session_id,
        _start_command(repository, subagent_id),
        timeout_seconds=SETUP_TIMEOUT_SECONDS,
    )
    if marked.exit_code != 0:
        raise IsolationError(f"could not record the state of {repository}: {_said(marked)}")
    try:
        await seed_workspace_from(driver, session_id, spec)
        await driver.start_sandbox(spec.session_id)
    except Exception as err:
        raise IsolationError(f"could not start a sandbox of its own: {err}") from err


async def start_child_branch(
    driver: SandboxDriverProtocol, child_id: str, repository: str, subagent_id: str
) -> None:
    """In the child's sandbox: the seeded tree, as is, becomes the base the change is measured
    from (the parent may have moved on while it was copied)."""
    repo, branch = shlex.quote(repository), f"refs/heads/{branch_of(subagent_id)}"
    command = " && ".join(
        [
            f"git -C {repo} update-ref {shlex.quote(branch)} {shlex.quote(start_ref_of(subagent_id))}",
            f"git -C {repo} symbolic-ref HEAD {shlex.quote(branch)}",
            f"git -C {repo} add -A",
            f"git {_GIT_IDENTITY} -C {repo} commit -q --allow-empty --no-verify -m 'subagent base'",
            f"git -C {repo} update-ref {shlex.quote(base_ref_of(subagent_id))} HEAD",
            _note_known_commits(repository),
        ]
    )
    result = await driver.exec_command(child_id, command, timeout_seconds=SETUP_TIMEOUT_SECONDS)
    if result.exit_code != 0:
        raise IsolationError(
            f"could not prepare the repository in the child's sandbox: {result.stderr}"
        )


async def bring_back_branch(
    driver: SandboxDriverProtocol,
    session_id: str,
    child_id: str,
    repository: str,
    subagent_id: str,
    role: str,
) -> None:
    """Commit the child's work in its sandbox and copy its commits, on the base they were made
    from, into the session's repository: whatever the parent did since cannot refuse them."""
    repo, branch = shlex.quote(repository), branch_of(subagent_id)
    start, base = start_ref_of(subagent_id), base_ref_of(subagent_id)
    refs = [f"refs/heads/{branch}", base]
    others = [f"{ref}-*" for ref in refs]
    bundle = f"/tmp/majordome-{subagent_id}.bundle"
    await _commit_work(driver, child_id, repository, subagent_id, role)
    packed = await driver.exec_command(
        child_id,
        f"git -C {repo} bundle create {shlex.quote(bundle)} "
        f"{shlex.join([*refs, *(f'--glob={ref}' for ref in others), f'^{start}'])}",
        timeout_seconds=BUNDLE_TIMEOUT_SECONDS,
    )
    if packed.exit_code != 0:
        raise IsolationError(f"its changes could not be packed: {_said(packed)}")
    data = await read_bytes(driver, child_id, bundle, max_bytes=MAX_BUNDLE_BYTES)
    await write_bytes(driver, session_id, bundle, data, max_bytes=MAX_BUNDLE_BYTES)
    fetched = shlex.join(f"+{ref}:{ref}" for ref in (*refs, *others))
    imported = await driver.exec_command(
        session_id,
        f"git -C {repo} fetch -q --no-tags {shlex.quote(bundle)} {fetched}; status=$?; "
        f"rm -f {shlex.quote(bundle)}; "
        f"[ $status -eq 0 ] && git -C {repo} update-ref -d {shlex.quote(start)}; exit $status",
        timeout_seconds=BUNDLE_TIMEOUT_SECONDS,
    )
    if imported.exit_code != 0:
        raise IsolationError(f"its changes could not be imported: {_said(imported)}")


async def collect_kept(
    driver: SandboxDriverProtocol, session_id: str, repository: str, subagent_id: str, role: str
) -> bool:
    """Bring back the work of a child whose tree was kept because that failed when it ended;
    ``False`` when no tree of it is left."""
    repo = shlex.quote(repository)
    worktree = worktree_of(repository, subagent_id)
    there = await driver.exec_command(
        session_id, f"test -d {shlex.quote(worktree.directory)}", timeout_seconds=30
    )
    if there.exit_code == 0:
        await commit_worktree(driver, session_id, worktree, role)
        await remove_worktree(driver, session_id, worktree)
        return True
    # Recorded before a child's sandbox is seeded and dropped once its work is here: without it
    # there is nothing to fetch, and the id may name no child at all.
    waiting = await driver.exec_command(
        session_id,
        f"git -C {repo} rev-parse -q --verify {shlex.quote(start_ref_of(subagent_id))}",
        timeout_seconds=30,
    )
    if waiting.exit_code != 0:
        return False
    child_id = child_sandbox_id(session_id, subagent_id)
    status = await driver.get_status(child_id)
    if status in (SandboxStatus.NON_EXISTENT, SandboxStatus.DESTROYED):
        return False
    if status != SandboxStatus.RUNNING:
        await driver.start_sandbox(child_id)
    await bring_back_branch(driver, session_id, child_id, repository, subagent_id, role)
    try:
        await driver.destroy_workspace(child_id)
    except Exception as err:
        # The work is here all the same; what is left goes with the session.
        logger.warning("The sandbox of subagent %s is still there: %s", subagent_id, err)
    return True
