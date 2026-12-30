"""Model calls made between or beside turns (a manual compaction, a Slack classifier, a harness
CLI, embeddings) obey the organization's model rules and are billed like a turn's."""

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import litellm
import pytest
from api.main import app
from api.services import slack_routing
from api.services.embeddings import EmbeddingError, organization_scope
from api.services.harness import admission
from api.services.knowledge import compute_embedding
from api.services.settings import save_org_config
from api.services.systemone import SystemOneChoiceResult
from api.services.usage import UsageLedger
from fastapi.testclient import TestClient
from llm_gateway.gateway import LiteLLMGateway
from llm_gateway.model_policy import model_refusal

from specifications.interfaces.events import EventType
from specifications.interfaces.harness import HarnessSpec, HarnessUnavailableError
from specifications.interfaces.llm import ChatMessage, ModelRules, ModelScope, UsageEvent
from specifications.interfaces.session import SessionRecord


@pytest.fixture
def ledger(monkeypatch: pytest.MonkeyPatch) -> list[UsageEvent]:
    """The calls the usage ledger books, in memory or on PostgreSQL. They go through the real
    gateway (CI asks for the stub), whose provider the tests replace."""
    monkeypatch.delenv("MAJORDOME_MODEL_STUB", raising=False)
    booked: list[UsageEvent] = []
    record = UsageLedger.record

    async def recording(self: UsageLedger, event: UsageEvent) -> None:
        await record(self, event)
        booked.append(event)

    monkeypatch.setattr(UsageLedger, "record", recording)
    return booked


class Rules:
    def __init__(self, rules: ModelRules) -> None:
        self.rules = rules

    async def resolve(self, scope: ModelScope) -> ModelRules:
        return self.rules


def fake_completions(sent: list[dict[str, Any]], answer: str) -> Any:
    async def acompletion(**kwargs: Any) -> Any:
        sent.append(kwargs)

        async def stream() -> Any:
            delta = SimpleNamespace(content=answer)
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=delta, finish_reason="stop")], usage=None
            )

        return stream()

    return acompletion


def test_a_manual_compaction_obeys_the_data_rules(
    monkeypatch: pytest.MonkeyPatch, ledger: list[UsageEvent]
) -> None:
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(litellm, "acompletion", fake_completions(sent, "## Goal\nShip it."))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-invented")
    with TestClient(app) as client:
        models = "/v1/admin/settings/models"
        client.put(
            models,
            json={
                "config": {
                    "zero_retention": True,
                    "provider_allowlist": ["openrouter"],
                    "default_model": "openrouter/anthropic/claude-sonnet-5.5",
                },
                "locked_keys": [],
            },
        )
        try:
            session_id = client.post("/v1/sessions", json={"title": "t"}).json()["session_id"]
            history = [
                ChatMessage(role=role, content=f"message {n} " * 200)
                for n in range(8)
                for role in ("user", "assistant")
            ]

            org = client.get(f"/v1/sessions/{session_id}").json()["tenant_org_id"]

            async def seed() -> None:
                conversation = await app.state.orchestrator.conversations.of(session_id, org)
                for message in history:
                    conversation.append(message)

            client.portal.call(seed)  # type: ignore[union-attr]
            compacted = client.post(f"/v1/sessions/{session_id}/compact")
            assert compacted.status_code == 200, compacted.text
            assert sent, compacted.json()
            for kwargs in sent:
                assert kwargs["model"].startswith("openrouter/")
                assert kwargs["extra_body"]["provider"]["zdr"] is True
            booked = [e for e in ledger if e.session_id == session_id]
            assert booked and {e.call_role for e in booked} == {"compaction"}

            client.put(
                models,
                json={
                    "config": {"provider_allowlist": ["anthropic"], "zero_retention": True},
                    "locked_keys": [],
                },
            )
            sent.clear()
            refused = client.post(f"/v1/sessions/{session_id}/compact")
            assert refused.status_code == 422 and not sent, refused.text

            client.put(models, json={"config": {}, "locked_keys": []})

            async def lose_the_agent() -> None:
                await app.state.session_store.mutate_session(
                    session_id, org, lambda r: r.metadata.update(agent_id="deleted-agent")
                )

            client.portal.call(lose_the_agent)  # type: ignore[union-attr]
            lost = client.post(f"/v1/sessions/{session_id}/compact")
            assert lost.status_code == 403 and "deleted-agent" in lost.text, lost.text
            assert not sent
        finally:
            client.put(models, json={"config": {}, "locked_keys": []})


def test_an_exact_model_in_the_allowlist_allows_that_model_only() -> None:
    rules = ModelRules(provider_allowlist=("openrouter/deepseek/deepseek-v4-pro",))
    assert model_refusal("openrouter/deepseek/deepseek-v4-pro", rules) is None
    assert model_refusal("openrouter/deepseek/deepseek-v4-pro-max", rules)


