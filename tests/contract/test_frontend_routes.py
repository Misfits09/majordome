"""Every backend URL the cockpit calls must exist, under the method it uses.

Shipped bugs were URL and method typos that unit tests could not see: the budget page called a
path without `/v1`, the GitHub org form PUT the member endpoint, and the knowledge test query
used a route that does not exist. This test reads the web sources: every address written there
must be one a route serves, and every call of `fetch` or of a helper around it, written with its
address, must use a method that route answers.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from pathlib import Path

import pytest
from api.main import app
from fastapi.routing import iter_route_contexts

ROOT = Path(__file__).resolve().parents[2]
WEB_SRC = ROOT / "apps" / "web" / "src"

# A backend address written anywhere: a call, a constant, a table of endpoints, a link.
_ADDRESS = re.compile(r"""([`"'])(/(?:v1|api)/(?:(?!\1)[^\n])*)\1""")
# The helpers around `fetch` that take the address first: those that only read, those that
# only post, and those given the method next. `call` posts unless it is given another.
_READS = ("getJson", "fetchPatiently", "json")
_POSTS = ("post", "postJson", "postOnce")
_GIVEN = ("sendJson", "send", "request")
_HELPERS = ("fetch", "call", *_READS, *_POSTS, *_GIVEN)
_CALL = re.compile(rf"\b({'|'.join(_HELPERS)})\s*(?:<[^()]*>)?\(")
# Any address at all, where one is passed to such a call: one that lost its `/v1` included.
_PATH = re.compile(r"""([`"'])(/(?:(?!\1)[^\n])*)\1""")
_METHOD = re.compile(r"""["'](GET|POST|PUT|PATCH|DELETE)["']""")
# Routes hidden from the OpenAPI schema (probes, development helpers).
_UNDOCUMENTED = ["/v1/ready", "/v1/drain", "/metrics", "/health", "/v1/health"]


def _routes() -> list[tuple[re.Pattern[str], set[str]]]:
    served: dict[str, set[str]] = {path: {"GET"} for path in _UNDOCUMENTED}
    # Every route of the application, WebSockets and those left out of the schema included.
    for context in iter_route_contexts(app.routes):
        path = context.path or getattr(context.starlette_route, "path", "")
        served.setdefault(path, set()).update(context.methods or {"GET"})
    return [
        (re.compile("^" + re.sub(r"\{[^}/]+\}", "[^/]+", path) + "$"), methods)
        for path, methods in served.items()
    ]


ROUTES = _routes()


def _normalised(raw: str) -> str:
    without_values = re.sub(r"\$\{(?:[^{}]|\{[^{}]*\})*\}", "X", raw)
    # A template cut at a nested quote ends in the middle of a value.
    return without_values.split("?")[0].split("${")[0].rstrip("/") or "/"


def _arguments(text: str, start: int) -> list[str]:
    """The arguments of the call whose parenthesis ends at ``start``, split at the top level."""
    arguments, depth, quote, begun = [], 0, "", start
    position = start
    while position < len(text):
        char = text[position]
        if quote:
            if char == "\\":
                position += 1
            elif char == quote:
                quote = ""
        elif char in "\"'`":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}" and depth:
            depth -= 1
        elif char == ")":
            break
        elif char == "," and not depth:
            arguments.append(text[begun:position])
            begun = position + 1
        position += 1
    arguments.append(text[begun:position])
    return [argument.strip() for argument in arguments if argument.strip()]


def _methods(helper: str, options: list[str]) -> set[str]:
    """The methods a call may use; none when they are only known while it runs."""
    if helper in _READS:
        return {"GET"}
    if helper in _POSTS:
        return {"POST"}
    given = set(_METHOD.findall(options[0])) if options else set()
    if helper in _GIVEN:
        return given
    if helper == "call":
        return given or {"POST"}
    if not options:
        return {"GET"}
    written = options[0]
    if not written.startswith("{") or "..." in written:
        return set()
    if not re.search(r"\bmethod\b", written):
        return {"GET"}
    # `method: "PUT"`, or a choice between two; `method` alone holds a variable.
    chosen = re.search(r"\bmethod:([^,}]*)", written)
    return set(_METHOD.findall(chosen.group(1))) if chosen else set()


def _sources() -> Iterator[tuple[str, str]]:
    for source in sorted(WEB_SRC.rglob("*.ts*")):
        yield str(source.relative_to(ROOT)), source.read_text()


def _passed(text: str) -> Iterator[tuple[str, str, list[str]]]:
    """``(helper, address, other arguments)`` of every call written with its address."""
    for call in _CALL.finditer(text):
        helper, arguments = call.group(1), _arguments(text, call.end())
        # A helper of one argument under the same name takes the end of an address.
        if not arguments or (len(arguments) == 1 and helper not in ("fetch", *_READS)):
            continue
        # More than one address when the call chooses between creating and editing.
        for address in _PATH.finditer(arguments[0]):
            yield helper, _normalised(address.group(2)), arguments[1:]


def _addresses(sources: Iterable[tuple[str, str]]) -> set[tuple[str, str]]:
    found = set()
    for name, text in sources:
        found |= {(name, _normalised(match.group(2))) for match in _ADDRESS.finditer(text)}
        found |= {(name, address) for _, address, _ in _passed(text)}
    return found


def _calls(sources: Iterable[tuple[str, str]]) -> set[tuple[str, str, str]]:
    """``(source, address, methods)`` of every call whose method is written too."""
    return {
        (name, address, " ".join(sorted(methods)))
        for name, text in sources
        for helper, address, options in _passed(text)
        if (methods := _methods(helper, options))
    }


ADDRESSES = sorted(_addresses(_sources()))
CALLS = sorted(_calls(_sources()))


def test_the_scan_finds_addresses_and_calls() -> None:
    assert len(ADDRESSES) > 150
    assert len({methods for _, _, methods in CALLS}) > 4


def test_the_scan_reads_an_address_that_lost_its_prefix_and_the_method_of_a_helper() -> None:
    written = [
        ("page.tsx", 'await fetch("/admin/budgets");'),
        ("lib.ts", 'await sendJson<Limit>(`/admin/spend-limits/${id}`, "PATCH", body);'),
        ("panel.tsx", 'send(`/v1/admin/sandboxes/${box.id}`, "PUT", { is_default: true })'),
        ("store.ts", "await postOnce(`/v1/sessions/${id}`, body);"),
    ]

    assert {("page.tsx", "/admin/budgets"), ("lib.ts", "/admin/spend-limits/X")} <= _addresses(
        written
    )
    assert {
        ("panel.tsx", "/v1/admin/sandboxes/X", "PUT"),
        ("store.ts", "/v1/sessions/X", "POST"),
    } <= _calls(written)


@pytest.mark.parametrize(("source", "address"), ADDRESSES)
def test_every_address_is_served_by_the_backend(source: str, address: str) -> None:
    assert any(path.match(address) for path, _ in ROUTES), (
        f"{source} names {address}, which no route serves"
    )


@pytest.mark.parametrize(("source", "address", "methods"), CALLS)
def test_every_call_uses_a_method_its_route_answers(
    source: str, address: str, methods: str
) -> None:
    answered = {method for path, served in ROUTES if path.match(address) for method in served}
    assert answered & set(methods.split()), (
        f"{source} calls {methods} {address}, which answers {sorted(answered)}"
    )
