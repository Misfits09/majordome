"""Parser and filter for extracting reasoning tokens from streaming LLM responses."""

import re
from collections.abc import Sequence
from typing import Any

from specifications.interfaces.llm import ChatMessage, opens_turn

_BLOCKS, _CONTENT = "thinking_blocks", "reasoning_content"
DEFAULT_MAX_REPLAY_REASONING_CHARS = 12_000


def strip_trailing_repetition(text: str) -> str:
    """Strips repetitive loop patterns from the end of a reasoning string."""
    words = text.split()
    if len(words) < 15:
        return text
    for cycle_len in range(1, 25):
        if len(words) < cycle_len * 3:
            continue
        pattern = words[-cycle_len:]
        repeats = 0
        idx = len(words)
        while idx >= cycle_len and words[idx - cycle_len : idx] == pattern:
            repeats += 1
            idx -= cycle_len
        threshold = 8 if cycle_len == 1 else (5 if cycle_len <= 4 else 3)
        if repeats >= threshold:
            kept_words = words[:idx]
            return " ".join(kept_words) if kept_words else ""
    return text


def sanitize_replayed_reasoning(
    content: str, max_chars: int = DEFAULT_MAX_REPLAY_REASONING_CHARS
) -> str:
    """Clamps and sanitizes replayed reasoning so runaway loops do not cascade into tool steps."""
    if not content:
        return ""
    cleaned = strip_trailing_repetition(content)
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars]
    return cleaned


def reasoning_replay(model: str) -> str | None:
    """How a provider family wants a model's reasoning back, if at all.

    Anthropic-style extended thinking (direct, or through OpenRouter, Bedrock or Vertex) needs
    its signed thinking blocks with the tool calls they led to; DeepSeek's reasoning models need
    ``reasoning_content`` back during a tool loop; OpenAI's Chat Completions API takes none, and
    Gemini's thought signatures already travel in the tool-call ids LiteLLM gives out.
    """
    name = (model or "").lower()
    if "claude" in name or "anthropic" in name:
        return _BLOCKS
    if "deepseek" in name:
        return _CONTENT
    return None


# The Claude models that drop the thinking of earlier turns themselves; every later one keeps it,
# reads it from the cache, and ties it to the conversation before it.
_CURRENT_TURN_ONLY = re.compile(
    r"claude-(?:[123](?![0-9])|instant|haiku-4|4-(?:opus|sonnet)|sonnet-4(?![.-][6-9](?!\d))"
    r"|opus-4(?![.-][5-9](?!\d)))"
)


def binds_reasoning(model: str) -> bool:
    """Whether ``model`` takes a signed block back only after exactly the conversation, tools and
    system prompt that led to it."""
    return reasoning_replay(model) == _BLOCKS and not _CURRENT_TURN_ONLY.search(model.lower())


def replayed_from(messages: Sequence[ChatMessage], model: str) -> int:
    """Index of the first message whose reasoning a request to ``model`` carries.

    A conversation only grows, so a model that keeps the thinking of earlier turns gets all of it
    back: leaving an earlier turn's out would change the request from there on, and lose its cache.
    The others get the current turn's, whoever opened it.
    """
    if binds_reasoning(model):
        return 0
    return next((i for i in range(len(messages) - 1, -1, -1) if opens_turn(messages[i])), 0)


def blocks_for(message: ChatMessage, model: str) -> list[dict[str, Any]]:
    """The signed blocks of ``message`` in the form ``model``'s route gave them (OpenRouter's, or
    the provider's own): each takes back only its own, and a fail-over must not mix them."""
    details = model.lower().startswith("openrouter/")
    return [
        block
        for block in message.reasoning_blocks or []
        if str(block.get("type", "")).startswith("reasoning.") == details
    ]


def replayed_text(message: ChatMessage, model: str) -> str:
    """The reasoning text ``message`` adds to a request to ``model`` that carries it."""
    replay = reasoning_replay(model)
    if replay == _BLOCKS:
        return "".join(
            str(block.get("thinking") or block.get("text") or block.get("summary") or "")
            for block in blocks_for(message, model)
        )
    if replay == _CONTENT and message.reasoning and message.tool_calls:
        return sanitize_replayed_reasoning(message.reasoning)
    return ""


def is_stale_reasoning(error: Exception) -> bool:
    """Whether a provider refused a replayed thinking block because what precedes it changed.

    Recent Claude models tie each signed block to the exact conversation that produced it."""
    text = str(error).lower()
    return "thinking" in text and "bound to a different conversation" in text


