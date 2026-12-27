"""How many tokens a request sends, when the provider has not said.

One count for every caller: the context manager deciding when to compact, and the usage
ledger when a provider streams no usage block.
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import litellm

from llm_gateway.reasoning import replayed_from, replayed_text
from specifications.interfaces.llm import AttachmentRef, ChatMessage, ToolDefinition

# An estimated call is never free: providers bill framing tokens around every request and
# reply, and a ledger entry of zero would read as a call that cost nothing.
MIN_ESTIMATED_PROMPT_TOKENS = 50
MIN_ESTIMATED_COMPLETION_TOKENS = 10
# What one image costs a model, roughly: a request with screenshots must not look empty.
IMAGE_TOKEN_ESTIMATE = 1_600


def file_text(file: AttachmentRef) -> str:
    """An attached text file as the request carries it, under its name; empty for an image."""
    if file.is_image or not file.text:
        return ""
    return f"[Attached file: {file.name} ({file.mime}, {file.size} bytes)]\n{file.text}"


def request_tokens(
    model: str, messages: Sequence[ChatMessage], tools: Sequence[ToolDefinition] | None = ()
) -> int:
    """Everything the request sends: text, attached files, tool calls and their arguments,
    reasoning, images and the tool schemas (a large ``file_write`` lives in arguments, not in content)."""
    parts: list[str] = []
    images = 0
    # Reasoning counts exactly where the gateway sends it.
    reasoned_from = replayed_from(messages, model)
    for index, message in enumerate(messages):
        parts.append(message.content or "")
        if message.tool_calls:
            parts.append(json.dumps(message.tool_calls))
        if index >= reasoned_from:
            parts.append(replayed_text(message, model))
        for item in message.attachments or []:
            parts.append(file_text(item))
            images += item.is_image
    for tool in tools or ():
        parts.append(f"{tool.name} {tool.description} {json.dumps(tool.parameters_json_schema)}")
    return text_tokens(model, "\n".join(parts)) + images * IMAGE_TOKEN_ESTIMATE


def text_tokens(model: str, text: str) -> int:
    """Tokens in ``text`` with the model's tokenizer, else about four characters a token."""
    if not text:
        return 0
    try:
        return int(litellm.token_counter(model=model, text=text))
    except Exception:
        return max(1, len(text) // 4)


def estimated_usage(
    model: str,
    messages: Sequence[ChatMessage],
    tools: Sequence[ToolDefinition] | None,
    produced: str,
) -> tuple[int, int]:
    """(prompt, completion) tokens to bill when the provider reported no usage."""
    return (
        max(MIN_ESTIMATED_PROMPT_TOKENS, request_tokens(model, messages, tools)),
        max(MIN_ESTIMATED_COMPLETION_TOKENS, text_tokens(model, produced)),
    )
