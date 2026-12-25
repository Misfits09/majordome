"""One reading of a ``github_api`` call, shared by its classification, refusals and approval.

What the platform decides on is exactly what it sends: a REST path is brought to one canonical
spelling, and a GraphQL document is parsed and sent as printed back from that parse. A call that
cannot be read this way is refused, and is never a read.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote

from graphql import GraphQLError, parse, print_ast
from graphql.language import (
    DocumentNode,
    FieldNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    InlineFragmentNode,
    OperationDefinitionNode,
    OperationType,
    SelectionSetNode,
)

from agent_core.tools.github_client import GithubError

READ_METHODS = frozenset({"GET", "HEAD"})
WRITE_METHODS = frozenset({"POST", "PATCH", "PUT", "DELETE"})
MAX_GRAPHQL_TOKENS = 20_000
REPOSITORY_NAME = re.compile(r"^(?!\.\.?/)[A-Za-z0-9_.-]+/(?!\.\.?$)[A-Za-z0-9_.-]+$")

_REPO = r"^/repos/[^/]+/[^/]+"
# Calls that cannot be taken back: a person approves them in every mode but bypass.
_CRITICAL_PATHS = (
    ("PUT", re.compile(rf"{_REPO}/pulls/[^/]+/merge$", re.IGNORECASE)),
    ("POST", re.compile(rf"{_REPO}/(merges|merge-upstream)$", re.IGNORECASE)),
    # The body names the new repository's owner and visibility: it can publish the template.
    ("POST", re.compile(rf"{_REPO}/generate$", re.IGNORECASE)),
    # A new analysis or dependency list closes the alerts it no longer holds.
    ("POST", re.compile(rf"{_REPO}/(code-scanning/sarifs|dependency-graph/snapshots)$", re.I)),
)
_REFS_PATH = re.compile(rf"{_REPO}/git/refs(/|$)", re.IGNORECASE)
# Dismissing a security alert hides a vulnerability: a person decides.
_ALERT_PATH = re.compile(
    rf"{_REPO}/(code-scanning|dependabot|secret-scanning)/alerts/\d+$", re.IGNORECASE
)
_CRITICAL_MUTATION = re.compile(
    r"^(delete|merge|transfer)|^(enablePullRequestAutoMerge|enqueuePullRequest|updateRefs?"
    r"|dismissRepositoryVulnerabilityAlert|cloneTemplateRepository)$",
    re.IGNORECASE,
)
# Repository resources whose addresses hold a name people choose (a file, a label, a branch): an
# escaped ``#`` is part of it.
_NAMED = frozenset({"branches", "commits", "compare", "contents", "git", "issues", "labels"})
# Kept as they are in a path segment; everything else is percent-encoded.
_SEGMENT_SAFE = "!$&'()*+,;=:@"


@dataclass(frozen=True)
class RestCall:
    method: str
    path: str  # exactly what is sent
    decoded: str  # the path with its escapes read, encoded slashes included
    critical: bool

    @property
    def is_read(self) -> bool:
        return self.method in READ_METHODS

    @property
    def forms(self) -> tuple[str, str]:
        """Both readings of the path: GitHub may take an encoded slash as part of a name or as a
        separator. A rule that restricts applies if either matches, one that permits needs both."""
        return self.path, self.decoded

    @property
    def repository(self) -> str:
        match = re.match(r"^/repos/([^/]+)/([^/]+)", self.path)
        return f"{match.group(1)}/{match.group(2)}" if match else ""


@dataclass(frozen=True)
class GraphqlCall:
    document: str  # exactly what is sent
    mutations: tuple[str, ...]  # the fields a mutation runs, whatever alias they go by
    is_read: bool
    repository: str

    @property
    def critical(self) -> bool:
        return any(_CRITICAL_MUTATION.search(name) for name in self.mutations)


GithubCall = RestCall | GraphqlCall


def read_call(arguments: Mapping[str, Any]) -> GithubCall:
    """The call these arguments ask for; ``GithubError`` for one the platform cannot read."""
    repository = str(arguments.get("repository") or "")
    if arguments.get("graphql"):
        return _graphql(str(arguments["graphql"]), repository)
    method = str(arguments.get("method") or "GET").strip().upper()
    if method not in READ_METHODS | WRITE_METHODS:
        raise GithubError("method is one of GET, POST, PATCH, PUT, DELETE.")
    path, decoded = canonical_path(str(arguments.get("path") or ""))
    critical = any(_rest_critical(method, form) for form in (path, decoded))
    return RestCall(method, path, decoded, critical)


def canonical_path(raw: str) -> tuple[str, str]:
    """(the path to send, the same path decoded), or a refusal for anything ambiguous."""
    refused = GithubError(
        "Give a plain REST path relative to the API, e.g. /repos/owner/name/issues: no '#', "
        "'..' or '.' segments, and percent-encoding only for characters such as spaces (or a "
        "'#' in the name of a file, label or branch: %23)."
    )
    path = raw.strip().split("?", 1)[0]
    if not path.startswith("/") or "://" in path or _has_forbidden(path):
        raise refused
    path = path.rstrip("/")
    if not path:
        return "/", "/"
    sent: list[str] = []
    decoded: list[str] = []
    segments = path[1:].split("/")
    named = segments[0].lower() == "repos" and segments[3:4] and segments[3].lower() in _NAMED
    for position, segment in enumerate(segments):
        text = unquote(segment)
        # ``labels/C%23``: sent escaped again, so nothing after it is cut off.
        judged = text.replace("#", "") if named and position > 3 else text
        # A second layer of encoding, a fragment or a query hidden behind an escape.
        if _has_forbidden(judged) or any(c in text for c in "%?\ufffd"):
            raise refused
        if any(part in ("", ".", "..") for part in text.split("/")):
            raise refused
        sent.append(quote(text, safe=_SEGMENT_SAFE))
        decoded.append(text)
    return "/" + "/".join(sent), "/" + "/".join(decoded)


def _has_forbidden(text: str) -> bool:
    return any(c in "#\\" or unicodedata.category(c).startswith("C") for c in text)


def _rest_critical(method: str, path: str) -> bool:
    if method == "DELETE":
        return True
    if any(method == verb and pattern.search(path) for verb, pattern in _CRITICAL_PATHS):
        return True
    # Moving a branch merges by fast-forward, forced or not, as the ``updateRef`` mutation does.
    if method == "PATCH" and _REFS_PATH.search(path):
        return True
    return method == "PATCH" and bool(_ALERT_PATH.search(path))


def _graphql(query: str, repository: str) -> GraphqlCall:
    try:
        document = parse(query, no_location=True, max_tokens=MAX_GRAPHQL_TOKENS)
        operation, fragments = _definitions(document)
        fields = _root_fields(operation.selection_set, fragments, set())
        printed = print_ast(document)
    except (GraphQLError, RecursionError) as err:
        raise GithubError(f"The GraphQL document cannot be parsed: {err}"[:500]) from err
    mutating = operation.operation == OperationType.MUTATION
    return GraphqlCall(printed, tuple(fields) if mutating else (), not mutating, repository)


def _definitions(
    document: DocumentNode,
) -> tuple[OperationDefinitionNode, dict[str, FragmentDefinitionNode]]:
    operations: list[OperationDefinitionNode] = []
    fragments: dict[str, FragmentDefinitionNode] = {}
    for definition in document.definitions:
        if isinstance(definition, OperationDefinitionNode):
            operations.append(definition)
        elif isinstance(definition, FragmentDefinitionNode):
            fragments[definition.name.value] = definition
        else:
            raise GithubError("A GraphQL document holds one operation and its fragments only.")
    if len(operations) != 1:
        raise GithubError("Send one GraphQL operation per call.")
    if operations[0].operation == OperationType.SUBSCRIPTION:
        raise GithubError("GraphQL subscriptions are not available.")
    return operations[0], fragments


def _root_fields(
    selections: SelectionSetNode, fragments: dict[str, FragmentDefinitionNode], seen: set[str]
) -> list[str]:
    names: list[str] = []
    for node in selections.selections:
        if isinstance(node, FieldNode):
            names.append(node.name.value)
        elif isinstance(node, InlineFragmentNode):
            names += _root_fields(node.selection_set, fragments, seen)
        elif isinstance(node, FragmentSpreadNode) and node.name.value not in seen:
            seen.add(node.name.value)
            if fragment := fragments.get(node.name.value):
                names += _root_fields(fragment.selection_set, fragments, seen)
    return names
