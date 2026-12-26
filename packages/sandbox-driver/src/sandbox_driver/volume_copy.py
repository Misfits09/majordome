"""The shell that reads a workspace while it may be in use: volume copies (both drivers) and
Docker's snapshot archives."""

from __future__ import annotations

import shlex

from specifications.interfaces.sandbox import CopiedWorkspace

# A workspace may hold several gigabytes of small files.
VOLUME_COPY_TIMEOUT_SECONDS = 900

# What cp, find and tar (GNU's and BusyBox's) print for a file of the source, always read as
# ``./...``, that was deleted or written to while they ran. The copy then holds the workspace as
# it was an instant later, as if it had been started then. GNU's cp names the target of a folder
# whose source went before its permissions were read.
_MOVED_ON = (
    r"""^(cp|find|tar): (.*["'])?\./.*: No such file or directory$"""
    r"|^cp: (failed to )?preserv(e|ing) .*: No such file or directory$"
    r"|^tar: \..*: (File removed before we read it|file changed as we read it)$"
    r"|^tar: error exit delayed from previous errors$"
)
# A file that still exists was left out or cut short: only a new attempt has it. BusyBox's cp
# says nothing at all of a folder it could not open, most often one deleted just before.
_START_OVER = (
    r"as it was replaced while being copied$|^tar: short read$|bytes; padding with zeros$"
    r"|^ended with status 1$"
)
_ATTEMPTS = 5


def _while_in_use(command: str, start_over: str) -> str:
    """Shell for ``command``, which fails only for what is wrong with the copy itself.

    Status 1 is how these tools report a file they could not read; anything else (a kill, a
    signal) is a failure whatever they printed before. ``start_over`` undoes a partial attempt.
    """
    return (
        "n=1; while :; do status=0; "
        f"errors=$({command} 2>&1) || status=$?; "
        "[ $status -ne 0 ] || break; "
        f"others=$(printf '%s\\n' \"$errors\" | grep -vE {shlex.quote(_MOVED_ON)} || true); "
        '[ $status -ne 1 ] || [ -z "$errors" ] || [ -n "$others" ] || break; '
        "others=${others:-ended with status $status}; "
        f"if [ $n -ge {_ATTEMPTS} ] || "
        f"! printf '%s\\n' \"$others\" | grep -qE {shlex.quote(_START_OVER)}; then "
        "printf '%s\\n' \"$others\" >&2; exit 1; fi; "
        f"n=$((n + 1)); {start_over}; done"
    )


def copy_script(source: str, target: str) -> str:
    """Copy the ``source`` folder into the empty ``target``, then print the report.

    ``cp -a`` keeps links, modes and owners; everything goes to one ``cp`` so that hard links stay
    hard links. When it fails, ``find`` names the folders that cannot be read, which BusyBox's cp
    does not. ``lost+found`` belongs to the filesystem, not to the workspace. The last two lines
    are the report ``parse_copy_report`` reads.
    """
    top_level = "-mindepth 1 -maxdepth 1 ! -name lost+found"
    copy = (
        f"find . {top_level} -exec sh -c '"
        f'cp -a -- "$@" {target}/ || {{ s=$?; [ $s -eq 1 ] || echo "cp ended with $s" >&2; '
        'find "$@" -type d >/dev/null; exit 1; }\' sh {} +'
    )
    clear = (
        f"find {target} {top_level} "
        '-exec sh -c \'chmod -R u+w -- "$@" 2>/dev/null; rm -rf -- "$@"\' sh {} +'
    )
    return (
        f"set -e; export LC_ALL=C; cd {source}; {_while_in_use(copy, clear)}; "
        f'chown "$(stat -c %u:%g .)" {target} 2>/dev/null || true; '
        f'chmod "$(stat -c %a .)" {target} 2>/dev/null || true; '
        f"find {target} -type f ! -path '{target}/lost+found/*' | wc -l; "
        f"test -e {target}/.git && echo git || echo files"
    )


def archive_script(source: str, archive: str) -> str:
    """Write the ``source`` folder to ``archive``, which exists only once it is complete."""
    partial = f"{archive}.partial"
    write = _while_in_use(f"tar czf {partial} -C {source} .", ":")
    return (
        f"export LC_ALL=C; ( {write} ) && mv {partial} {archive} || {{ rm -f {partial}; exit 1; }}"
    )


def parse_copy_report(output: str) -> CopiedWorkspace:
    count, kind = output.split()[-2:]
    return CopiedWorkspace(files=int(count), is_repository=kind == "git")
