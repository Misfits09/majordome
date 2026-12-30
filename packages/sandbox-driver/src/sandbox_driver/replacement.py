"""When a running sandbox is no longer what its session asks for.

It has to be made again, which ends everything that runs in it. So a sandbox in use is kept until
nothing runs in it any more: stricter network rules are put in force at once in the running one,
and the agent is told what is waiting and why. A coding CLI cannot begin in a sandbox made without
the harness tools: its turn is refused for as long, never at the cost of what runs there.
"""

from __future__ import annotations

from collections.abc import Iterable

from sandbox_driver.exceptions import SandboxError
from sandbox_driver.file_io import Runner
from sandbox_driver.sandbox_use import sandbox_use

NETWORK = "network"
SPECIFICATION = "specification"
# It was made without the harness tools a coding CLI needs. Other tools than now are a
# ``SPECIFICATION`` change: the CLI they hold still works.
TOOLS = "tools"

_SPECIFICATION_NOTICE = (
    "[majordome] This session now asks for another sandbox (image, limits or type). It replaces "
    "this one, /workspace kept, at the first turn that finds nothing running here: stop your "
    "background processes when you no longer need them."
)
_NETWORK_NOTICE = (
    "[majordome] The network rules of this sandbox changed. Until it is replaced, /workspace kept, "
    "new hosts are not reachable and the network may be closed. That waits for what still runs "
    "here: stop your background processes, then run a command."
)

_TOOLS_REFUSAL = (
    "A coding CLI agent needs its tools in the sandbox, and this one was started without them. It "
    "is not replaced while something runs in it: stop what runs there (in the terminal, or by "
    "asking the built-in agent), then send your message again."
)


async def is_in_use(run: Runner) -> bool:
    """Whether replacing the sandbox would end something. One that does not answer may be too busy
    to: it is not replaced on a guess."""
    use = await sandbox_use(run)
    return use is None or use.would_lose_work


def refuse_without_tools(changed: Iterable[str]) -> None:
    """For a sandbox that is kept, once its network rules were seen to."""
    if TOOLS in changed:
        raise SandboxError(_TOOLS_REFUSAL)


class PendingReplacements:
    """The sandboxes kept although their session asks for something else, and what the agents
    working in them have not been told yet."""

    def __init__(self) -> None:
        self._waiting: dict[str, tuple[str, frozenset[str]]] = {}
        self._notices: dict[str, str] = {}

    def postpone(self, session_id: str, wanted: str, changes: Iterable[str]) -> None:
        """``wanted`` identifies what the session asks for: the agent is told once of each."""
        waiting = frozenset(changes)
        told, _ = self._waiting.get(session_id, ("", None))
        if told != wanted and waiting:
            self._notices[session_id] = (
                _NETWORK_NOTICE if NETWORK in waiting else _SPECIFICATION_NOTICE
            )
        self._waiting[session_id] = (wanted, waiting)

    def is_waiting_for(self, session_id: str, wanted: str) -> bool:
        return self._waiting.get(session_id, ("", None))[0] == wanted

    def settle(self, session_id: str) -> None:
        self._waiting.pop(session_id, None)
        self._notices.pop(session_id, None)

    def changes(self, session_id: str) -> frozenset[str]:
        return self._waiting.get(session_id, ("", frozenset()))[1]

    def take_notice(self, session_id: str) -> str | None:
        return self._notices.pop(session_id, None)
