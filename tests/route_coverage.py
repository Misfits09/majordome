"""Which route handlers of the application a test run actually served.

``pytest --route-hits=FILE`` writes them down, and ``scripts/ci/check_route_coverage.py`` fails when
a handler is in none of the files. A handler counts only when the application itself routed a
request to it and it did its work: a direct call, an application assembled by a test, a refusal or
a failure proves nothing about the route as deployed. Refusals are written apart, for the few
handlers that answer nobody. Routes built by one factory share their code (one handler, one call
runs it).
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from types import CodeType
from urllib.parse import parse_qsl, urlsplit

from fastapi import FastAPI
from fastapi.routing import APIRoute, APIWebSocketRoute, iter_route_contexts
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocketDisconnect


def _code_of(endpoint: object) -> CodeType | None:
    return getattr(inspect.unwrap(endpoint), "__code__", None) if callable(endpoint) else None


def route_handlers(app: FastAPI) -> dict[CodeType, tuple[str, list[str]]]:
    """Every handler of the application: its code, its name and the routes it answers."""
    handlers: dict[CodeType, tuple[str, list[str]]] = {}
    for context in iter_route_contexts(app.routes):
        if not isinstance(context.original_route, APIRoute | APIWebSocketRoute):
            continue
        endpoint = inspect.unwrap(context.original_route.endpoint)
        methods = sorted(context.methods or ()) or ["WEBSOCKET"]
        # An included WebSocket route keeps its prefixed path on the Starlette route only.
        path = context.path or getattr(context.starlette_route, "path", "")
        _, routes = handlers.setdefault(
            endpoint.__code__, (f"{endpoint.__module__}.{endpoint.__qualname__}", [])
        )
        routes.extend(f"{method} {path}" for method in methods)
    return handlers


def _tells_of_a_failure(location: str) -> bool:
    """Whether a redirect sends the browser to a page that says what went wrong: the sign-in and
    connection routes answer so (``?error=``, ``?installation_error=``, ``?slack=failed``)."""
    return any(
        name.endswith("error") or value in ("error", "failed")
        for name, value in parse_qsl(urlsplit(location).query, keep_blank_values=True)
    )


class _Answer:
    """What the application answered to one request or socket, judged once it is over: a response
    may break after its first bytes, and a socket be accepted only to be refused."""

    def __init__(self) -> None:
        self.served = False
        self.refused = False

    def note(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            status = message["status"]
            location = Headers(raw=message.get("headers", [])).get("location", "")
            self.served = status < 400 and not _tells_of_a_failure(location)
            self.refused = 400 <= status < 500
        elif message["type"] == "websocket.accept":
            self.served = True
        elif message["type"] == "websocket.close" and message.get("code", 1000) != 1000:
            self.served = False


class RouteHits:
    def __init__(self, app: FastAPI) -> None:
        self._app = app
        self._handlers = route_handlers(app)
        self._served: set[CodeType] = set()
        self._refused: set[CodeType] = set()
        self._build = app.build_middleware_stack

    def start(self) -> None:
        self._build = self._app.build_middleware_stack
        self._app.build_middleware_stack = lambda: self._watching(self._build())
        self._app.middleware_stack = None

    def _record(self, scope: Scope, answered: set[CodeType]) -> None:
        # The router writes the endpoint it matched into the scope it was given.
        code = _code_of(scope.get("endpoint"))
        if code in self._handlers:
            answered.add(code)

    def _watching(self, application: ASGIApp) -> ASGIApp:
        async def watched(scope: Scope, receive: Receive, send: Send) -> None:
            answer = _Answer()

            async def watch(message: Message) -> None:
                answer.note(message)
                await send(message)

            try:
                await application(scope, receive, watch)
            except WebSocketDisconnect:
                raise  # the client left, which ends a socket that was served
            except Exception:
                answer.served = False
                raise
            finally:
                if answer.served:
                    self._record(scope, self._served)
                elif answer.refused:
                    self._record(scope, self._refused)

        return watched

    def stop(self, output: Path) -> None:
        self._app.build_middleware_stack = self._build
        self._app.middleware_stack = None
        report = {
            "handlers": {name: routes for name, routes in self._handlers.values()},
            "run": sorted(self._handlers[code][0] for code in self._served),
            "refused": sorted(self._handlers[code][0] for code in self._refused),
        }
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, indent=1, sort_keys=True))
