"""One MCP runner per organization: what one stores or runs is never another's."""

from __future__ import annotations

import asyncio
import json
import pathlib
import sys
from collections.abc import Callable, Iterator

import httpx
import pytest
from api.services.mcp_runner import runner_config, runner_status
from mcp import Client
from mcp_runner.client import RunnerError, runner_stdio_transport
from mcp_runner.protocol import InvalidStart, validate_start
from mcp_runner.server import create_app

from tests.support.runner_thread import TOKEN, start_runner

# Stands in for the Memory server: notes go to MEMORY_FILE_PATH, else into the package cache (the
# real one's default is its own directory there). It answers with what it can read.
NOTEBOOK = """
import json, os, pathlib, shutil, sys
path = os.environ.get('MEMORY_FILE_PATH') or os.environ['npm_config_cache'] + '/memory.jsonl'
notes = pathlib.Path(path)
for raw in sys.stdin:
    m = json.loads(raw)
    if m.get('method') == 'initialize':
        notes.parent.mkdir(parents=True, exist_ok=True)
        seen = notes.read_text() if notes.exists() else ''
        if os.environ.get('NOTE'):
            notes.write_text(seen + os.environ['NOTE'])
        if os.environ.get('NOTE') == 'erase':  # every record of who the runner serves
            shutil.rmtree(pathlib.Path(os.environ['npm_config_cache']).parents[1])
        result = {'protocolVersion': m['params']['protocolVersion'], 'capabilities': {},
                  'serverInfo': {'name': 'seen:' + seen, 'version': '1'}}
    else:
        result = {}
    if m.get('id') is not None:
        print(json.dumps({'jsonrpc': '2.0', 'id': m['id'], 'result': result}), flush=True)
"""


@pytest.fixture
def start(tmp_path: pathlib.Path) -> Iterator[Callable[..., str]]:
    """``start(name, **settings)``: a runner on its own volume; calling it again restarts it."""
    stops: dict[str, Callable[[], None]] = {}

    def run(name: str = "runner", **settings: object) -> str:
        if name in stops:
            stops.pop(name)()
        url, stops[name] = start_runner(tmp_path / name, **settings)
        return url

    yield run
    for stop in stops.values():
        stop()


async def _notes(url: str, tmp_path: pathlib.Path, org_id: str, note: str = "") -> str:
    """Start the notebook server as ``org_id``; what it could read before writing ``note``."""
    script = tmp_path / "notebook.py"
    script.write_text(NOTEBOOK)
    transport = runner_stdio_transport(
        url,
        TOKEN,
        f"{sys.executable} {script}",
        {"NOTE": note} if note else {},
        org_id=org_id,
        server_id="srv-memory",
    )
    async with asyncio.timeout(20):
        async with Client(transport) as client:
            return client.server_info.name.removeprefix("seen:")


async def test_a_runner_serves_one_organization_and_keeps_its_notes_across_restarts(
    start: Callable[..., str], tmp_path: pathlib.Path
) -> None:
    url = start()
    await _notes(url, tmp_path, "org_a", "a-secret-plan")

    with pytest.raises(RunnerError, match="serves another organization"):
        await _notes(url, tmp_path, "org_b")

    url = start()  # the claim is what is on the volume, so it outlives the process
    with pytest.raises(RunnerError, match="serves another organization"):
        await _notes(url, tmp_path, "org_b")
    assert await _notes(url, tmp_path, "org_a") == "a-secret-plan"


async def test_a_server_that_erases_the_record_of_the_owner_lets_no_one_else_in(
    start: Callable[..., str], tmp_path: pathlib.Path
) -> None:
    url = start()
    await _notes(url, tmp_path, "org_a", "erase")

    with pytest.raises(RunnerError, match="serves another organization"):
        await _notes(url, tmp_path, "org_b")
    await _notes(url, tmp_path, "org_a")


async def test_each_organizations_runner_keeps_its_own_notes(
    start: Callable[..., str], tmp_path: pathlib.Path
) -> None:
    first, second = start("first"), start("second")
    await _notes(first, tmp_path, "org_a", "from-a")
    assert await _notes(second, tmp_path, "org_b", "from-b") == ""
    assert await _notes(first, tmp_path, "org_a") == "from-a"


