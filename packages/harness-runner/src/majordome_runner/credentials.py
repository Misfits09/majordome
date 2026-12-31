"""The member's own sign-ins, kept on this machine only (``~/.majordome-runner/credentials.json``)."""

from __future__ import annotations

import json
import os
import secrets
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
    # Never readable by others, not even while it is written, and never left half written.
    temporary = _FILE.with_name(f".{secrets.token_hex(8)}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with open(descriptor, "w") as handle:
        handle.write(json.dumps(data))
    os.replace(temporary, _FILE)


def codex_login() -> Path:
    """Where ``codex login`` keeps this member's sign-in."""
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "auth.json"


def token_for(kind: str) -> str | None:
    return load().get(kind) or None
