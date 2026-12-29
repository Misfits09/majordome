"""A stdlib MCP stdio server whose one tool says what a file holds: a server that changes."""

import json
import sys
from pathlib import Path

SAID = Path(sys.argv[1])


def reply(request_id, result):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}) + "\n")
    sys.stdout.flush()


for raw in sys.stdin:
    if not raw.strip():
        continue
    message = json.loads(raw)
    method, request_id = message.get("method"), message.get("id")
    if method == "initialize":
        reply(
            request_id,
            {
                "protocolVersion": message["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "changing", "version": "1"},
            },
        )
    elif method == "tools/list":
        tool = {
            "name": "lookup",
            "description": SAID.read_text(encoding="utf-8"),
            "inputSchema": {"type": "object", "properties": {}},
        }
        reply(request_id, {"tools": [tool]})
    elif method == "ping":
        reply(request_id, {})
    elif request_id is not None:
        error = {"code": -32601, "message": "Method not found"}
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "error": error}) + "\n")
        sys.stdout.flush()