def forget_reasoning_blocks(messages: Sequence[ChatMessage]) -> bool:
    """Drop the signed blocks of ``messages``, in place so that the next steps of the turn do not
    send them again; whether there were any."""
    carrying = [message for message in messages if message.reasoning_blocks]
    for message in carrying:
        message.reasoning_blocks = None
    return bool(carrying)


class ReasoningStreamFilter:
    """
    Parses a stream of text chunks to cleanly isolate in-band <think>...</think>
    reasoning blocks without leaking delimiters into either reasoning or text streams.
    """

    OPEN_TAG = "<think>"
    CLOSE_TAG = "</think>"

    def __init__(self) -> None:
        self.in_think: bool = False
        self._buffer: str = ""

    def feed(self, chunk: str) -> list[tuple[str, str]]:
        """Feed a raw token chunk and return list of (stream_type, content) pairs."""
        self._buffer += chunk
        emitted: list[tuple[str, str]] = []

        while self._buffer:
            if not self.in_think:
                tag_idx = self._buffer.find(self.OPEN_TAG)
                if tag_idx != -1:
                    text_before = self._buffer[:tag_idx]
                    if text_before:
                        emitted.append(("text", text_before))
                    self._buffer = self._buffer[tag_idx + len(self.OPEN_TAG) :]
                    self.in_think = True
                    continue

                prefix_len = self._potential_prefix_length(self._buffer, self.OPEN_TAG)
                if prefix_len > 0:
                    safe_text = self._buffer[:-prefix_len]
                    if safe_text:
                        emitted.append(("text", safe_text))
                    self._buffer = self._buffer[-prefix_len:]
                    break

                emitted.append(("text", self._buffer))
                self._buffer = ""
                break
            else:
                tag_idx = self._buffer.find(self.CLOSE_TAG)
                if tag_idx != -1:
                    reasoning_before = self._buffer[:tag_idx]
                    if reasoning_before:
                        emitted.append(("reasoning", reasoning_before))
                    self._buffer = self._buffer[tag_idx + len(self.CLOSE_TAG) :]
                    self.in_think = False
                    continue

                prefix_len = self._potential_prefix_length(self._buffer, self.CLOSE_TAG)
                if prefix_len > 0:
                    safe_reasoning = self._buffer[:-prefix_len]
                    if safe_reasoning:
                        emitted.append(("reasoning", safe_reasoning))
                    self._buffer = self._buffer[-prefix_len:]
                    break

                emitted.append(("reasoning", self._buffer))
                self._buffer = ""
                break

        return emitted

    def flush(self) -> list[tuple[str, str]]:
        """Flush any pending buffered tokens at the end of the stream."""
        emitted: list[tuple[str, str]] = []
        if self._buffer:
            stream_type = "reasoning" if self.in_think else "text"
            emitted.append((stream_type, self._buffer))
            self._buffer = ""
        return emitted

    @staticmethod
    def _potential_prefix_length(text: str, tag: str) -> int:
        max_check = min(len(text), len(tag) - 1)
        for i in range(max_check, 0, -1):
            if tag.startswith(text[-i:]):
                return i
        return 0


def merge_reasoning_blocks(blocks: list[dict[str, Any]], pieces: list[dict[str, Any]]) -> None:
    """Fold streamed pieces into whole reasoning blocks, in place.

    A thinking block streams as text pieces followed by a piece carrying only its signature; a
    redacted block arrives whole. Providers verify the signature against the full text, so the
    pieces must be joined exactly.
    """
    for piece in pieces:
        kind = piece.get("type", "thinking")
        last = blocks[-1] if blocks else None
        if str(kind).startswith("reasoning."):
            _merge_reasoning_detail(blocks, piece, last)
            continue
        open_thinking = (
            last is not None and last.get("type") == "thinking" and not last.get("signature")
        )
        if kind == "thinking" and open_thinking and last is not None:
            last["thinking"] = str(last.get("thinking") or "") + str(piece.get("thinking") or "")
            if piece.get("signature"):
                last["signature"] = piece["signature"]
        else:
            blocks.append(dict(piece))


def _merge_reasoning_detail(
    blocks: list[dict[str, Any]], piece: dict[str, Any], last: dict[str, Any] | None
) -> None:
    """OpenRouter's ``reasoning_details``: the text of one entry streams in pieces, then its
    signature; an encrypted entry arrives whole."""
    field = {"reasoning.text": "text", "reasoning.summary": "summary"}.get(str(piece.get("type")))
    if (
        field is None
        or last is None
        or last.get("type") != piece.get("type")
        or last.get("index") != piece.get("index")
        or last.get("signature")
    ):
        blocks.append(dict(piece))
        return
    last[field] = str(last.get(field) or "") + str(piece.get(field) or "")
    last.update({k: v for k, v in piece.items() if k != field and v is not None})
