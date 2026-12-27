"""A model provider on a local port, speaking OpenAI's Chat Completions (streamed or not) and
embeddings, so that what really leaves the gateway and how often can be asserted."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


@dataclass
class Reply:
    status: int = 200
    # Streamed ``delta`` objects; the finishing chunk and usage follow them.
    deltas: list[dict[str, Any]] = field(default_factory=lambda: [{"content": "ok"}])
    error: str = "unavailable"
    # Seconds of silence before the answer.
    delay: float = 0.0
    # Seconds of silence after the first streamed delta.
    stall: float = 0.0


@dataclass
class FakeProvider:
    reply: Callable[[dict[str, Any]], Reply] = lambda body: Reply()
    requests: list[dict[str, Any]] = field(default_factory=list)
    url: str = ""

    def __enter__(self) -> FakeProvider:
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                provider.requests.append(body)
                reply = provider.reply(body)
                time.sleep(reply.delay)
                try:
                    self._answer(body, reply)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def _send(
                self, status: int, kind: str, data: bytes, pause_at: int = 0, pause: float = 0.0
            ) -> None:
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if pause:
                    self.wfile.write(data[:pause_at])
                    self.wfile.flush()
                    time.sleep(pause)
                    data = data[pause_at:]
                self.wfile.write(data)

            def _answer(self, body: dict[str, Any], reply: Reply) -> None:
                if reply.status != 200:
                    error = {"error": {"message": reply.error, "code": reply.status}}
                    self._send(reply.status, "application/json", json.dumps(error).encode())
                    return
                if self.path.endswith("/embeddings"):
                    data = [
                        {"object": "embedding", "index": i, "embedding": [0.5] * 1536}
                        for i, _ in enumerate(body["input"])
                    ]
                    usage = {"prompt_tokens": 7, "total_tokens": 7}
                    result = {"object": "list", "data": data, "model": "m", "usage": usage}
                    self._send(200, "application/json", json.dumps(result).encode())
                    return
                base = {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "m"}
                chunks = [
                    {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
                    for delta in reply.deltas
                ]
                chunks.append(
                    {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
                )
                usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
                chunks.append({**base, "choices": [], "usage": usage})
                stream = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
                after_first = stream.index("\n\n") + 2
                self._send(200, "text/event-stream", stream.encode(), after_first, reply.stall)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}/v1"
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
