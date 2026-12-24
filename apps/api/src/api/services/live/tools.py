"""The caller's side of a live run's turn: the tools it declared, and new credentials for a server
that refused the ones it gave. Both are asked the same way: a stored call, a wake-up, and a wait."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any

from api.services.live.records import CallKind, LiveCall, LiveCallStore, LiveRunStore, new_call
from api.services.live.wake import LiveWake, wake_of
from api.services.mission_records import RUN_ID_KEY
from api.services.run_credentials import RunCredentialStore
from specifications.interfaces.agent import ExternalToolProvider
from specifications.interfaces.automation import LIVE_SOURCE
from specifications.interfaces.live import CALLER_TOOL_PREFIX, CallerTool
from specifications.interfaces.llm import ToolDefinition
from specifications.interfaces.session import SessionRecord, restriction_of

# How long a turn waits for new credentials: a program refreshes a token, no person is asked.
CREDENTIALS_TIMEOUT_SECONDS = 120

Parked = Callable[[], AbstractAsyncContextManager[None]]


def is_live_run(session: SessionRecord) -> bool:
    """Whether the session's current run has a caller connected to it (or coming back)."""
    restriction = restriction_of(session.metadata)
    return (
        restriction is not None
        and restriction.running
        and session.metadata.get("trigger_source") == LIVE_SOURCE
    )


class CallerLink:
    """Asks a live run's caller, whichever replica holds its connection. ``parked`` gives back
    what the turn holds while it waits (``AsyncReActOrchestrator.parked``)."""

    def __init__(
        self, db_mgr: Any, wake: LiveWake, org_id: str, run_id: str, parked: Parked
    ) -> None:
        self._db = db_mgr
        self._calls = LiveCallStore(db_mgr)
        self._wake = wake
        self._org_id = org_id
        self._run_id = run_id
        self._parked = parked

    async def ask(
        self, kind: CallKind, name: str, arguments: dict[str, Any], within: float | None
    ) -> LiveCall | None:
        """The answered call, or ``None`` when it was cancelled or not answered in time."""
        call = new_call(self._org_id, self._run_id, kind, name, arguments)
        async with self._wake.waiting(self._run_id) as waiter:
            await self._calls.add(call)
            await self._wake.changed(self._run_id)
            try:
                async with self._parked(), asyncio.timeout(within):
                    while True:
                        now = await self._calls.get(self._org_id, call.id)
                        if now is None or now.state != "open":
                            return now if now is not None and now.state == "answered" else None
                        await waiter.next()
            except TimeoutError:
                await self._withdraw(call)
                return None
            except asyncio.CancelledError:
                # The turn stops: the caller is told, whatever cancels this task again.
                await asyncio.shield(self._withdraw(call))
                raise

    async def _withdraw(self, call: LiveCall) -> None:
        await self._calls.settle(self._org_id, self._run_id, [call.id], "cancelled")
        await self._wake.changed(self._run_id)

    async def new_credentials(
        self, server_id: str, server: str, refused: dict[str, Any]
    ) -> dict[str, Any] | None:
        """The server's values after it refused ``refused``: the ones the caller sent meanwhile,
        or those it answers with."""
        store = RunCredentialStore(self._db)
        known = (await store.get(self._org_id, self._run_id)).get(server_id)
        if known is not None and known != refused:
            return known
        arguments = {"server": server}
        if await self.ask("credentials", server_id, arguments, CREDENTIALS_TIMEOUT_SECONDS) is None:
            return None
        return (await store.get(self._org_id, self._run_id)).get(server_id)


class CallerToolProvider:
    """``ExternalToolProvider`` over the tools a live run's caller declared."""

    def __init__(self, tools: Sequence[CallerTool], link: CallerLink) -> None:
        self._tools = {f"{CALLER_TOOL_PREFIX}{tool.name}": tool for tool in tools}
        self._link = link

    def definitions(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name=name,
                description=f"[given by the program that started this run] {tool.description}",
                parameters_json_schema=tool.input_schema or {"type": "object", "properties": {}},
            )
            for name, tool in self._tools.items()
        ]

    def owns(self, name: str) -> bool:
        return name in self._tools

    def granted(self, name: str) -> bool:
        return name in self._tools

    def read_only(self, name: str) -> bool:
        return self._tools[name].read_only

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        tool = self._tools[name]
        answer = await self._link.ask("tool", tool.name, arguments, tool.timeout_seconds or None)
        if answer is None:
            return (
                f"Error: '{tool.name}' got no answer from the program that started this run"
                + (f" within {tool.timeout_seconds}s" if tool.timeout_seconds else "")
                + ". It may have run: check before repeating it."
            )
        return f"Error: {answer.output}" if answer.is_error else answer.output or "(no output)"


class CombinedTools:
    """Several providers as the turn's one; the first that owns a name answers for it."""

    def __init__(self, providers: Sequence[ExternalToolProvider]) -> None:
        self._providers = tuple(providers)

    def _of(self, name: str) -> ExternalToolProvider | None:
        return next((p for p in self._providers if p.owns(name)), None)

    def definitions(self) -> list[ToolDefinition]:
        return [d for p in self._providers for d in p.definitions()]

    def owns(self, name: str) -> bool:
        return self._of(name) is not None

    def granted(self, name: str) -> bool:
        provider = self._of(name)
        return provider is not None and provider.granted(name)

    def read_only(self, name: str) -> bool:
        provider = self._of(name)
        return provider is not None and provider.read_only(name)

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        provider = self._of(name)
        if provider is None:
            raise KeyError(name)
        return await provider.call(name, arguments)


def with_caller_tools(
    mcp: ExternalToolProvider | None, caller: CallerToolProvider | None
) -> ExternalToolProvider | None:
    present = [p for p in (caller, mcp) if p is not None]
    return present[0] if len(present) == 1 else CombinedTools(present) if present else None


async def link_of_turn(
    db_mgr: Any, event_bus: Any, session: SessionRecord, parked: Parked
) -> tuple[CallerLink, CallerToolProvider | None] | None:
    """How this turn reaches the caller of the live run it works for, and the tools it declared;
    ``None`` for any other turn."""
    if not is_live_run(session):
        return None
    org_id, run_id = session.tenant_org_id, str(session.metadata.get(RUN_ID_KEY) or "")
    run = await LiveRunStore(db_mgr).get(org_id, run_id)
    if run is None or run.state == "over":
        return None
    # What a turn that died left open has nobody waiting for its answer.
    await LiveCallStore(db_mgr).cancel_open(org_id, run_id)
    link = CallerLink(db_mgr, wake_of(event_bus), org_id, run_id, parked)
    return link, CallerToolProvider(run.tools, link) if run.tools else None


def answer_text(output: Any) -> str:
    """A caller's result as the agent reads it."""
    return output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
