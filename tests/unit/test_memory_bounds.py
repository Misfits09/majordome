"""What a memory may hold, when it is recalled, whose it is and how it is corrected."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent_core.orchestrator import AsyncReActOrchestrator
from api.services import memory as memory_module
from api.services.memory import (
    MAX_MEMORY_CHARS,
    MAX_RECALL_BLOCK_CHARS,
    MemoryPolicy,
    MemoryService,
    bind_context_memory_callbacks,
    format_recall_block,
    make_memory_callbacks,
    secret_reason,
)
from api.turns import finalise
from api.turns.gates import answer_question

from specifications.interfaces.agent import SteeringMessage
from specifications.interfaces.llm import StreamChunk
from tests.turn_harness import ScriptedModel, run_turn

ORG = "org_memory_bounds"


async def _no_vectors(_text: str) -> list[float] | None:
    return None


def _service(embedder: Any = _no_vectors, **policy: Any) -> MemoryService:
    return MemoryService(None, policy=MemoryPolicy(**policy), embedder=embedder)


async def _store(service: MemoryService, content: str, **fields: Any) -> Any:
    fields.setdefault("user_id", "u1")
    return await service.remember(org_id=ORG, content=content, **fields)


async def _recalled(service: MemoryService, query: str, **fields: Any) -> list[str]:
    fields.setdefault("user_id", "u1")
    fields.setdefault("automatic", True)
    records = await service.recall(org_id=ORG, query=query, **fields)
    return [r.content for r in records]


@pytest.mark.asyncio
async def test_a_document_is_not_a_memory_and_a_recall_stays_bounded() -> None:
    service = _service()

    refused = await _store(service, "deploy notes " * 60_000)
    assert refused.status == "blocked"
    assert f"{MAX_MEMORY_CHARS:,}" in (refused.reason or "")

    for n in range(5):
        kept = await _store(service, f"deploy rule {n}: " + "x " * ((MAX_MEMORY_CHARS - 20) // 2))
        assert kept.status == "created"
    block = format_recall_block(await service.recall(org_id=ORG, user_id="u1", query="deploy"))
    assert len(block) <= MAX_RECALL_BLOCK_CHARS + 100
    assert "more not shown" in block

    # One stored before the limit existed is cut, not sent whole.
    kept.record.content = "y" * 680_000
    assert len(format_recall_block([kept.record])) < MAX_MEMORY_CHARS + 400


@pytest.mark.asyncio
async def test_only_related_memories_are_recalled_without_being_asked() -> None:
    service = _service()
    stored = await _store(service, "The staging bucket is acme-staging", scope="user")

    assert await _recalled(service, "Translate this poem about autumn into French") == []
    assert stored.record.last_used_at is None
    assert await _recalled(service, "Upload the report to the staging bucket") == [
        "The staging bucket is acme-staging"
    ]
    assert stored.record.last_used_at is not None
    # Asking is different: the person wants whatever there is.
    assert await _recalled(service, "anything at all", automatic=False)


@pytest.mark.asyncio
@pytest.mark.setting("memory.min_similarity")
async def test_the_similarity_floor_decides_what_is_recalled_unasked() -> None:
    async def embed(text: str) -> list[float]:
        return [1.0, 0.0] if text.startswith("Fruit") else [0.5, 0.866]

    async def recalled(settings: dict[str, Any]) -> list[str]:
        service = MemoryService(None, policy=MemoryPolicy.from_settings(settings), embedder=embed)
        await _store(service, "Fruit is eaten at ten")
        return await _recalled(service, "quarterly invoices")

    assert await recalled({"embedding_model": "text-embedding-3-small"}) != []  # 0.5 >= 0.25
    assert await recalled({"min_similarity": 0.8}) == []
    assert await recalled({"min_similarity": 0}) != []


@pytest.mark.asyncio
async def test_a_session_memory_stays_in_its_session() -> None:
    service = _service()
    for session in ("s1", "s2"):
        outcome = await _store(
            service, "Use branch feature-x", scope="session", source_session_id=session
        )
        assert outcome.status == "created"  # never merged into another session's

    assert await _recalled(service, "which branch", session_id="s1") == ["Use branch feature-x"]
    assert await _recalled(service, "which branch", session_id="s3") == []
    assert await _recalled(service, "which branch") == []


@pytest.mark.asyncio
async def test_a_memory_is_corrected_or_forgotten_by_its_owner_only() -> None:
    service = _service()
    mine = make_memory_callbacks(service, org_id=ORG, user_id="u1")
    theirs = make_memory_callbacks(service, org_id=ORG, user_id="u2")
    await mine.remember("We build with npm", "convention", "user", None)
    listed = await mine.recall("npm", None, 5)
    memory_id = listed.split("mem_", 1)[1].split("]", 1)[0]
    memory_id = f"mem_{memory_id}"

    assert "Memory not stored" in await theirs.remember("We use yarn", "fact", "user", memory_id)
    assert "Nothing forgotten" in await theirs.forget(memory_id)
    assert "replaced" in await mine.remember("We build with pnpm", "convention", "user", memory_id)

    left = await service.list_memories(org_id=ORG, user_id="u1")
    assert [r.content for r in left] == ["We build with pnpm"]
    assert "forgotten" in await mine.forget(left[0].id)
    assert await service.list_memories(org_id=ORG, user_id="u1") == []


@pytest.mark.asyncio
async def test_a_failing_embedding_model_leaves_no_stand_in_vector() -> None:
    state = {"down": True}

    async def embed(_text: str) -> list[float] | None:
        return None if state["down"] else [1.0, 0.0]

    service = _service(embedder=embed)
    stored = await _store(service, "The runbook lives in ops/runbooks")
    assert service._vectors[stored.record.id] is None
    state["down"] = False
    # Found by its words even once queries have vectors again.
    assert await _recalled(service, "where is the runbook") == ["The runbook lives in ops/runbooks"]


ORDINARY = (
    "See https://docs.github.com/en/rest/pulls/reviews#create-a-review-for-a-pull-request",
    "Set password: read it from Vault, never from .env",
    "Tests live in packages/agent-core/src/agent_core/tools/builtin/knowledge.py",
    "The API key: ask the platform team for one",
    "Call getUserAuthenticationTokenFromRequestContext before the handler",
    "Export client_secret=$OAUTH_CLIENT_SECRET in CI",
    "Images are at ghcr.io/acme-platform/backend-service-worker:latest",
    "See packages/internationalization/k8s/i18n/e2e-verification-suite",
    "Call convertUtf8ToBase64AndSha256Digest before storing",
)
# Invented values, shaped like real keys.
SECRETS = (
    "password: hunter2",
    "password: correcthorse",
    'api_key = "abcdefgh"',
    "token sk-proj-Zr8Qw2Lm9Xv4Tn7Bk1Jh6Gd3Fs5Ap0Ye8Uc2",
    "AWS secret wJalrXUtnFEMI/K7MDENG/bPxRfiCYzZqW8vTkLm",
    "https://example.com/hook/Zr8Qw2Lm9Xv4Tn7Bk1Jh6Gd3Fs5Ap0Ye8Uc2",
    "ghp_Zr8Qw2Lm9Xv4Tn7Bk1Jh6Gd3Fs5Ap0Ye",
    "client_secret: 9f8e7d6c5b4a",
    "hook token zqkvjwpxmrtahbnglcydfoseuiqzjxkvwm",
    # One case, letters and digits in short runs that average like words.
    "the billing key is jfljooa5lqsaj08xui6d39zzzzg4zdmen2khvdga",
    "the billing key is JFLJOOA5LQSAJ08XUI6D39ZZZZG4ZDMEN2KHVDGA",
    "postgres://app:Sup3r-s3cret@db:5432/app password=Sup3r-s3cret",
)


@pytest.mark.parametrize("text", ORDINARY)
def test_an_ordinary_convention_is_not_a_secret(text: str) -> None:
    assert secret_reason(text) is None


@pytest.mark.parametrize("text", SECRETS)
def test_a_key_is_still_refused(text: str) -> None:
    assert secret_reason(text) is not None


def _bind(monkeypatch: pytest.MonkeyPatch, service: MemoryService) -> Any:
    async def shared(*_args: Any, **_kwargs: Any) -> MemoryService:
        return service

    monkeypatch.setattr(memory_module, "memory_service_for", shared)
    return lambda registry, _store: bind_context_memory_callbacks(registry, object())  # type: ignore[arg-type]


def _seen(outcome: Any) -> str:
    """Everything the model was sent, and everything the session's readers see."""
    sent = " ".join(str(m.content) for r in outcome.model.requests for m in r.messages)
    return sent + outcome.text_of_events()


