"""Slack mrkdwn formatting, especially mention handling.

The model frequently writes a bare ``@U123`` (or ``@here``); Slack only linkifies the
bracketed forms, so the raw text leaked into messages. The formatter wraps bare mentions
while leaving already-bracketed ones and code spans untouched.
"""

from __future__ import annotations

import json

import pytest
from slack_assistant.block_kit import (
    build_approval_blocks,
    build_question_blocks,
    chunk_slack_message,
    inert_blocks,
    markdown_to_slack_mrkdwn,
)

from specifications.interfaces.agent import InteractiveQuestion


def test_bare_user_mention_is_wrapped() -> None:
    assert markdown_to_slack_mrkdwn("ping @U02D6G6GCMQ please") == "ping <@U02D6G6GCMQ> please"


def test_already_bracketed_mention_is_not_double_wrapped() -> None:
    assert markdown_to_slack_mrkdwn("ping <@U02D6G6GCMQ>") == "ping <@U02D6G6GCMQ>"


def test_legacy_w_user_id_is_wrapped() -> None:
    assert markdown_to_slack_mrkdwn("@W0123456789 hi") == "<@W0123456789> hi"


def test_special_mentions_are_wrapped() -> None:
    assert markdown_to_slack_mrkdwn("@here standup", broadcasts=True) == "<!here> standup"
    assert (
        markdown_to_slack_mrkdwn("@channel please review", broadcasts=True)
        == "<!channel> please review"
    )


def test_mentions_inside_code_are_left_alone() -> None:
    assert markdown_to_slack_mrkdwn("`@U02D6G6GCMQ`") == "`@U02D6G6GCMQ`"


def test_email_like_text_is_not_treated_as_a_mention() -> None:
    # A word character before the '@' means it is not a Slack mention.
    assert markdown_to_slack_mrkdwn("write to bob@U02D6G6GCMQ") == "write to bob@U02D6G6GCMQ"


def test_one_very_long_line_is_split_at_the_limit_without_losing_text() -> None:
    line = "word " * 1800

    chunks = chunk_slack_message(line, 2800)

    assert all(len(chunk) <= 2800 for chunk in chunks) and len(chunks) == 4
    assert "".join(chunks) == line


def test_a_code_block_cut_in_two_stays_a_code_block_with_its_lines() -> None:
    code = "\n".join(f"line_{n} = {n}" for n in range(400))
    text = f"Here it is:\n```\n{code}\n```\nDone."

    chunks = chunk_slack_message(text, 2800)

    assert len(chunks) > 1
    assert all(len(chunk) <= 2800 and chunk.count("```") % 2 == 0 for chunk in chunks)
    lines = [line for chunk in chunks for line in chunk.split("\n") if line != "```"]
    assert lines == ["Here it is:", *code.split("\n"), "Done."]


@pytest.mark.parametrize(
    "quoted",
    [
        "the file says @channel and @here",
        "raw <!channel> in a log",
        "```\n<!everyone> in code\n```",
        "`<!here>` inline",
    ],
)
def test_a_quoted_broadcast_notifies_nobody(quoted: str) -> None:
    converted = markdown_to_slack_mrkdwn(quoted)

    assert not any(f"<!{name}" in converted for name in ("here", "channel", "everyone"))


def test_a_broadcast_is_quiet_in_an_approval_a_question_and_an_agents_blocks() -> None:
    question = InteractiveQuestion("q", "Post <!channel>?", ["yes"])
    shouting = [
        {"type": "section", "text": {"type": "mrkdwn", "text": "<!here> look"}},
        {
            "type": "rich_text",
            "elements": [
                {"type": "rich_text_section", "elements": [{"type": "broadcast", "range": "here"}]}
            ],
        },
    ]
    built = [
        build_approval_blocks("a", "t", "echo '<!channel>'"),
        build_question_blocks(question),
        inert_blocks(shouting),
    ]

    sent = json.dumps(built)

    assert "<!here" not in sent and "<!channel" not in sent and '"broadcast"' not in sent
    assert '"broadcast"' in json.dumps(inert_blocks(shouting, broadcasts=True))


@pytest.mark.parametrize(
    ("text", "options"),
    [
        ("Which one?", [f"{n} " + "o" * 280 + f" end{n}" for n in range(14)]),
        ("word " * 4000 + "LAST", ["yes"]),
        ("word " * 20_000, ["yes"]),
    ],
)
def test_a_long_question_is_shown_whole_or_said_to_be_cut(text: str, options: list[str]) -> None:
    blocks = build_question_blocks(InteractiveQuestion("q", text, options))

    sections = [b["text"]["text"] for b in blocks if b["type"] == "section"]
    shown = "\n".join(sections)
    assert all(len(section) <= 3000 for section in sections) and len(blocks) <= 50
    if len(text) > 50_000:
        assert "more characters, read them in Majordome" in sections[-1]
    else:
        assert text.split()[-1] in shown
        assert all(f"end{n}" in shown for n in range(len(options)) if len(options) > 1)