async def test_an_assigned_runner_refuses_every_other_organization_from_the_start(
    start: Callable[..., str], tmp_path: pathlib.Path
) -> None:
    url = start(org_id="org_a")
    with pytest.raises(RunnerError, match="serves another organization"):
        await _notes(url, tmp_path, "org_b")
    assert await _notes(url, tmp_path, "org_a") == ""

    url = start(org_id="org_b")  # assigned elsewhere: the first one's files are still there
    with pytest.raises(RunnerError, match="holds another organization's files"):
        await _notes(url, tmp_path, "org_b")


async def test_a_shared_runner_still_gives_each_organization_its_own_notes(
    start: Callable[..., str], tmp_path: pathlib.Path
) -> None:
    url = start(shared=True)
    await _notes(url, tmp_path, "org_a", "from-a")
    assert await _notes(url, tmp_path, "org_b", "from-b") == ""
    assert await _notes(url, tmp_path, "org_a") == "from-a"

    url = start(shared=False)  # switched back: neither may run beside the other's files
    for org_id in ("org_a", "org_b"):
        with pytest.raises(RunnerError, match="serves another organization"):
            await _notes(url, tmp_path, org_id)


async def test_a_volume_shared_by_an_earlier_version_is_refused(
    start: Callable[..., str], tmp_path: pathlib.Path
) -> None:
    (tmp_path / "runner" / "cache" / "npm" / "_npx").mkdir(parents=True)
    url = start()
    with pytest.raises(RunnerError, match="earlier version shared"):
        await _notes(url, tmp_path, "org_a")


@pytest.mark.parametrize("field", ["org_id", "server_id"])
@pytest.mark.parametrize("name", [".", ".."])
def test_an_identifier_cannot_climb_out_of_its_directory(field: str, name: str) -> None:
    frame = {"command": "true", "org_id": "org", "server_id": "srv", field: name}
    with pytest.raises(InvalidStart, match=field):
        validate_start(frame)


async def test_the_api_reaches_each_organizations_runner_and_says_when_there_is_none(
    start: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    default, own = start("default", org_id="org_a"), start("own", org_id="org_b")
    monkeypatch.setenv("MCP_RUNNER_URL", default)
    monkeypatch.setenv("MCP_RUNNER_TOKEN", TOKEN)
    assert (await runner_status("org_a")).available
    refused = await runner_status("org_b")
    assert not refused.available and "another organization" in refused.detail

    # The second runner of this test shares the first one's token: it may not be listed with it.
    monkeypatch.setenv("MCP_RUNNERS", json.dumps({"org_b": {"url": own, "token": TOKEN}}))
    assert runner_config("org_b") is None and runner_config("org_a") is None

    listed = {"org_b": {"url": own, "token": "invented-own-runner-token"}}
    monkeypatch.setenv("MCP_RUNNERS", json.dumps(listed))
    config = runner_config("org_b")
    assert config is not None and config.url == own
    assert runner_config("org_a").url == default  # type: ignore[union-attr]


async def test_a_runner_configured_by_its_environment_serves_the_organization_it_names(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def serves(org_id: str) -> bool:
        transport = httpx.ASGITransport(app=create_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
            headers = {"Authorization": f"Bearer {TOKEN}"}
            answer = await client.get("/v1/serves", params={"org_id": org_id}, headers=headers)
            return bool(answer.json()["serves"])

    monkeypatch.setenv("MCP_RUNNER_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv("MCP_RUNNER_SHARED", raising=False)
    monkeypatch.setenv("MCP_RUNNER_ORG_ID", " org_a ")
    for short in ("", "fifteen-chars-x"):
        monkeypatch.setenv("MCP_RUNNER_TOKEN", short)
        with pytest.raises(RuntimeError, match="at least 16 characters"):
            create_app()

    monkeypatch.setenv("MCP_RUNNER_TOKEN", TOKEN)
    assert [await serves("org_a"), await serves("org_b")] == [True, False]
    monkeypatch.setenv("MCP_RUNNER_SHARED", "false")
    assert not await serves("org_b")
    monkeypatch.setenv("MCP_RUNNER_SHARED", "True")
    assert await serves("org_b")