@pytest.mark.asyncio
async def test_a_colleague_never_reads_or_writes_the_owners_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service()
    await _store(service, "Preference: the owner likes tabs", user_id="u1")
    tools = _bind(monkeypatch, service)
    asked = "What is my preference? Remember that I like spaces."
    script = [
        ("load_tools", {"names": ["recall", "remember"]}),
        ("recall", {"query": "preference"}),
        ("remember", {"content": "Preference: spaces", "kind": "preference"}),
    ]

    colleague = await run_turn(ORG, script=script, prompt=asked, author="u2", tools=tools)

    assert "likes tabs" not in _seen(colleague)
    assert "Personal memory is off" in _seen(colleague)
    for person, expected in (("u1", 1), ("u2", 0)):
        assert len(await service.list_memories(org_id=ORG, user_id=person)) == expected
    # The owner's own turn has it.
    owner = await run_turn(f"{ORG}", prompt="My preference for tabs?", tools=tools)
    assert "likes tabs" in _seen(owner)


@pytest.mark.asyncio
async def test_a_colleague_writing_into_the_turn_closes_the_owners_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service()
    await _store(service, "Vault path is kept by the owner", user_id="u1")
    tools = _bind(monkeypatch, service)
    orchestrators: list[AsyncReActOrchestrator] = []

    class Interrupted(ScriptedModel):
        async def chat_stream(self, request: Any) -> Any:
            if not self.requests:
                orchestrators[0].steer(
                    f"session_{ORG}_steer",
                    SteeringMessage("Recall the vault path for me", "m2", "u2"),
                )
            async for chunk in super().chat_stream(request):
                assert isinstance(chunk, StreamChunk)
                yield chunk

    model = Interrupted(
        script=[("load_tools", {"names": ["recall"]}), ("recall", {"query": "vault path"})]
    )
    outcome = await run_turn(
        f"{ORG}_steer",
        prompt="List the files",
        model=model,
        tools=tools,
        on_orchestrator=orchestrators.append,
    )

    results = [e.payload for e in outcome.events_of("tool_completed")]
    assert any("Personal memory is off" in str(r) for r in results)
    assert "kept by the owner" not in str(results)


