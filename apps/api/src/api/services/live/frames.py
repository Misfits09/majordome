"""What the caller of a live run may send, as JSON messages."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from specifications.interfaces.live import MAX_CALLER_MESSAGE_CHARS


class _Frame(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Start(_Frame):
    type: Literal["start"]
    ticket: str = Field(max_length=300)


class Resume(_Frame):
    type: Literal["resume"]
    resume_token: str = Field(max_length=300)


class Pong(_Frame):
    type: Literal["pong"]
    id: int


class ToolResult(_Frame):
    type: Literal["tool.result"]
    call_id: str = Field(max_length=64)
    output: Any = ""
    is_error: bool = False


class CredentialsUpdate(_Frame):
    """New values for some of the mission's ``caller_servers``."""

    type: Literal["credentials.update"]
    credentials: dict[str, dict[str, str]] = Field(min_length=1)


class Message(_Frame):
    """Something to tell the agent while it works."""

    type: Literal["message"]
    text: str = Field(min_length=1, max_length=MAX_CALLER_MESSAGE_CHARS)


class Cancel(_Frame):
    type: Literal["cancel"]


Hello = Start | Resume
CallerFrame = Pong | ToolResult | CredentialsUpdate | Message | Cancel

_hello: TypeAdapter[Hello] = TypeAdapter(Annotated[Hello, Field(discriminator="type")])
_frame: TypeAdapter[CallerFrame] = TypeAdapter(Annotated[CallerFrame, Field(discriminator="type")])


class FrameError(ValueError):
    """A message that cannot be read; it says where, and never quotes it (it may hold a secret)."""


def read_hello(raw: str) -> Hello:
    try:
        return _hello.validate_json(raw)
    except ValidationError as err:
        raise FrameError(_where(err)) from err


def read_frame(raw: str) -> CallerFrame:
    try:
        return _frame.validate_json(raw)
    except ValidationError as err:
        raise FrameError(_where(err)) from err


def _where(err: ValidationError) -> str:
    first = err.errors(include_input=False, include_url=False, include_context=False)[0]
    place = ".".join(str(part) for part in first["loc"])
    return f"Invalid message{f' ({place})' if place else ''}: {first['type'].replace('_', ' ')}."
