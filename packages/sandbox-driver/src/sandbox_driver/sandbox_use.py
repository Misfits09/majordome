"""What runs in a sandbox right now, asked of the sandbox itself.

A process of the API knows the commands and terminals it opened, not those of another replica, nor
what an earlier process left. Before a sandbox is paused or replaced, its process table is what
tells whether that would interrupt something.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sandbox_driver.channel_processes import CHANNEL_VARIABLE
from sandbox_driver.file_io import Runner

logger = logging.getLogger(__name__)

PROBE_TIMEOUT_SECONDS = 20
# A terminal someone types in, or that prints, has a person before it.
TERMINAL_RECENT_SECONDS = 300
# The kernel keeps a terminal's times to the nearest eight seconds.
PROMPT_RECENT_SECONDS = 60

# One line per process that is not the sandbox's own: ``command`` (one the platform runs, by the
# marker on its wrapper), ``attached`` (typed in a terminal still connected), ``process`` (anything
# else), and ``terminal N``, N seconds after its last input or output. This very script
# is left out (BusyBox's ``timeout`` puts a part of it in a session of its own), zombies too. A shell that works without another process (a loop) is told from
# one at its prompt by its processor time.
_SCRIPT = r"""
stat_of() { IFS= read -r line 2>/dev/null </proc/$1/stat || return 1
  line=${line##*\) }; set -f; set -- $line; set +f; state=$1; sid=$4; tty=$5; used=${12}.${13}; }
attached() { tr '\0' '\n' 2>/dev/null </proc/$1/environ | grep -q "^@CHANNEL@=.*\.$1\$"; }
: majordome-probe; stat_of $$; own=$sid; shells=
for entry in /proc/[0-9]*; do
  pid=${entry#/proc/}; [ "$pid" = 1 ] && continue
  stat_of $pid || continue
  [ "$state" = Z ] || [ "$sid" = "$own" ] && continue
  args=$(tr '\0' ' ' 2>/dev/null <$entry/cmdline)
  case $args in ''|'tail -f /dev/null '|'/pause '*|*majordome-probe*) continue;;
    *mjd:*) echo command; continue;; esac
  if [ "$tty" = 0 ]; then echo process
  elif [ "$sid" = "$pid" ]; then shells="$shells $pid:$used"
  elif attached $sid; then echo attached
  else echo process; fi
done
[ -z "$shells" ] || sleep 1
now=$(date +%s)
for shell in $shells; do
  pid=${shell%%:*}; stat_of $pid || continue
  [ "$used" = "${shell#*:}" ] || echo attached
  last=$(stat -L -c '%X %Y' /proc/$pid/fd/0 2>/dev/null) || continue
  read=${last% *}; [ $read -gt ${last#* } ] || read=${last#* }
  echo terminal $((now - read))
done
exit 0
""".replace("@CHANNEL@", CHANNEL_VARIABLE)


@dataclass(frozen=True)
class SandboxUse:
    commands: bool = False
    processes: bool = False
    # Seconds since the terminal used last had input or output.
    terminal_idle: float | None = None

    @property
    def is_attended(self) -> bool:
        """A command runs or a person is at work: not a sandbox to put to sleep."""
        idle = self.terminal_idle
        return self.commands or (idle is not None and idle < TERMINAL_RECENT_SECONDS)

    @property
    def would_lose_work(self) -> bool:
        """Something runs that ends with the sandbox, a server left in the background included."""
        idle = self.terminal_idle
        typing = idle is not None and idle < PROMPT_RECENT_SECONDS
        return self.commands or self.processes or typing


def parse_use(output: str) -> SandboxUse:
    lines = [line.split() for line in output.splitlines() if line.strip()]
    kinds = {line[0] for line in lines}
    idle = [float(line[1]) for line in lines if line[0] == "terminal" and len(line) == 2]
    return SandboxUse(
        commands=bool({"command", "attached"} & kinds),
        processes="process" in kinds,
        terminal_idle=min(idle, default=None),
    )


async def sandbox_use(run: Runner) -> SandboxUse | None:
    """What runs in the sandbox ``run`` reaches; ``None`` when it does not say."""
    try:
        result = await run(_SCRIPT, PROBE_TIMEOUT_SECONDS)
    except Exception as err:
        logger.debug("Could not look at what runs in a sandbox: %s", err)
        return None
    return parse_use(result.stdout) if result.exit_code == 0 else None