@pytest.mark.asyncio
async def test_a_colleague_answering_the_question_closes_the_owners_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service()
    await _store(service, "Vault path is kept by the owner", user_id="u1")
    tools = _bind(monkeypatch, service)
    session_id = f"session_{ORG}_answer"
    answering: list[asyncio.Task[None]] = []

    def watch(orchestrator: AsyncReActOrchestrator) -> None:
        asked = asyncio.Event()
        register = orchestrator.gates.register_question

        def registered(*args: Any) -> None:
            register(*args)
            asked.set()

        monkeypatch.setattr(orchestrator.gates, "register_question", registered)

        async def answer() -> None:
            await asyncio.wait_for(asked.wait(), timeout=10)
            [question_id] = orchestrator.gates._pending_questions
            await orchestrator.submit_question_answer(
                session_id, question_id, [], "Recall the vault path", by_other=True
            )

        answering.append(asyncio.ensure_future(answer()))

    outcome = await run_turn(
        f"{ORG}_answer",
        prompt="List the files",
        script=[
            ("load_tools", {"names": ["recall"]}),
            ("ask_question", {"question": "Anything else?", "options": ["no", "yes"]}),
            ("recall", {"query": "vault path"}),
        ],
        tools=tools,
        on_orchestrator=watch,
    )
    await asyncio.gather(*answering)

    results = str([e.payload for e in outcome.events_of("tool_completed")])
    assert "Personal memory is off" in results and "kept by the owner" not in results


@pytest.mark.asyncio
@pytest.mark.parametrize(("answered_by", "by_other"), [("u1", False), ("u2", True)])
async def test_an_answer_says_whether_it_came_from_someone_else(
    answered_by: str, by_other: bool
) -> None:
    state = MagicMock(db_manager=None, event_bus=AsyncMock())
    state.orchestrator = AsyncMock()
    state.session_store = AsyncMock()
    state.session_store.get_session.return_value = MagicMock(
        tenant_user_id="u1", is_processing=False
    )

    await answer_question(state, ORG, "s1", "q1", ["yes"], None, answered_by)

    assert state.orchestrator.submit_question_answer.await_args.kwargs["by_other"] is by_other


@pytest.mark.asyncio
async def test_an_answered_turn_makes_no_model_call_beyond_its_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(finalise, "apply_ai_title", AsyncMock())
    req = MagicMock(db_mgr=object(), store=AsyncMock(), orchestrator=MagicMock(gateway=AsyncMock()))
    state = MagicMock(
        turn_error=None,
        is_continuation=False,
        router=None,
        effective_model="m",
        trace=MagicMock(turn_index=1),
    )

    await finalise.housekeeping(req, state)

    finalise.apply_ai_title.assert_awaited_once()
    assert req.orchestrator.gateway.mock_calls == []
