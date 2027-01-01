"""The outside services the suite talks to: GitLab, Bitbucket, Mattermost and Discord.

Each keeps just enough state to behave like the real one on the calls Majordome makes, checks the
credential of every call, and records it. ``/_control`` is the specs' side: read what was posted,
or speak as a person in a chat. Started by Playwright next to the API, which is pointed at it.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import sys
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect

app = FastAPI()
GITLAB_TOKEN = "glpat-e2e-token"
BITBUCKET_BASIC = "YWRhQGV4YW1wbGUuY29tOkFUQVRUZTJl"  # ada@example.com:ATATTe2e
CHAT_TOKEN = "e2e-chat-token"
ids = itertools.count(1000)
calls: list[dict[str, Any]] = []
posts: dict[str, list[dict[str, Any]]] = {"mattermost": [], "discord": []}
sockets: dict[str, list[WebSocket]] = {"mattermost": [], "discord": []}


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


async def record(service: str, request: Request) -> Any:
    raw = await request.body()
    body = json.loads(raw) if raw else None
    if request.method != "GET":
        calls.append(
            {"service": service, "method": request.method, "path": request.url.path, "body": body}
        )
    return body


# -- GitLab ----------------------------------------------------------------------------------

DISCUSSIONS = [
    {
        "id": "d1",
        "notes": [
            {
                "id": 1,
                "body": "This rounds down: use half-even.",
                "author": {"username": "grace"},
                "resolvable": True,
                "resolved": False,
                "position": {"new_path": "refund.py", "new_line": 12},
            }
        ],
    }
]


MERGE_REQUEST = {
    "iid": 7, "title": "Round refunds", "state": "opened", "source_branch": "fix/refund",
    "target_branch": "main", "author": {"username": "ada"}, "sha": "abc123",
    "web_url": "https://127.0.0.1/acme/billing/-/merge_requests/7",
    "diff_refs": {"base_sha": "b", "start_sha": "s", "head_sha": "abc123"},
}  # fmt: skip


@app.api_route("/api/v4/{path:path}", methods=["GET", "POST", "PUT"])
async def gitlab(path: str, request: Request) -> Any:
    if request.headers.get("authorization") != f"Bearer {GITLAB_TOKEN}":
        raise HTTPException(401, "401 Unauthorized")
    body = await record("gitlab", request)
    if path == "user":
        return {"username": "ada"}
    if path.endswith("/discussions") and request.method == "GET":
        return DISCUSSIONS
    if path.endswith("/merge_requests") and request.method == "GET":
        found = request.query_params.get("source_branch") == "fix/refund"
        return [MERGE_REQUEST] if found else []
    if path.endswith("/merge_requests/7"):
        return MERGE_REQUEST
    if path.endswith("/diffs"):
        return [{"new_path": "refund.py", "old_path": "refund.py", "diff": "@@ -1 +1 @@\n-a\n+b"}]
    if path.endswith("/pipelines"):
        return [{"id": 5, "status": "failed"}]
    if path.endswith("/pipelines/5/jobs"):
        return [{"id": 51, "name": "unit", "stage": "test", "status": "failed"}]
    if path.endswith("/pipelines/5/bridges"):
        return []
    if path.endswith("/jobs/51/trace"):
        return "E   assert 10.00 == 10.01"
    return {"id": next(ids), **(body or {})}


# -- Bitbucket -------------------------------------------------------------------------------


@app.api_route("/2.0/{path:path}", methods=["GET", "POST", "PUT"])
async def bitbucket(path: str, request: Request) -> Any:
    if request.headers.get("authorization") != f"Basic {BITBUCKET_BASIC}":
        raise HTTPException(401, "Unauthorized")
    body = await record("bitbucket", request)
    if path == "user":
        return {"nickname": "ada-bb"}
    if path.endswith("/comments") and request.method == "GET":
        return {
            "values": [
                {"id": 31, "content": {"raw": "Please add a test."}, "user": {"nickname": "grace"},
                 "inline": {"path": "refund.py", "to": 12}},
                {"id": 32, "content": {"raw": "Which case?"}, "user": {"nickname": "ada-bb"},
                 "parent": {"id": 31}},
            ]
        }  # fmt: skip
    return {"id": next(ids), **(body or {})}


# -- Mattermost ------------------------------------------------------------------------------


def chat_auth(request: Request, scheme: str) -> None:
    if request.headers.get("authorization") != f"{scheme} {CHAT_TOKEN}":
        raise HTTPException(401)


@app.get("/mattermost/api/v4/users/me")
async def mattermost_me(request: Request) -> Any:
    chat_auth(request, "Bearer")
    return {"id": "bot", "username": "majordome"}


@app.get("/mattermost/api/v4/users/me/teams")
async def mattermost_teams(request: Request) -> Any:
    chat_auth(request, "Bearer")
    return []  # Nothing to fetch after a reconnection.


@app.post("/mattermost/api/v4/posts")
async def mattermost_post(request: Request) -> Any:
    chat_auth(request, "Bearer")
    post = {"id": f"post{next(ids)}", **(await request.json())}
    posts["mattermost"].append(post)
    return post


@app.put("/mattermost/api/v4/posts/{post_id}/patch")
async def mattermost_patch(post_id: str, request: Request) -> Any:
    chat_auth(request, "Bearer")
    post = next(p for p in posts["mattermost"] if p["id"] == post_id)
    post.update(await request.json())
    return post


@app.websocket("/mattermost/api/v4/websocket")
async def mattermost_socket(socket: WebSocket) -> None:
    await hold("mattermost", socket)


async def hold(service: str, socket: WebSocket, hello: dict[str, Any] | None = None) -> None:
    await socket.accept()
    if hello is not None:
        await socket.send_json(hello)
        await socket.receive_json()  # identify
        ready = {"user": {"id": "999"}, "session_id": "s1", "resume_gateway_url": ""}
        await socket.send_json({"op": 0, "s": 1, "t": "READY", "d": ready})
    sockets[service].append(socket)
    try:
        while True:
            await socket.receive_text()
    except WebSocketDisconnect:
        sockets[service].remove(socket)


# -- Discord ---------------------------------------------------------------------------------

threads: dict[str, str] = {}


@app.get("/discord/gateway/bot")
async def discord_gateway(request: Request) -> Any:
    chat_auth(request, "Bot")
    return {"url": f"ws://{request.url.netloc}/discord/socket"}


@app.websocket("/discord/socket/")
async def discord_socket(socket: WebSocket) -> None:
    await hold("discord", socket, {"op": 10, "d": {"heartbeat_interval": 30_000}})


@app.get("/discord/channels/{channel}")
async def discord_channel(channel: str, request: Request) -> Any:
    chat_auth(request, "Bot")
    if channel in threads:
        return {"id": channel, "type": 11, "parent_id": threads[channel]}
    return {"id": channel, "type": 0, "parent_id": "category"}


@app.post("/discord/channels/{channel}/messages/{message}/threads")
async def discord_thread(channel: str, message: str, request: Request) -> Any:
    chat_auth(request, "Bot")
    threads[message] = channel
    return {"id": message}


@app.post("/discord/channels/{channel}/messages")
async def discord_post(channel: str, request: Request) -> Any:
    chat_auth(request, "Bot")
    post = {"id": str(next(ids)), "channel_id": channel, **(await request.json())}
    posts["discord"].append(post)
    return post


@app.patch("/discord/channels/{channel}/messages/{message}")
async def discord_patch(channel: str, message: str, request: Request) -> Any:
    chat_auth(request, "Bot")
    post = next(p for p in posts["discord"] if p["id"] == message)
    post.update(await request.json())
    return post


# -- the specs' side -------------------------------------------------------------------------


@app.get("/_control/calls")
async def control_calls() -> list[dict[str, Any]]:
    return calls


@app.get("/_control/{service}/posts")
async def control_posts(service: str) -> list[dict[str, Any]]:
    return posts[service]


async def broadcast(service: str, frame: dict[str, Any]) -> None:
    for _ in range(200):  # the API connects on its own time
        if sockets[service]:
            break
        await asyncio.sleep(0.05)
    for socket in sockets[service]:
        await socket.send_json(frame)


@app.post("/_control/mattermost/say")
async def mattermost_say(request: Request) -> dict[str, str]:
    """{user, text, channel, direct, root}: a person posts; the post's id."""
    said = await request.json()
    post = {
        "id": f"post{next(ids)}", "user_id": said["user"], "message": said["text"],
        "channel_id": said["channel"], "root_id": said.get("root", ""), "type": "",
    }  # fmt: skip
    data = {
        "post": json.dumps(post), "sender_name": f"@{said['user']}", "team_id": "team",
        "channel_type": "D" if said.get("direct") else "O",
    }  # fmt: skip
    await broadcast("mattermost", {"event": "posted", "data": data})
    return {"id": post["id"]}


@app.post("/_control/discord/say")
async def discord_say(request: Request) -> dict[str, str]:
    """{user, text, channel, guild, mention}: a person writes; the message's id."""
    said = await request.json()
    message_id = str(next(ids))
    mention = said.get("mention", False)
    message = {
        "id": message_id, "channel_id": said["channel"], "author": {"id": said["user"],
        "username": said["user"]}, "content": ("<@999> " if mention else "") + said["text"],
        "mentions": [{"id": "999"}] if mention else [],
        **({"guild_id": said["guild"]} if said.get("guild") else {}),
    }  # fmt: skip
    await broadcast("discord", {"op": 0, "s": next(ids), "t": "MESSAGE_CREATE", "d": message})
    return {"id": message_id}


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