@pytest.mark.parametrize(
    "rules",
    [
        {"zero_retention": True},
        {"region": "europe-west1"},
        {"provider_allowlist": ["anthropic"]},
    ],
    ids=["zero_retention", "region", "allowlist"],
)
async def test_a_harness_turn_never_starts_against_the_data_rules(rules: dict[str, Any]) -> None:
    org = f"harness_rules_{next(iter(rules))}"
    await save_org_config(None, org, "models", rules, [])
    spec = HarnessSpec(kind="codex", auth="api_key")
    session = SessionRecord(session_id="s", tenant_org_id=org, tenant_user_id="u", title="t")
    with pytest.raises(HarnessUnavailableError, match="cannot run") as refused:
        await admission.check(None, session, "u", spec)
    assert refused.value.error_kind == "model_not_allowed"
    # The agent that may fall back runs the platform's own loop instead, under the same rules.
    assert await admission.admit(None, session, "u", replace(spec, fallback="native")) is None


async def test_system_one_is_not_called_around_the_data_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: list[str] = []

    async def direct(**kwargs: Any) -> Any:
        called.append(kwargs["model"])
        return SystemOneChoiceResult(choice="a", confidence=1.0, input_tokens=1_000_000)

    monkeypatch.setattr(slack_routing, "call_systemone_choice", direct)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-invented")
    gateway = LiteLLMGateway()
    ledger: list[UsageEvent] = []

    async def record(event: UsageEvent) -> None:
        ledger.append(event)

    gateway.usage_sink = SimpleNamespace(record=record)
    question = slack_routing._Question("route", "Choose.", {"a": "A"})
    args = (gateway, ModelScope(org_id="o", user_id="u"), question, "typesafe/jev-latest", "hi", "")
    gateway.rules_resolver = Rules(ModelRules(zero_retention=True))
    assert await slack_routing._try_systemone(*args) is None and not called
    gateway.rules_resolver = Rules(ModelRules())
    assert await slack_routing._try_systemone(*args) is not None
    assert ledger[0].cost_usd == pytest.approx(0.042)


def test_documents_are_embedded_under_the_rules_and_a_failure_is_shown(
    monkeypatch: pytest.MonkeyPatch, ledger: list[UsageEvent]
) -> None:
    sent: list[dict[str, Any]] = []
    broken = True

    async def aembedding(**kwargs: Any) -> Any:
        sent.append(kwargs)
        if broken:
            raise RuntimeError("401 the key expired")
        data = [{"embedding": [0.5] * 1536} for _ in kwargs["input"]]
        return SimpleNamespace(data=data, usage={"prompt_tokens": 900_000, "total_tokens": 900_000})

    monkeypatch.setattr(litellm, "aembedding", aembedding)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-invented")
    org_models = "/v1/admin/settings/models"
    with TestClient(app) as client:
        client.put(org_models, json={"config": {}, "locked_keys": []})

        try:
            org = client.post("/v1/sessions", json={"title": "t"}).json()["tenant_org_id"]

            async def embed_as(rules: dict[str, Any]) -> list[float]:
                await save_org_config(app.state.db_manager, org, "models", rules, [])
                with organization_scope(org):
                    return await compute_embedding("text", "text-embedding-3-small")

            with pytest.raises(EmbeddingError, match="expired"):
                client.portal.call(embed_as, {})  # type: ignore[union-attr]
            sent.clear()
            with pytest.raises(EmbeddingError, match="Zero retention"):
                client.portal.call(embed_as, {"zero_retention": True})  # type: ignore[union-attr]
            assert not sent

            broken = False
            client.portal.call(embed_as, {})  # type: ignore[union-attr]
            booked = ledger[-1]
            assert (booked.org_id, booked.call_role, booked.prompt_tokens) == (
                org,
                "embedding",
                900_000,
            )
            assert booked.cost_usd > 0
        finally:
            client.put(org_models, json={"config": {}, "locked_keys": []})


def test_a_manual_compaction_says_when_its_summary_was_rebuilt(
    monkeypatch: pytest.MonkeyPatch, ledger: list[UsageEvent]
) -> None:
    monkeypatch.setattr(litellm, "acompletion", fake_completions([], ""))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-invented")
    with TestClient(app) as client:
        session_id = client.post("/v1/sessions", json={"title": "t"}).json()["session_id"]
        org = client.get(f"/v1/sessions/{session_id}").json()["tenant_org_id"]

        async def seed() -> None:
            conversation = await app.state.orchestrator.conversations.of(session_id, org)
            for n in range(8):
                for role in ("user", "assistant"):
                    conversation.append(ChatMessage(role=role, content=f"message {n} " * 200))

        client.portal.call(seed)  # type: ignore[union-attr]
        compacted = client.post(f"/v1/sessions/{session_id}/compact")
        assert compacted.json()["status"] == "compacted", compacted.text
        events, _ = app.state.event_bus.replay_since(session_id, 0)

    (card,) = [e for e in events if e.event_type is EventType.CONTEXT_COMPACTED]
    assert card.payload["summary_status"] == "digest"
