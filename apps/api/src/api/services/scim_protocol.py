"""SCIM 2.0 as identity providers send it (RFC 7643, RFC 7644): what a body, a filter and a PATCH
say, read into the few attributes kept here.

Okta and Entra ID each bend the standard: a ``PATCH`` without a path, ``"False"`` for a boolean,
capitalized operations, attributes nobody asked for. Those are read; what is not understood about
an attribute that is kept is refused, never guessed.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
LIST_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
ERROR_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:Error"
MAX_TEXT = 255

_CORE_PREFIX = re.compile(r"urn:ietf:params:scim:schemas:core:2\.0:(user|group):", re.IGNORECASE)
_TERM = re.compile(
    r"\s*(?P<path>[A-Za-z][\w$:.\-]*(?:\[[^\]]*\])?(?:\.\w+)?)\s+(?P<op>\w+)"
    r'\s+(?P<value>"(?:[^"\\]|\\.)*"|true|false)\s*',
    re.IGNORECASE,
)
_AND = re.compile(r"and\s", re.IGNORECASE)
_EMAIL_PATH = re.compile(r"emails(?:\[(?P<which>[^\]]*)\])?(?:\.value)?")
_ONE_MEMBER = re.compile(r'members\[\s*value\s+eq\s+"(?P<id>[^"]*)"\s*\]', re.IGNORECASE)


class ScimError(Exception):
    """A refusal, as SCIM words it."""

    def __init__(self, status: int, detail: str, scim_type: str | None = None) -> None:
        super().__init__(detail)
        self.status, self.detail, self.scim_type = status, detail, scim_type


def not_found(kind: str) -> ScimError:
    return ScimError(404, f"{kind} not found.")


def _invalid(detail: str) -> ScimError:
    return ScimError(400, detail, "invalidValue")


def _bare(path: str) -> str:
    """An attribute path without the core schema's prefix, in lower case (they have no case)."""
    return _CORE_PREFIX.sub("", path.strip()).lower()


