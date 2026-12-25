"""Where the database holds sealed values, declared beside each column of the models.

A column that stores what ``CredentialCipher`` seals carries ``info=sealed(...)`` with a function
that rewrites its sealed values and leaves the rest alone. Upgrades and key rotations re-seal
exactly the declared columns, so an undeclared one would become unreadable at the next rotation:
``tests/unit/test_sealed_columns.py`` fails when a column or a call that seals is not declared.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sqlalchemy import Column, MetaData, Table

Reseal = Callable[[str], str]
Rewrite = Callable[[Any, Reseal], Any]

_INFO_KEY = "sealed"


def sealed(rewrite: Rewrite) -> dict[str, Any]:
    return {_INFO_KEY: rewrite}


def rewrite_of(column: Column[Any]) -> Rewrite:
    rewrite: Rewrite = column.info[_INFO_KEY]
    return rewrite


def sealed_columns(metadata: MetaData) -> dict[Table, list[Column[Any]]]:
    """The tables that hold sealed values, with their sealed columns."""
    found = {
        table: [column for column in table.columns if _INFO_KEY in column.info]
        for table in metadata.sorted_tables
    }
    return {table: columns for table, columns in found.items() if columns}


def whole(value: Any, reseal: Reseal) -> Any:
    """The column is one sealed value."""
    return reseal(value) if value else value


def keys(*names: str) -> Rewrite:
    """A JSON object whose ``names`` are sealed."""

    def rewrite(value: Any, reseal: Reseal) -> Any:
        return {k: whole(v, reseal) if k in names else v for k, v in (value or {}).items()}

    return rewrite


def flagged(value: Any, reseal: Reseal, flag: str) -> Any:
    """A JSON list of ``{"value", <flag>}`` whose value is sealed when the flag is set."""
    return [
        {**item, "value": whole(item.get("value"), reseal)} if item.get(flag) else item
        for item in value or []
    ]


def sandbox_env(value: Any, reseal: Reseal) -> Any:
    return flagged(value, reseal, "secret")


def mcp_auth(value: Any, reseal: Reseal) -> Any:
    """An MCP server's credentials, its connected account and its secret headers."""
    names = ("api_key", "oauth_client_secret", "access_token_enc", "refresh_token_enc")
    auth = keys(*names)(value, reseal)
    if auth.get("headers"):
        auth["headers"] = flagged(auth["headers"], reseal, "is_secret")
    return auth


def mcp_member_tokens(value: Any, reseal: Reseal) -> Any:
    """A member's own account on a server, or their own values for its variables."""
    tokens = keys("access_token_enc", "refresh_token_enc")(value, reseal)
    if tokens.get("env"):
        tokens["env"] = _every_value(tokens["env"], reseal)
    return tokens


def caller_values(value: Any, reseal: Reseal) -> Any:
    """``{server: {"endpoint", "values": {name: sealed}}}``"""
    return {
        server: {**given, "values": _every_value(given.get("values"), reseal)}
        for server, given in (value or {}).items()
    }


def _every_value(value: Any, reseal: Reseal) -> dict[str, Any]:
    return {name: whole(item, reseal) for name, item in (value or {}).items()}
