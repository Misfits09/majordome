"""Ending a command whose caller stopped waiting for it (Stop, or a tool's time budget).

Neither Docker nor Kubernetes ends an exec when its stream is closed, so the process is found
inside the sandbox by the marker its wrapper carries on its command line
(``utils.wrap_with_deadline``). The exec's wrapper leads a session of its own: everything in it
belongs to that command, the groups a nested ``timeout`` makes included. What an earlier command
left running, a background process, a terminal and anything started with ``setsid`` are in other
sessions and are left alone.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

logger = logging.getLogger(__name__)

KILL_TIMEOUT_SECONDS = 15.0

# Looks twice: a command cancelled as it started may not be listed yet. The marker is assembled
# in the script so that the script never matches itself.
_SCRIPT = r"""
needle='mjd:'; needle="$needle@MARKER@:"
stat_of() { IFS= read -r line 2>/dev/null </proc/$1/stat || return 1
  line=${line##*\) }; set -f; set -- $line; set +f; ppid=$2; sid=$4; }
stat_of $$; own=$sid
for look in 1 2; do
  leaders=; others=
  for found in $(grep -alF -- "$needle" /proc/[0-9]*/cmdline 2>/dev/null); do
    pid=${found#/proc/}; pid=${pid%/cmdline}
    stat_of $pid && [ "$sid" != "$own" ] || continue
    if [ "$sid" = "$pid" ] && [ $pid -gt 1 ]; then leaders="$leaders $pid"
    else others="$others $pid"; fi
  done
  [ -n "$leaders$others" ] && break
  sleep 0.2
done
for pass in 1 2 3; do
  members=; family=" $others "
  for entry in /proc/[0-9]*; do
    pid=${entry#/proc/}; stat_of $pid || continue
    case " $leaders " in *" $sid "*) members="$members $pid"; continue;; esac
    case "$family" in *" $ppid "*) family="$family$pid ";; esac
  done
  [ -n "$others" ] && members="$members $family"
  [ -z "${members# }" ] && break
  kill -STOP $members 2>/dev/null; kill -KILL $members 2>/dev/null
done
exit 0
"""


def kill_command_script(marker: str) -> str:
    """A POSIX ``sh`` script ending every process of the command whose wrapper has ``marker``."""
    return _SCRIPT.replace("@MARKER@", marker)


async def finish_kill(kill: Coroutine[Any, Any, object]) -> None:
    """Run ``kill`` to its end, bounded, though the caller is being cancelled.

    A second Stop, or a shutdown, must not leave the command running; a kill that fails is
    logged, never raised over the cancellation or the timeout that asked for it.
    """
    task = asyncio.ensure_future(asyncio.wait_for(kill, KILL_TIMEOUT_SECONDS))
    while not task.done():
        try:
            await asyncio.wait([task])
        except asyncio.CancelledError:
            continue
    if not task.cancelled() and (err := task.exception()) is not None:
        logger.warning("Could not end the command left in the sandbox: %r", err)
