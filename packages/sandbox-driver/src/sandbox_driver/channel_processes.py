"""The processes of a terminal or a process channel: ending them, and telling whether any runs.

Closing the connection alone leaves the shell, its jobs and their watchers running. Each channel
exports a tag holding its own process id before it starts its program. What belongs to the channel
is that program, its descendants and its session; on close they get SIGHUP, then SIGKILL. What
detached itself from all of that (``setsid``, ``tmux``, a server a coding CLI left behind) stays,
as when an SSH connection closes. ``SANDBOX_KEEP_TERMINAL_PROCESSES=true`` ends nothing.
"""

from __future__ import annotations

import logging
import os
from uuid import uuid4

from sandbox_driver.file_io import Runner

logger = logging.getLogger(__name__)

CHANNEL_VARIABLE = "MAJORDOME_CHANNEL"
KEEP_VARIABLE = "SANDBOX_KEEP_TERMINAL_PROCESSES"
_HANGUP_TENTHS = 20
_TIMEOUT_SECONDS = 30


def keeps_processes() -> bool:
    return os.getenv(KEEP_VARIABLE, "").strip().lower() in {"1", "true", "yes"}


def _find_them(channel_id: str) -> str:
    """Shell that sets ``$n``, the channel's program, and defines ``find_them``, which prints the
    process ids of the channel; it exits when the channel left nothing."""
    return (
        f"v='{CHANNEL_VARIABLE}={channel_id}.'; "
        "tag() { tr '\\0' '\\n' 2>/dev/null < \"$1/environ\" | grep \"^$v\"; }; "
        'n=; for d in /proc/[0-9]*; do n=$(tag "$d") && break; done; n=${n##*.}; '
        '[ -n "$n" ] || exit 0; '
        # The program ended and another one was given its number.
        'if [ -d "/proc/$n" ] && ! tag "/proc/$n" >/dev/null; then exit 0; fi; '
        "find_them() { all=; for d in /proc/[0-9]*; do "
        'line=$(cat "$d/stat" 2>/dev/null) || continue; set -- ${line##*\\) }; '
        'case $1 in Z*) ;; *) all="$all ${d#/proc/}:$2:$4";; esac; done; '
        "found=' '; more=1; while [ -n \"$more\" ]; do more=; for e in $all; do "
        "p=${e%%:*}; rest=${e#*:}; "
        'case $found in *" $p "*) continue;; esac; '
        'case "$p ${rest#*:}" in "$n "*|*" $n") ;; *) '
        'case $found in *" ${rest%:*} "*) ;; *) continue;; esac;; esac; '
        'found="$found$p "; more=1; done; done; echo $found; }; '
    )


def end_command(channel_id: str) -> str:
    return _find_them(channel_id) + (
        'list=$(find_them); [ -n "$list" ] || exit 0; kill -HUP $list 2>/dev/null; i=0; '
        f"while [ $i -lt {_HANGUP_TENTHS} ]; do alive=; for p in $list; do "
        's=$(cat "/proc/$p/stat" 2>/dev/null) || continue; '
        'case ${s##*\\) } in Z*) ;; *) alive="$alive $p";; esac; done; '
        '[ -n "$alive" ] || break; sleep 0.1; i=$((i+1)); done; '
        "kill -KILL $alive $(find_them) 2>/dev/null; exit 0"
    )


def busy_command(channel_id: str) -> str:
    """Prints the processes of the channel other than its program, and the program itself when it
    works: a loop typed in a shell has moments, or a whole life, without another process. A shell
    waiting at its prompt uses no time and no memory, so its counters stand still."""
    return _find_them(channel_id) + (
        'others() { for p in $(find_them); do [ "$p" = "$n" ] || echo "$p"; done; }; '
        'counters() { cat "/proc/$n/stat" 2>/dev/null; }; '
        "before=$(counters); found=$(others); "
        '[ -n "$found" ] || { sleep 1; found=$(others); '
        '[ "$(counters)" = "$before" ] || found="$found $n"; }; '
        "echo $found; exit 0"
    )


class ChannelProcesses:
    """The processes of one channel, reached with ``run`` (a command in its sandbox)."""

    def __init__(self, run: Runner) -> None:
        self._run = run
        self._id = uuid4().hex

    @property
    def tag_prefix(self) -> str:
        """Shell text to put before the channel's program, which the shell must ``exec``."""
        return f"export {CHANNEL_VARIABLE}={self._id}.$$; "

    async def end(self) -> None:
        if keeps_processes():
            return
        try:
            await self._run(end_command(self._id), _TIMEOUT_SECONDS)
        except Exception as err:  # a sandbox already gone has nothing left to end
            logger.debug("Could not end the processes of a closed channel: %s", err)

    async def busy(self) -> bool:
        """Whether closing the channel now would end more than its program; true when the
        sandbox does not answer, because nothing is ended on a guess."""
        if keeps_processes():
            return False
        try:
            result = await self._run(busy_command(self._id), _TIMEOUT_SECONDS)
        except Exception as err:
            logger.debug("Could not look at the processes of a channel: %s", err)
            return True
        return result.exit_code != 0 or bool(result.stdout.strip())