def _text(value: object, name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or "\x00" in value or len(value.strip()) > MAX_TEXT:
        raise _invalid(f"`{name}` must be text of at most {MAX_TEXT} characters.")
    return value.strip()


def _boolean(value: object, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    raise _invalid(f"`{name}` must be true or false.")


# -- filters ----------------------------------------------------------------------------------


def parse_filter(text: str) -> list[tuple[str, str]]:
    """``attribute eq value`` terms joined by ``and``, the only filters providers use."""
    terms: list[tuple[str, str]] = []
    position = 0
    while True:
        term = _TERM.match(text, position)
        if term is None or term["op"].lower() != "eq":
            raise _unsupported_filter()
        try:
            value = json.loads(term["value"] if term["value"][0] == '"' else f'"{term["value"]}"')
        except ValueError as err:
            raise _unsupported_filter() from err
        if "\x00" in value:
            raise _unsupported_filter()
        terms.append((_bare(term["path"]), value))
        position = term.end()
        if position == len(text):
            return terms
        joined = _AND.match(text, position)
        if joined is None:
            raise _unsupported_filter()
        position = joined.end()


def _unsupported_filter() -> ScimError:
    return ScimError(
        400, 'Only filters of the form `attribute eq "value"`, joined by `and`.', "invalidFilter"
    )


# -- users ------------------------------------------------------------------------------------


@dataclass
class UserChanges:
    """What a request says of a person: ``None`` leaves the attribute as it is."""

    user_name: str | None = None
    external_id: str | None = None
    email: str | None = None
    display_name: str | None = None
    given_name: str | None = None
    family_name: str | None = None
    active: bool | None = None

    def set(self, path: str, value: object) -> None:
        """Read one attribute. Those that are not kept here (a title, a manager, an extension)
        are left out, as a provider sends its whole profile."""
        name = _bare(path)
        texts = {
            "username": "user_name",
            "externalid": "external_id",
            "displayname": "display_name",
            "name.givenname": "given_name",
            "name.familyname": "family_name",
        }
        if name in texts:
            setattr(self, texts[name], _text(value, path))
        elif name == "active":
            self.active = _boolean(value, path)
        elif name == "name":
            self._set_name(value)
        elif email := _EMAIL_PATH.fullmatch(name):
            self._set_email(value, email["which"])

    def _set_name(self, value: object) -> None:
        parts = {} if value is None else value
        if not isinstance(parts, dict):
            raise _invalid("`name` must be an object.")
        given = {str(key).lower(): part for key, part in parts.items()}
        if value is None or "givenname" in given:
            self.given_name = _text(given.get("givenname"), "name.givenName")
        if value is None or "familyname" in given:
            self.family_name = _text(given.get("familyname"), "name.familyName")

    def _set_email(self, value: object, which: str | None) -> None:
        """One address is kept: the primary one, else the one of work, else the first."""
        if which is not None and not re.fullmatch(
            r'\s*(type\s+eq\s+"work"|primary\s+eq\s+"?true"?)\s*', which
        ):
            return
        if value is None or isinstance(value, str):
            self.email = _text(value, "emails")
            return
        listed = [value] if isinstance(value, dict) else value
        if not isinstance(listed, list) or not all(isinstance(e, dict) for e in listed):
            raise _invalid("`emails` must be a list of objects.")

        def rank(entry: dict[str, Any]) -> int:
            if str(entry.get("primary", "")).lower() == "true":
                return 0
            return 1 if str(entry.get("type", "")).lower() == "work" else 2

        best: dict[str, Any] = min(listed, key=rank, default={})
        self.email = _text(best.get("value"), "emails.value")


def _object(body: object) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ScimError(400, "The body must be a JSON object.", "invalidSyntax")
    return body


def user_in(body: object) -> UserChanges:
    """A whole person (``POST``, ``PUT``): what is left out is emptied, except whether they are
    active, which only a provider that says it decides."""
    said = UserChanges()
    for name, value in _object(body).items():
        if name.lower() == "active" and value is None:
            continue
        said.set(name, value)
    if not said.user_name:
        raise _invalid("`userName` is required.")
    for name in ("external_id", "email", "display_name", "given_name", "family_name"):
        if getattr(said, name) is None:
            setattr(said, name, "")
    return said


@dataclass(frozen=True)
class Operation:
    op: str
    path: str
    value: object


def operations_in(body: object) -> list[Operation]:
    """The operations of a ``PATCH``; one without a path is one for each attribute it names."""
    listed = next((v for k, v in _object(body).items() if k.lower() == "operations"), None)
    if not isinstance(listed, list) or not listed:
        raise ScimError(400, "`Operations` must list at least one operation.", "invalidSyntax")
    found: list[Operation] = []
    for entry in listed:
        op = str(entry.get("op", "")).lower() if isinstance(entry, dict) else ""
        if op not in ("add", "replace", "remove"):
            raise ScimError(400, "`op` is one of add, replace, remove.", "invalidSyntax")
        path, value = entry.get("path"), entry.get("value")
        if isinstance(path, str) and path.strip():
            found.append(Operation(op, path, value))
        elif op == "remove":
            raise ScimError(400, "A removal needs a `path`.", "noTarget")
        elif isinstance(value, dict):
            found += [Operation(op, str(name), part) for name, part in value.items()]
        else:
            raise _invalid("An operation without a `path` needs an object as its value.")
    return found


def user_patch(body: object) -> UserChanges:
    said = UserChanges()
    for operation in operations_in(body):
        if operation.op == "remove":
            if _bare(operation.path) in ("active", "username"):
                raise _invalid(f"`{operation.path}` cannot be removed.")
            said.set(operation.path, None)
        else:
            said.set(operation.path, operation.value)
    if said.user_name == "":
        raise _invalid("`userName` is required.")
    return said


# -- groups -----------------------------------------------------------------------------------


@dataclass
class GroupState:
    """A group and the ids of the people in it, as a request leaves them."""

    display_name: str
    external_id: str
    members: set[str]

    def apply(self, operation: Operation) -> None:
        name = _bare(operation.path)
        removing = operation.op == "remove"
        one = _ONE_MEMBER.fullmatch(_CORE_PREFIX.sub("", operation.path.strip()))
        if one is not None:
            named = {one["id"]}
            self.members = self.members - named if removing else self.members | named
        elif name == "members":
            self._apply_members(operation)
        elif name == "displayname":
            self.display_name = "" if removing else _text(operation.value, "displayName")
        elif name == "externalid":
            self.external_id = "" if removing else _text(operation.value, "externalId")

    def _apply_members(self, operation: Operation) -> None:
        if operation.op == "remove":
            # Without a value it empties the group, which an empty list does not ask for.
            gone = self.members if operation.value is None else member_ids(operation.value)
            self.members = self.members - gone
        elif operation.op == "replace":
            self.members = member_ids(operation.value)
        else:
            self.members = self.members | member_ids(operation.value)


def member_ids(value: object) -> set[str]:
    if value is None:
        return set()
    listed = value if isinstance(value, list) else [value]
    found: set[str] = set()
    for entry in listed:
        member = entry.get("value") if isinstance(entry, dict) else entry
        if not isinstance(member, str) or not member or "\x00" in member:
            raise _invalid('A member is `{"value": "<user id>"}`.')
        found.add(member)
    return found


def group_in(body: object) -> GroupState:
    """A whole group (``POST``, ``PUT``)."""
    state = GroupState("", "", set())
    for name, value in _object(body).items():
        state.apply(Operation("replace", name, value))
    if not state.display_name:
        raise _invalid("`displayName` is required.")
    return state


def group_patched(state: GroupState, body: object) -> GroupState:
    for operation in operations_in(body):
        state.apply(operation)
    if not state.display_name:
        raise _invalid("`displayName` is required.")
    return state
