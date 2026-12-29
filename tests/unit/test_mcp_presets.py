"""The command servers the cockpit suggests run a chosen version, where they can work."""

from __future__ import annotations

import re
from pathlib import Path

PRESETS = Path(__file__).parents[2] / "apps/web/src/components/settings/mcp/presets.ts"
PINNED = re.compile(r"(?:npx -y|uvx) (?:@[\w.-]+/)?[\w.-]+@\d+(?:\.\d+)+(?: |$)")


def test_every_command_preset_names_its_version_and_needs_no_session_files() -> None:
    commands = [
        command
        for command in re.findall(r'endpoint: "([^"]+)"', PRESETS.read_text(encoding="utf-8"))
        if not command.startswith("https://")
    ]

    assert commands
    assert [c for c in commands if not PINNED.match(c)] == []
    assert [c for c in commands if "/workspace" in c] == []
    assert "releases/latest" not in PRESETS.read_text(encoding="utf-8")
