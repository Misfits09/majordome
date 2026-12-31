"""Provider error classification and retryability checks (Item A4)."""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from email.utils import parsedate_to_datetime

import httpx
import litellm

from llm_gateway.usage_totals import FailureReason
from specifications.interfaces.llm import ModelExecutionError


class DataGovernanceError(ModelExecutionError):
    """The organization's data rules (zero retention, region) cannot be honoured for this provider."""


# How providers say a request exceeds the window, where LiteLLM's mapping misses them.
_TOO_LONG = re.compile(
    r"context_length_exceeded|context_window_exceeded|maximum context length|prompt is too long"
    r"|exceeds? (the )?(context limit|context length|context window)"
    r"|exceeds the maximum number of tokens|input is too long|request_too_large",
    re.IGNORECASE,
)


def is_context_overflow(error: Exception) -> bool:
    """Whether the model found the request too large, so that compacting it can help. The words
    of a provider behind a gateway are nested in the message or the body."""
    if isinstance(error, litellm.exceptions.ContextWindowExceededError):
        return True
    status = getattr(error, "status_code", None)
    if not isinstance(error, litellm.exceptions.APIError) and status not in (400, 413):
        return False
    if status == 413:
        return True
    if status != 400:
        return False
    return _TOO_LONG.search(f"{error} {getattr(error, 'body', '') or ''}") is not None


def failure_reason(error: Exception) -> FailureReason:
    """What kind of failure this is, for whoever watches the provider."""
    if is_context_overflow(error):
        return "context_window"
    kinds: tuple[tuple[type[Exception], FailureReason], ...] = (
        (litellm.exceptions.AuthenticationError, "credentials"),
        (litellm.exceptions.PermissionDeniedError, "credentials"),
        (litellm.exceptions.NotFoundError, "not_found"),
        (litellm.exceptions.RateLimitError, "rate_limit"),
        (litellm.exceptions.Timeout, "timeout"),
        (litellm.exceptions.BadRequestError, "refused"),
        (DataGovernanceError, "refused"),
        (TimeoutError, "timeout"),
    )
    return next((reason for kind, reason in kinds if isinstance(error, kind)), "unavailable")


# Non-retryable error substrings / signatures that represent user or client configuration mistakes
_FATAL_PATTERNS = (
    "authentication",
    "unauthorized",
    "invalid api key",
    "api key not found",
    "permission denied",
    "model not found",
    "not_found",
    "invalid_request",
    "context_window_exceeded",
    "maximum context length",
    "content policy",
    "content filter",
)

# Retryable error substrings representing transient provider overload or network faults
_RETRYABLE_PATTERNS = (
    "rate limit",
    "429",
    "too many requests",
    "overloaded",
    "529",
    "resource exhausted",
    "temporarily unavailable",
    "service unavailable",
    "503",
    "bad gateway",
    "502",
    "gateway timeout",
    "504",
    "internal server error",
    "500",
    "timeout",
    "timed out",
    "connection closed",
    "connection reset",
    "connection error",
    "network disconnect",
    "peer reset",
    "peer closed",
    "closed connection",
    "eof occurred",
    "broken pipe",
    "server disconnected",
    "remote protocol error",
    "remoteprotocolerror",
    # The gateway hands on a failure as text: LiteLLM's class names say what it was.
    "ratelimiterror",
    "serviceunavailableerror",
    "internalservererror",
    "apiconnectionerror",
)


# A rate limit that no amount of waiting lifts: the account is out of credit.
_QUOTA_PATTERNS = (
    "insufficient_quota",
    "exceeded your current quota",
    "credit balance is too low",
    "insufficient credits",
    "insufficient balance",
)


def retry_after_seconds(err: Exception) -> float | None:
    """The seconds the provider asked to wait (``Retry-After``), when it said."""
    response = getattr(err, "response", None)
    for headers in (getattr(response, "headers", None), getattr(err, "headers", None)):
        value = headers.get("retry-after") if isinstance(headers, Mapping) else None
        if not value:
            continue
        try:
            seconds = float(value)
        except ValueError:
            try:
                when = parsedate_to_datetime(value)
            except (TypeError, ValueError):
                continue
            seconds = when.timestamp() - time.time()
        return max(0.0, seconds)
    return None


def never_sent(err: BaseException) -> bool:
    """Whether no connection was made, so the provider got nothing to bill."""
    cause: BaseException | None = err
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        # The nearest timeout tells of this try; one further down is an earlier try's.
        if isinstance(cause, httpx.TimeoutException):
            return isinstance(cause, httpx.ConnectTimeout | httpx.PoolTimeout)
        seen.add(id(cause))
        cause = cause.__cause__ or cause.__context__
    return False


def is_quota_exhausted(err: Exception | str) -> bool:
    return any(pattern in str(err).lower() for pattern in _QUOTA_PATTERNS)


def is_retryable_provider_error(err: Exception | str) -> bool:
    """Classify whether a provider failure is transient and safe to retry.

    Retryable errors include rate limits (429), capacity overload, network drops,
    and 5xx server issues. Fatal errors (auth, 404, bad requests, context window)
    fail immediately without burning retries.
    """
    if isinstance(err, Exception):
        err_type = type(err).__name__
        if err_type in (
            "AuthenticationError",
            "NotFoundError",
            "InvalidRequestError",
            "BadRequestError",
            "ContextWindowExceededError",
            "BudgetExceededError",
        ):
            return False

        if err_type in (
            "RateLimitError",
            "APIConnectionError",
            "APITimeoutError",
            "Timeout",
            "InternalServerError",
            "ServiceUnavailableError",
            "ConnectionResetError",
            "ConnectionError",
            "TimeoutError",
        ):
            return True

        message = str(err).lower()
    else:
        message = str(err).lower()

    for fatal in _FATAL_PATTERNS:
        if fatal in message:
            return False

    for retryable in _RETRYABLE_PATTERNS:
        if retryable in message:
            return True

    return False
