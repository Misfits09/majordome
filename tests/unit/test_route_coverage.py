"""The CI check that no route handler goes untested."""

from __future__ import annotations

import asyncio
import contextlib
import json
import pathlib
import subprocess
import sys
from collections.abc import Iterator

import pytest
from fastapi import APIRouter, FastAPI, HTTPException, Response, WebSocket
from fastapi.responses import RedirectResponse, StreamingResponse
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tests.route_coverage import RouteHits

CHECK = pathlib.Path(__file__).parents[2] / "scripts" / "ci" / "check_route_coverage.py"


def _check(*paths: pathlib.Path) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-I", str(CHECK), *map(str, paths)]
    return subprocess.run(command, capture_output=True, text=True)


def test_only_a_route_the_application_served_passes_the_build(tmp_path: pathlib.Path) -> None:
    router = APIRouter()

    @router.get("/tested")
    async def tested() -> dict[str, str]:
        return {}

    @router.delete("/forgotten")
    def forgotten() -> None:
        return None

    @router.websocket("/live")
    async def live(socket: WebSocket) -> None:
        await socket.accept()
        await socket.close()

    @router.get("/guarded")
    def guarded(key: str = "") -> None:
        if key != "open":
            raise HTTPException(status_code=403)

    @router.websocket("/guarded-live")
    async def guarded_live(socket: WebSocket, key: str = "") -> None:
        await socket.accept()
        await socket.close(code=1000 if key == "open" else 4403)

    @router.post("/called-directly")
    async def called_directly() -> None:
        return None

    @router.put("/assembled-elsewhere")
    def assembled_elsewhere() -> None:
        return None

    application, hand_made = FastAPI(), FastAPI()
    for app in (application, hand_made):
        app.include_router(router, prefix="/v1")

    def run(report: str, *, call_the_others: bool) -> None:
        hits = RouteHits(application)
        hits.start()
        try:
            client = TestClient(application)
            client.get("/v1/tested")
            # None of these proves the application serves the route to anyone.
            client.get("/v1/guarded")
            with client.websocket_connect("/v1/guarded-live"):
                pass
            asyncio.run(called_directly())
            TestClient(hand_made).put("/v1/assembled-elsewhere")
            if call_the_others:
                client.delete("/v1/forgotten")
                client.get("/v1/guarded?key=open")
                for path in ("/v1/live", "/v1/guarded-live?key=open"):
                    with client.websocket_connect(path):
                        pass
                client.post("/v1/called-directly")
                client.put("/v1/assembled-elsewhere")
        finally:
            hits.stop(tmp_path / report)

    run("one-shard.json", call_the_others=False)
    failed = _check(tmp_path)
    assert failed.returncode == 1, failed.stdout
    for missed in (
        "DELETE /v1/forgotten",
        "WEBSOCKET /v1/live",
        "GET /v1/guarded",
        "WEBSOCKET /v1/guarded-live",
        "POST /v1/called-directly",
        "PUT /v1/assembled-elsewhere",
    ):
        assert f"{missed}\n" in failed.stdout, missed
    assert "/v1/tested" not in failed.stdout

    # What another shard ran counts: the reports are read together.
    run("other-shard.json", call_the_others=True)
    assert _check(tmp_path).returncode == 0, _check(tmp_path).stdout
    assert _check(tmp_path / "nothing-was-uploaded").returncode == 1


@pytest.mark.parametrize(
    ("outcome", "counts"),
    [
        ("/settings?slack=connected", True),
        ("https://forge.test/authorize?state=abc&redirect_uri=%2Fcallback%3Ferror%3D", True),
        ("https://cockpit.test/login?error=denied", False),
        ("/settings/org/git?installation_error=Not+yours", False),
        ("/settings?slack=failed&reason=Cancelled", False),
        ("a stream that breaks", False),
    ],
)
def test_a_response_counts_when_the_route_did_its_work(
    tmp_path: pathlib.Path, outcome: str, counts: bool
) -> None:
    application = FastAPI()

    def broken_stream() -> Iterator[bytes]:
        yield b"first"
        raise RuntimeError("the rest cannot be read")

    @application.get("/answer")
    def answer() -> Response:
        if outcome == "a stream that breaks":
            return StreamingResponse(broken_stream())
        return RedirectResponse(outcome)

    hits = RouteHits(application)
    hits.start()
    TestClient(application, raise_server_exceptions=False).get("/answer", follow_redirects=False)
    hits.stop(tmp_path / "shard.json")

    assert (_check(tmp_path).returncode == 0) is counts


@pytest.mark.parametrize(
    ("ending", "counts"),
    [
        ("returns", True),
        ("client leaves", True),
        ("raises", False),
        ("closes 1000", True),
        ("closes 1001", False),
        ("closes 1008", False),
        ("closes 1011", False),
        ("closes 4403", False),
    ],
)
def test_a_socket_counts_when_it_ended_well(
    tmp_path: pathlib.Path, ending: str, counts: bool
) -> None:
    application = FastAPI()

    @application.websocket("/live")
    async def live(socket: WebSocket) -> None:
        await socket.accept()
        if ending == "raises":
            raise RuntimeError("broken after the handshake")
        if ending == "client leaves":
            await socket.receive_text()
        if ending.startswith("closes"):
            await socket.close(code=int(ending.removeprefix("closes ")))

    hits = RouteHits(application)
    hits.start()
    with (
        contextlib.suppress(RuntimeError, WebSocketDisconnect),
        TestClient(application).websocket_connect("/live"),
    ):
        pass
    hits.stop(tmp_path / "shard.json")

    assert (_check(tmp_path).returncode == 0) is counts


def test_only_a_push_that_everybody_is_refused_counts_by_its_refusal(
    tmp_path: pathlib.Path,
) -> None:
    push, other = "api.routers.git_gateway.receive_pack", "api.routers.plan.decide_plan"
    report = tmp_path / "shard.json"

    def write(refused: list[str]) -> None:
        handlers = {push: ["POST /push"], other: ["POST /decide"]}
        report.write_text(json.dumps({"handlers": handlers, "run": [], "refused": refused}))

    write([])
    assert "POST /push" in _check(report).stdout
    write([push, other])
    failed = _check(report)
    assert failed.returncode == 1
    assert "POST /decide" in failed.stdout and "POST /push" not in failed.stdout
