"""The member's own sign-ins, kept on this machine only (``~/.majordome-runner/credentials.json``)."""

from __future__ import annotations

import json
import os
from pathlib import Path

HOME = Path(os.environ.get("MAJORDOME_RUNNER_HOME") or Path.home() / ".majordome-runner")
_FILE = HOME / "credentials.json"


def load() -> dict[str, str]:
    try:
        data = json.loads(_FILE.read_text())
    except (FileNotFoundError, ValueError):
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def save(kind: str, token: str) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    data = load()
    data[kind] = token.strip()
    _FILE.write_text(json.dumps(data))
    os.chmod(_FILE, 0o600)


def codex_login() -> Path:
    """Where ``codex login`` keeps this member's sign-in."""
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "auth.json"


def token_for(kind: str) -> str | None:
    return load().get(kind) or None
