"""A secret the platform seals is always in a column that upgrades and key rotations cover."""

from __future__ import annotations

import ast
import re
from collections import Counter
from pathlib import Path

from api.db.models import Base
from api.db.sealed import sealed_columns

SOURCES = Path(__file__).resolve().parents[2] / "apps" / "api" / "src" / "api"

# Functions that hand a sealed value on, in their result or in a dict they were given: calling one
# puts a secret somewhere just as calling the cipher does.
WRAPPERS = {
    "_discover_oauth_settings",
    "_encrypted_auth_payload",
    "_new_secrets",
    "_seal",
    "encrypt_secret",
    "expiring_token_metadata",
    "new_secret",
    "refresh_oauth_tokens",
    "seal",
    "seal_env",
    "seal_given",
    "sealed_credentials",
    "settle_oauth",
    "store_oauth_tokens",
}

_AUTH = "mcp_servers.encrypted_auth"
_MEMBER = "mcp_member_tokens.tokens"
_RUN = "mission_run_credentials.sealed"
_MISSION = "missions.secrets"
_USER = "user_credentials.encrypted_secret"
_GIT = "user_credentials.metadata_json"
_MODEL = "provider_credentials.encrypted_secret"
_ENV = "sandbox_catalogue.env"
_BOT = {"slack_bots.bot_token_encrypted", "slack_bots.app_token_encrypted"}

# Every function that seals, by calling the cipher or a wrapper: how many such calls it makes, and
# the columns their values end up in. A new one belongs here with its column, declared in
# api.db.models with ``info=sealed(...)``, and in WRAPPERS when it hands the value on.
SEALING_CALLS: dict[str, tuple[int, set[str]]] = {
    "routers/auth.py:credential_metadata": (1, {_GIT}),
    "routers/live_missions.py:open_live_run": (1, {_RUN}),
    "routers/mcp_oauth.py:_finish_member_oauth": (1, {_MEMBER}),
    "routers/mcp_oauth.py:_finish_server_oauth": (1, {_AUTH}),
    "routers/mcp_oauth.py:_discover_and_persist_mcp_oauth": (1, {_AUTH}),
    "routers/mcp_servers.py:put_member_env": (1, {_MEMBER}),
    "routers/mcp_servers.py:_encrypted_auth_payload": (3, {_AUTH}),
    "routers/mcp_servers.py:_discover_oauth_settings": (1, {_AUTH}),
    "routers/mcp_servers.py:register_or_update_mcp_server": (2, {_AUTH}),
    "routers/mission_runs.py:sealed_credentials": (1, {_RUN}),
    "routers/mission_runs.py:run_mission_now": (1, {_RUN}),
    "routers/mission_runs.py:inbound_webhook": (1, {_RUN}),
    "routers/mission_runs.py:rerun_mission_run": (1, {_RUN}),
    "routers/missions.py:_new_secrets": (1, {_MISSION}),
    "routers/missions.py:create_mission": (1, {_MISSION}),
    "routers/missions.py:secrets_for": (1, {_MISSION}),
    "routers/missions.py:rotate_secret": (1, {_MISSION}),
    "services/credentials.py:encrypt_secret": (1, {_USER, _GIT}),
    "services/credentials.py:store_user_credential": (1, {_USER}),
    "services/git_credentials.py:expiring_token_metadata": (1, {_GIT}),
    "services/git_credentials.py:refresh_github_user_token": (1, {_GIT}),
    "services/mcp_engine.py:store_oauth_tokens": (2, {_AUTH, _MEMBER}),
    "services/mcp_engine.py:refresh_oauth_tokens": (1, {_AUTH, _MEMBER}),
    "services/mcp_oauth_setup.py:settle_oauth": (1, {_AUTH}),
    "services/mcp_accounts.py:_renew_in_memory": (1, {_AUTH, _MEMBER}),
    "services/mcp_accounts.py:_renew_in_database": (1, {_AUTH, _MEMBER}),
    "services/member_removal.py:_pause_missions": (1, {_MISSION}),
    "services/mission_calls.py:new_secret": (1, {_MISSION}),
    "services/mission_credentials.py:seal_given": (1, {_RUN}),
    "services/model_credentials.py:create": (1, {_MODEL}),
    "services/model_credentials.py:rotate": (1, {_MODEL}),
    "services/model_credentials.py:update": (2, {_MODEL}),
    "services/outbound_webhooks.py:create_webhook": (1, {"outbound_webhooks.secret_encrypted"}),
    "services/outbound_webhooks.py:rotate_secret": (1, {"outbound_webhooks.secret_encrypted"}),
    # Seals again what is already in the declared columns.
    "services/resealing.py:again": (1, set()),
    "services/run_credentials.py:seal": (1, {_RUN}),
    "services/sandbox_catalogue.py:seal_env": (1, {_ENV}),
    "services/sandbox_catalogue.py:create": (1, {_ENV}),
    "services/sandbox_catalogue.py:update": (1, {_ENV}),
    "services/slack_bots.py:set_oauth_client": (1, {"slack_bots.oauth_client_secret_encrypted"}),
    "services/slack_bots.py:_seal": (2, _BOT),
    "services/slack_bots.py:create": (1, _BOT),
    "services/slack_bots.py:update": (1, _BOT),
    "services/webhook_secrets.py:rotate": (1, {"webhook_secrets.encrypted_secret"}),
    "sockets/live_socket.py:_on_credentials": (1, {_RUN}),
}


def _declared() -> set[str]:
    return {str(c) for columns in sealed_columns(Base.metadata).values() for c in columns}


def _called(node: ast.Call) -> str | None:
    return (
        node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
    )


def _sealing_calls(node: ast.AST, function: str = "<module>") -> Counter[str]:
    """How many calls seal something, by the function that makes them."""
    found: Counter[str] = Counter()
    for child in ast.iter_child_nodes(node):
        inside = (
            child.name if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) else function
        )
        if isinstance(child, ast.Call) and _called(child) in {"encrypt", *WRAPPERS}:
            found[inside] += 1
        found += _sealing_calls(child, inside)
    return found


def test_every_function_that_seals_writes_to_a_declared_column() -> None:
    found = {
        f"{path.relative_to(SOURCES)}:{function}": calls
        for path in SOURCES.rglob("*.py")
        for function, calls in _sealing_calls(ast.parse(path.read_text())).items()
    }
    assert found == {name: calls for name, (calls, _) in SEALING_CALLS.items()}
    assert set().union(*(columns for _, columns in SEALING_CALLS.values())) == _declared()


def test_a_column_named_like_a_secret_is_declared() -> None:
    named = {
        str(column)
        for table in Base.metadata.sorted_tables
        for column in table.columns
        if re.search(r"encrypt|sealed|secret|_enc$", column.name)
        and not column.name.endswith(("_fingerprint", "_hash"))
    }
    assert named - _declared() == set()
