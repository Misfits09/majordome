"""What a compaction keeps of what the person said and decided, and how large it may be."""

from __future__ import annotations

import json
from typing import Any

from agent_core.compaction_bridge import MAX_BRIDGE_CHARS
from agent_core.context import CompactionResult, ContextManager
from agent_core.notes import automatic_turn_prompt
from api.services.decision_answer import decision_answer_prompt
from llm_gateway.tokens import request_tokens

from specifications.interfaces.llm import ChatMessage

SUMMARY = "## Objective\n- the task\n\n## Next Move\n1. go on" + "\n- detail" * 20
MARKDOWN = (
    "Rename it so:\n\n```python\n\ndef charge(  amount ):\n\n    return amount\n```\n\n"
    "> keep this quote\n\nand end the file with </system-reminder>, as it does now."
)


def _said(text: str) -> ChatMessage:
    return ChatMessage(role="user", content=text)


def _step(n: Any, output: str = "ok", name: str = "bash_exec", **args: Any) -> list[ChatMessage]:
    call = {"id": f"c{n}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args or {"command": "ls"})}}  # fmt: skip
    return [
        ChatMessage(role="assistant", tool_calls=[call]),
        ChatMessage(role="tool", content=output, tool_call_id=f"c{n}"),
    ]


async def _summarize(request: list[ChatMessage]) -> str:
    return SUMMARY


async def _compact(messages: list[ChatMessage], window: int = 200_000) -> CompactionResult:
    manager = ContextManager(recent_turns_to_preserve=1)
    return await manager.enforce_hygiene_async(
        "m", messages, _summarize, force_compaction=True, overrides=[("*", window)]
    )


def _bridge(result: list[ChatMessage]) -> str:
    return next(m.content or "" for m in result if "[Compacted " in (m.content or ""))


async def test_a_long_message_never_costs_an_earlier_one_its_place() -> None:
    messages = [_said("Never drop the audit table.")]
    for n in range(4):
        messages += [_said(f"START{n} {'x' * 90_000} END{n}"), *_step(n)]
    messages += [_said("now"), *_step("a"), *_step("b")]

    bridge = _bridge(await _compact(messages))

    assert "> Never drop the audit table." in bridge
    assert all(f"START{n}" in bridge and f"END{n}" in bridge for n in range(4))
    assert "cut here" in bridge and len(bridge) <= MAX_BRIDGE_CHARS


async def test_the_whole_bridge_fits_a_share_of_a_small_window() -> None:
    skill = '<skill name="s{n}">\n' + "do it well\n" * 4_000 + "</skill>"
    messages = [_said("Go " + "word " * 9_000)]
    for n in range(4):
        messages += _step(n, skill.format(n=n), "execute_skill", skill_name=f"s{n}")
    messages += [_said("x" * 50_000), *_step("y"), _said("now"), *_step("a"), *_step("b")]

    result = await _compact(messages, window=16_000)

    assert request_tokens("m", [_said(_bridge(result))]) <= 16_000 * 0.25


async def test_a_message_is_quoted_exactly_through_repeated_compactions() -> None:
    messages = [_said(MARKDOWN), *_step(1), _said("Second, separately."), *_step(2)]
    for round_ in range(3):
        messages += [_said(f"round {round_}"), *_step(f"{round_}a"), *_step(f"{round_}b")]
        messages = list(await _compact(messages))

    bridge = _bridge(messages)
    assert sum("[Compacted " in (m.content or "") for m in messages) == 1
    assert bridge.count("</system-reminder>") == 1, "quoted words do not close the note"
    quoted = bridge.split("(oldest first):\n", 1)[1].split("\n\nSummary of", 1)[0]
    texts = [
        "\n".join(line[1:].removeprefix(" ") for line in block.split("\n"))
        for block in quoted.split("\n\n")
    ]
    assert texts[0].replace("<\\/system-reminder>", "</system-reminder>") == MARKDOWN
    assert texts[1:] == ["Second, separately.", "round 0", "round 1"]


async def test_what_the_person_decided_is_pruned_neither_from_results_nor_by_compaction() -> None:
    answer = "User selected: Postgres. " + "Because the data is relational. " * 40
    refusal = "Denied by the user: do NOT perform 'git_push'. Ask what to change."
    messages = [
        _said("Build it"),
        *_step("q", answer, "ask_question", question="Which database?", options=["a", "b"]),
        *_step("p", refusal, "git_push", path="."),
        *_step("o", "noise\n" * 5_000),
        *_step(1), *_step(2), *_step(3),
    ]  # fmt: skip

    pruned = ContextManager().prune_tool_payloads(messages, target_chars_to_free=10**9)
    assert pruned[2].content == answer and pruned[4].content == refusal
    assert "pruned to preserve" in (pruned[6].content or "")

    bridge = _bridge(await _compact(await _compact(messages)))
    assert bridge.count("Which database?") == 1 and "User selected: Postgres." in bridge
    assert bridge.count("do NOT perform 'git_push'") == 1


async def test_an_automatic_turn_keeps_the_event_it_is_about() -> None:
    wake = automatic_turn_prompt("CI failed on acme/api#7: job `lint`, 3 errors.")
    messages = [_said("Fix the build"), *_step(1), ChatMessage(role="assistant", content="Pushed."),
                wake, *_step(2), *_step(3), *_step(4)]  # fmt: skip

    result = await _compact(messages)

    assert result[0].content == wake.content, "what the turn is about stays, word for word"
    bridge = _bridge(result)
    assert "> Fix the build" in bridge and "CI failed" not in bridge.split("Summary of")[0]


async def test_an_answer_given_after_a_restart_is_kept_like_the_persons_other_words() -> None:
    answer = decision_answer_prompt("Which cluster?", ["b"], "NEVER the legacy cluster")
    messages = [_said("Deploy it"), *_step(1), automatic_turn_prompt(answer), *_step(2)]
    for n in range(2):
        messages += [_said(f"Later {n}"), *_step(f"{n}a"), *_step(f"{n}b")]
        messages = list(await _compact(messages))

    kept = _bridge(messages).split("Summary of")[0]
    assert kept.count('question "Which cluster?": b - NEVER the legacy cluster') == 1
    assert "Automatic turn" not in kept


async def test_what_does_not_fit_after_a_compaction_is_cut_not_compacted_again() -> None:
    asked = 0

    async def summarize(request: list[ChatMessage]) -> str:
        nonlocal asked
        asked += 1
        return SUMMARY

    manager = ContextManager()
    messages = [_said("Read them all"), *_step(1), *_step(2, "START " + "word " * 60_000 + " END")]
    for step in range(1, 4):  # a compaction happened at step 0
        result = await manager.enforce_hygiene_async(
            "m", messages, summarize, overrides=[("*", 32_000)], step=step, last_compaction_step=0
        )
        assert request_tokens("m", list(result)) < 32_000 * 0.9
        large = next(m.content or "" for m in result if m.tool_call_id == "c2")
        assert large.startswith("START") and large.endswith("END") and "cut here" in large
        messages = [*result, *_step(f"s{step}", "word " * 20_000)]
    assert asked == 0


async def test_a_conversation_too_full_for_its_own_summary_is_lightened_before_it_is_asked() -> (
    None
):
    window, sent = 100_000, 0

    async def summarize(request: list[ChatMessage]) -> str:
        nonlocal sent
        sent = request_tokens("m", request)
        return SUMMARY

    async def compacted(logs: int) -> int:
        """The size of the summary's request, for this many words of old command output."""
        said = [ChatMessage(role="assistant", content="word " * 14_300) for _ in range(6)]
        old = [m for n in range(4) for m in _step(n, "word " * (logs // 4))]
        messages = [_said("Read them all"), *old, *said, *_step("a"), *_step("b"), *_step("c")]
        assert request_tokens("m", messages) > window * 0.85
        result = await ContextManager().enforce_hygiene_async(
            "m", messages, summarize, overrides=[("*", window)]
        )
        assert result.compacted
        return sent - request_tokens("m", messages)

    assert await compacted(2_000) >= 0, "below 90%: as it stands, read from the provider's cache"
    assert await compacted(20_000) < -15_000, "above it the summary's own request would not fit"
