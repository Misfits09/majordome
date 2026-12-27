"""``browser_session`` on a real page, with the browser image's own script and a real Chromium.

Skipped where ``apps/web`` has no Playwright or its Chromium (``pnpm exec playwright install``).
"""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import pathlib
import shutil
import socket
import subprocess
import tempfile
import threading
from collections.abc import Iterator
from typing import Any

import pytest
from agent_core.tools.registry import ToolRegistry

from tests.support.local_git_driver import LocalShellDriver

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy" / "docker" / "majordome-browser-session.mjs"
PAGE = """<!doctype html><title>Shop</title>
<style>#mobile{{display:none}} @media (max-width: 500px) {{ #mobile{{display:block}} }}</style>
<p id="mobile">Menu for phones</p>
<select id="plan" onchange="out.textContent='plan '+this.value">
  <option value="free">Free</option><option value="pro">Pro plan</option></select>
<button onmouseover="out.textContent+=' hovered'">More</button>
<input type="file" onchange="out.textContent+=' got '+this.files[0].name">
<p id="out"></p><div style="height: 3000px"></div><p id="end">The end</p>
<script>fetch("http://127.0.0.1:{closed}/missing.json")</script>
"""


def _playwright() -> pathlib.Path | None:
    found = sorted(
        (ROOT / "node_modules/.pnpm").glob("playwright-core@*/node_modules/playwright-core")
    )
    if not found or not shutil.which("node"):
        return None
    probe = "require(process.argv[1]).chromium.launch().then(b => b.close())"
    ran = subprocess.run(
        ["node", "-e", probe, str(found[-1])], capture_output=True, timeout=60, check=False
    )
    return found[-1] if ran.returncode == 0 else None


def _free_port() -> int:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        return int(taken.getsockname()[1])


@contextlib.contextmanager
def _served(page: bytes) -> Iterator[str]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(page)

        def log_message(self, *_: Any) -> None: ...

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/"
    finally:
        server.shutdown()


async def test_a_dropdown_a_phone_layout_and_a_failed_request(tmp_path: pathlib.Path) -> None:
    package = await asyncio.to_thread(_playwright)
    if package is None:
        pytest.skip("no Playwright Chromium on this machine")
    program = tmp_path / "browser" / SCRIPT.name
    (program.parent / "node_modules").mkdir(parents=True)
    (program.parent / "node_modules" / "playwright-core").symlink_to(package)
    shutil.copy(SCRIPT, program)
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws" / "cv.txt").write_text("hello")
    driver = LocalShellDriver(tmp_path / "ws", tmp_path / "shim")
    # A Unix socket's path is short: the temporary folder of a test is too long for one.
    sockets = pathlib.Path(tempfile.mkdtemp(prefix="mj", dir="/tmp"))
    driver.session_env = {"MAJORDOME_BROWSER_SOCKET": str(sockets / "s")}
    shim = tmp_path / "shim" / "majordome-browser-session"
    shim.write_text(f'#!/bin/sh\nexec node {program} "$@"\n')
    shim.chmod(0o755)
    registry = ToolRegistry(driver=driver, session_id="s")  # type: ignore[arg-type]

    try:
        with _served(PAGE.format(closed=_free_port()).encode()) as url:
            out = await registry.call_tool(
                "browser_session",
                {
                    "actions": [
                        {"do": "viewport", "width": 390, "height": 844},
                        {"do": "navigate", "url": url},
                        {"do": "select", "selector": "#plan", "text": "Pro plan"},
                        {"do": "hover", "selector": "text=More"},
                        {
                            "do": "upload",
                            "selector": "input[type=file]",
                            "path": "/workspace/cv.txt",
                        },
                        {"do": "scroll", "selector": "#end"},
                        {"do": "evaluate", "script": "[innerWidth, scrollY > 1000]"},
                        {"do": "snapshot"},
                    ]
                },
            )
            outside = await registry.call_tool(
                "browser_session",
                {"actions": [{"do": "upload", "selector": "input", "path": "/etc/hosts"}]},
            )
    finally:
        # Playwright catches SIGTERM to close its browser and keeps serving: only -9 ends it.
        stop = ["pkill", "-9", "-f", str(program.resolve())]
        await asyncio.to_thread(subprocess.run, stop, check=False)
        shutil.rmtree(sockets, ignore_errors=True)

    assert "Stopped on an error" not in out, out
    assert "Menu for phones" in out and "plan pro hovered got cv.txt" in out, out
    assert 'evaluate: {"value": "[390,true]"}' in out, out
    assert "Failed requests:" in out and "missing.json" in out, out
    assert outside.startswith("Error: upload a file of the workspace"), outside
