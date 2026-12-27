"""A local stand-in for the model providers the harness CLIs call, for the contract tests.

Speaks the streaming shapes of the Anthropic Messages API (Claude Code) and of the OpenAI
Responses API (Codex) with the standard library only, so it runs wherever the CLI runs.

Script (``--script``): ``[step, ...]``, one step per model call, in order; a step is
``{"text": str}`` and/or ``{"tool": name, "input": {...}}``, with ``"delay": seconds`` before
the reply ends. Calls after the script's end answer ``done``. A call for a model whose name
holds ``haiku`` (the CLI's own chores) is answered apart and consumes no step. Every request is
appended to ``--log`` as ``{"path", "body"}``.
"""

from __future__ import annotations

import argparse
import itertools
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

_ids = itertools.count(1)
_lock = threading.Lock()


class Stub:
    script = ""
    log = ""
    step = 0

    @classmethod
    def next_step(cls, model: str) -> dict[str, Any]:
        if "haiku" in model:
            return {"text": "chore"}
        with _lock:
            with open(cls.script, encoding="utf-8") as handle:
                steps = json.load(handle)
            index, cls.step = cls.step, cls.step + 1
        return steps[index] if index < len(steps) else {"text": "done"}


def anthropic_events(model: str, step: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    usage = {"input_tokens": 1000, "output_tokens": 1}
    message = {
        "id": f"msg_stub_{next(_ids)}",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": usage,
    }
    events: list[tuple[str, dict[str, Any]]] = [("message_start", {"message": message})]
    blocks: list[tuple[dict[str, Any], dict[str, Any]]] = []
    if step.get("text"):
        blocks.append(({"type": "text", "text": ""}, {"type": "text_delta", "text": step["text"]}))
    if step.get("tool"):
        blocks.append(
            (
                {"type": "tool_use", "id": f"toolu_stub_{next(_ids)}", "name": step["tool"],
                 "input": {}},
                {"type": "input_json_delta", "partial_json": json.dumps(step.get("input", {}))},
            )
        )  # fmt: skip
    for index, (block, delta) in enumerate(blocks):
        events.append(("content_block_start", {"index": index, "content_block": block}))
        events.append(("content_block_delta", {"index": index, "delta": delta}))
        events.append(("content_block_stop", {"index": index}))
    stop = "tool_use" if step.get("tool") else "end_turn"
    events.append(
        ("message_delta", {"delta": {"stop_reason": stop, "stop_sequence": None},
                           "usage": {"output_tokens": 20}})
    )  # fmt: skip
    events.append(("message_stop", {}))
    return events


def responses_events(model: str, step: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    response = {"id": f"resp_stub_{next(_ids)}", "model": model}
    events: list[tuple[str, dict[str, Any]]] = [("response.created", {"response": response})]
    items: list[dict[str, Any]] = []
    if step.get("text"):
        item_id = f"msg_stub_{next(_ids)}"
        item = {"type": "message", "id": item_id, "role": "assistant", "content": []}
        events.append(("response.output_item.added", {"output_index": 0, "item": item}))
        events.append(
            ("response.output_text.delta",
             {"item_id": item_id, "output_index": 0, "content_index": 0, "delta": step["text"]})
        )  # fmt: skip
        items.append({**item, "content": [{"type": "output_text", "text": step["text"]}]})
    if step.get("tool"):
        call = next(_ids)
        kind = step.get("kind", "function_call")
        item = {"type": kind, "id": f"fc_stub_{call}", "call_id": f"call_stub_{call}",
                "name": step["tool"]}  # fmt: skip
        if kind == "custom_tool_call":
            item["input"] = step.get("input", "")
        else:
            item["arguments"] = json.dumps(step.get("input", {}))
        if step.get("namespace"):
            item["namespace"] = step["namespace"]
        items.append(item)
    for index, item in enumerate(items):
        events.append(("response.output_item.done", {"output_index": index, "item": item}))
    usage = {
        "input_tokens": 1000,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": 20,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 1020,
    }
    events.append(("response.completed", {"response": {**response, "usage": usage}}))
    return events


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args: object) -> None:
        return None

    def _json(self, body: dict[str, Any], status: int = 200) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        self._json({"data": [], "models": []})

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {"unreadable": len(raw)}
        path = self.path.split("?")[0]
        with _lock, open(Stub.log, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"path": path, "body": body}) + "\n")
        model = str(body.get("model") or "")
        if path.endswith("/count_tokens"):
            return self._json({"input_tokens": 1000})
        if path.endswith("/messages"):
            return self._stream(anthropic_events, model)
        if path.endswith("/responses"):
            return self._stream(responses_events, model)
        return self._json({})

    def _stream(self, build: Any, model: str) -> None:
        step = Stub.next_step(model)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        events = build(model, step)
        try:
            for position, (name, data) in enumerate(events):
                # The reply's tail waits, so a test can act while the CLI is mid-answer.
                if position == len(events) - 1 and step.get("delay"):
                    time.sleep(float(step["delay"]))
                payload = json.dumps({"type": name, **data})
                self.wfile.write(f"event: {name}\ndata: {payload}\n\n".encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return None
        self.close_connection = True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--script", required=True)
    parser.add_argument("--log", required=True)
    args = parser.parse_args()
    Stub.script, Stub.log = args.script, args.log
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print("ready", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
