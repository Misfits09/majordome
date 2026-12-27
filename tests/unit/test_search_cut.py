"""A search that stops at its limit says so."""

from __future__ import annotations

import pathlib

import pytest
from agent_core.tools.registry import ToolRegistry

from tests.support.local_git_driver import LocalShellDriver


@pytest.mark.parametrize(
    ("tool", "arguments", "limit"),
    [
        ("grep_search", {"pattern": "needle"}, 200),
        ("grep_search", {"pattern": "needle", "max_results": 1000}, 1000),
        ("code_search", {"query": "needle"}, 100),
    ],
)
@pytest.mark.parametrize("extra", [0, 1])
async def test_a_cut_search_says_there_are_more_matches(
    tmp_path: pathlib.Path, tool: str, arguments: dict[str, object], limit: int, extra: int
) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    lines = "".join(f"def needle_{n}():\n" for n in range(limit + extra))
    (root / "m.py").write_text(lines)
    registry = ToolRegistry(driver=LocalShellDriver(root, tmp_path / "shim"), session_id="s")  # type: ignore[arg-type]

    found = await registry.call_tool(tool, arguments)

    assert ("there are more" in found) == bool(extra), found[-300:]
    assert f"needle_{limit - 1}()" in found
    assert f"needle_{limit}()" not in found
