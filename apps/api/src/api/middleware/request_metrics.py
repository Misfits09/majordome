"""Counts the HTTP answers, for the error rate operators watch."""

from __future__ import annotations

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from api.services.metrics import record_http_answer

# A draining replica answers its probe with 503 on purpose, and scrapes would drown the rest.
_NOT_COUNTED = frozenset({"/health", "/v1/health", "/v1/ready", "/v1/drain", "/metrics"})


class RequestMetrics:
    """The outermost layer: a refusal of any other one is an answer too."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in _NOT_COUNTED:
            await self.app(scope, receive, send)
            return
        answered = False

        async def counted(message: Message) -> None:
            nonlocal answered
            if message["type"] == "http.response.start":
                answered = True
                record_http_answer(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, counted)
        except Exception:
            # Starlette turns it into a 500 one layer further out.
            if not answered:
                record_http_answer(500)
            raise
