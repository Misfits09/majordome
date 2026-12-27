"""A person's files stay on their message while the turn runs, and leave the conversation with it.

Their bytes never reach the stored log nor the cached system prompt; later turns have their paths.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.tools.registry import ToolRegistry
from llm_gateway.gateway import LiteLLMGateway
from llm_gateway.tokens import text_tokens
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.agent import GenerationParams, SystemPrompt, TurnPolicy
from specifications.interfaces.llm import (
    AttachmentRef,
    LLMGatewayProtocol,
    ModelRequest,
    StreamChunk,
)
from specifications.interfaces.sandbox import ExecResult
from tests.turn_harness import ScriptedModel


class RecordingGateway(LLMGatewayProtocol):
    """Gateway that records every request and always answers with a short final text."""

    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []

    async def chat_stream(self, request: ModelRequest) -> AsyncIterator[StreamChunk]:
        self.requests.append(request)
        yield StreamChunk(text_delta="done")
        yield StreamChunk(
            is_finished=True,
            finish_reason="stop",
            token_usage={"prompt_tokens": 1, "completion_tokens": 1},
        )

    async def check_budget(self, tenant_org_id: str, tenant_user_id: str) -> bool:
        return True

    async def record_usage(
        self,
        tenant_org_id: str,
        tenant_user_id: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
    ) -> None:
        return None


def _attachment() -> AttachmentRef:
    return AttachmentRef(
        name="server.log",
        mime="text/plain",
        sha256="b" * 64,
        size=11,
        workspace_path=f"/workspace/.attachments/{'b' * 64}/server.log",
        is_image=False,
        text="ERROR boom",
    )


def _orchestrator(gateway: LLMGatewayProtocol, session_id: str) -> AsyncReActOrchestrator:
    registry = ToolRegistry(driver=FakeSandboxDriver(), session_id=session_id)
    return AsyncReActOrchestrator(gateway=gateway, registry=registry)


async def _drain(
    orchestrator: AsyncReActOrchestrator,
    session_id: str,
    prompt: str,
    *,
    attachments: list[AttachmentRef] | None = None,
    system_prompt_parts: SystemPrompt | None = None,
) -> None:
    async for _ in orchestrator.process_user_turn(
        session_id, prompt, attachments=attachments, system_prompt_parts=system_prompt_parts
    ):
        pass


async def test_files_stay_with_their_message_for_the_turn_and_are_named_for_later_ones() -> None:
    """A page is written from its mockup at the last step, not from the memory of the first."""
    mockup = AttachmentRef(
        name="mock.png",
        mime="image/png",
        sha256="a" * 64,
        size=3,
        workspace_path="/workspace/.attachments/a/mock.png",
        is_image=True,
        data=b"png",
    )
    model = ScriptedModel(
        steps=[("call", "list_dir", {"path": "."}), ("call", "list_dir", {"path": "."})],
        final_text="Built.",
    )
    orchestrator = _orchestrator(model, "sess_attach")

    await _drain(orchestrator, "sess_attach", "Build it", attachments=[mockup, _attachment()])

    assert len(model.requests) == 3
    for request in model.requests:
        (opening,) = [m for m in request.messages if m.content == "Build it"]
        assert opening.attachments == [mockup, _attachment()]
        said = "\n".join(m.content or "" for m in request.messages)
        assert "path: /workspace/.attachments/a/mock.png" in said
        assert f"path: {_attachment().workspace_path}" in said
    # Once the turn ends the bytes go, and what is left says where to look again.
    await _drain(orchestrator, "sess_attach", "Now the footer")
    later = model.requests[-1].messages
    assert all(message.attachments is None for message in later)
    assert any("path: /workspace/.attachments/a/mock.png" in (m.content or "") for m in later)


@pytest.mark.asyncio
async def test_cached_prefix_is_byte_identical_across_turns_with_attachments() -> None:
    """Invariant 1: the cacheable stable prefix never absorbs per-turn attachment bytes."""
    gateway = RecordingGateway()
    orchestrator = _orchestrator(gateway, "sess_attach_cache")
    parts = SystemPrompt(stable="STABLE PREFIX", dynamic="volatile suffix")

    await _drain(
        orchestrator,
        "sess_attach_cache",
        "first",
        attachments=[_attachment()],
        system_prompt_parts=parts,
    )
    await _drain(
        orchestrator,
        "sess_attach_cache",
        "second",
        attachments=[_attachment()],
        system_prompt_parts=parts,
    )

    first_prefix = gateway.requests[0].messages[0]
    second_prefix = gateway.requests[1].messages[0]
    assert first_prefix.cacheable is True
    assert first_prefix.content == second_prefix.content
    # No attachment ever leaks into the stable prefix.
    assert first_prefix.attachments is None
    assert second_prefix.attachments is None


def _log(name: str) -> AttachmentRef:
    text = "\n".join(f"12:00:{n % 60:02d} {name} INFO request {n} served" for n in range(1_700))
    return dataclasses.replace(
        _attachment(), name=name, text=text, workspace_path=f"/workspace/.attachments/c/{name}"
    )


class _LongOutputs(FakeSandboxDriver):
    async def exec_command(self, session_id: str, command: str, *args: Any, **kwargs: Any) -> Any:
        return ExecResult(0, f"{command}: " + "compiled a module; " * 280, "", 1)


async def test_attached_logs_count_in_every_request_and_leave_room_for_a_long_turn() -> None:
    """What a provider with this window receives, as the gateway writes it."""
    window = 100_000
    logs = [_log(name) for name in ("api.log", "web.log", "db.log")]
    model = ScriptedModel(
        steps=[("call", "bash_exec", {"command": f"make {n}"}) for n in range(40)],
        final_text="Found it.",
    )
    registry = ToolRegistry(driver=_LongOutputs(), session_id="sess_logs")
    orchestrator = AsyncReActOrchestrator(gateway=model, registry=registry)
    policy = TurnPolicy(generation=GenerationParams(context_windows=(("*", window),)))

    events = orchestrator.process_user_turn(
        "sess_logs", "Which one fails first?", attachments=logs, policy=policy
    )
    compactions = [e async for e in events if e.event_type == "context_compacted"]

    sent = []
    for request in model.requests:
        wire = LiteLLMGateway()._completion_kwargs("openai/gpt-4o", request)
        text = json.dumps([wire["messages"], wire.get("tools")])
        sent.append((text, text_tokens("openai/gpt-4o", text)))
    assert max(size for _, size in sent) < window
    assert compactions and len(model.requests) > 40
    first, last = sent[0][0], sent[-1][0]
    assert all(f"{log.name} INFO request 800 served" in first for log in logs), "whole at first"
    assert all(log.workspace_path in last for log in logs), "then where to read them"
    assert sent[-1][1] < window * 0.7, "the compaction made room"
