"""Code search: where a symbol is defined, read from the whole repository as it is now.

Definitions are found by ``rg`` (or ``grep``) over declaration patterns: exact, free, never
stale and not limited to the files an index holds. Only a query with no definition falls back on
the lines that mention it, with whatever the semantic index adds (``related``).
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from agent_core.tools.clamp import clamp_output
from agent_core.tools.globbing import capped_matches, search_command, search_from
from agent_core.tools.globbing import sh_quote as _sh_quote
from specifications.interfaces.sandbox import SandboxDriverProtocol

MAX_LINE_CHARS = 300
# Folders whose copies of a symbol are not the project's definition of it.
_VENDORED = ("node_modules", ".venv", "vendor", "dist")

_MODIFIERS = (
    r"((export|default|public|private|protected|internal|static|abstract|final|sealed|async"
    r"|override|unsafe|const|extern|declare|data|open|suspend|inline|virtual|readonly"
    r"|pub(\([a-z]+\))?)[[:space:]]+)*"
)
_KEYWORDS = (
    r"(def|class|function\*?|fn|func|struct|enum|trait|interface|type|module|mod|record|object"
    r"|fun|const|let|var|static|namespace|protocol|extension)"
)
# Each ends where the symbol's name goes.
_BEFORE_NAME: tuple[str, ...] = (
    rf"^[[:space:]]*{_MODIFIERS}{_KEYWORDS}[[:space:]]+(self\.)?",
    r"^func[[:space:]]*\([^)]*\)[[:space:]]*",  # a Go method
    r"^[[:space:]]*CREATE[[:space:]]+(OR[[:space:]]+REPLACE[[:space:]]+)?"
    r"(TABLE|VIEW|FUNCTION|TYPE|INDEX|PROCEDURE|TRIGGER)[[:space:]]+"
    r"(IF[[:space:]]+NOT[[:space:]]+EXISTS[[:space:]]+)?([A-Za-z0-9_]+\.)?",
)
# Each surrounds the name: a module-level value, a method or C-like function, a function property.
_AROUND_NAME: tuple[tuple[str, str], ...] = (
    (r"^(export[[:space:]]+)?", r"[[:space:]]*(:[^=]*)?=([^=>]|$)"),
    (
        rf"^[[:space:]]*{_MODIFIERS}([A-Za-z_][A-Za-z0-9_<>,.:]*(\[\])?[*&]*[[:space:]]+[*&]*)?",
        r"[[:space:]]*(<[^>]*>)?\([^;]*\)?[[:space:]]*(:[^=;{]*)?\{[[:space:]]*$",
    ),
    (
        r"^[[:space:]]*",
        r"[[:space:]]*[:=][[:space:]]*(async[[:space:]]*)?(function|\([^)]*\)[[:space:]]*=>)",
    ),
)
# What reads like ``type name(...) {`` but declares nothing.
_NOT_A_DECLARATION = re.compile(r"^\s*(return|await|new|else|yield|throw|if|while|for|switch)\b")
# A call whose line ends by opening its callback or object argument.
_CALL_OPENING_A_BLOCK = re.compile(
    r"^\s*[\w$.]+(<[^>]*>)?\(.*(=>|,|[(,]\s*(async\s+)?function\b[^()]*\([^()]*\))\s*\{\s*$"
)
_LEADING_KEYWORD = re.compile(
    r"^(?:(?:async|export|pub)\s+)*(?:def|class|function|func|fn|type|interface|struct|enum)\s+"
)
_DOTTED = re.compile(r"^[\w$]+(?:(?:\.|::|#)[\w$]+)+$")
_IDENTIFIER = re.compile(r"[A-Za-z_$][\w$]*")
_ERE_SPECIAL = re.compile(r"([.^$*+?()\[\]{}|\\])")

Related = Callable[[], Awaitable[str]]


@dataclass(frozen=True)
class Where:
    """What a search is run on."""

    driver: SandboxDriverProtocol
    session_id: str
    path: str
    file_glob: str | None
    limit: int


def symbol_words(query: str) -> list[str]:
    """The name a query asks for: ``class Foo`` is ``Foo``, ``Pay.charge`` is ``charge``; several
    words are the parts of one name. Empty when the query is not about a name."""
    text = _LEADING_KEYWORD.sub("", query.strip()).removesuffix("()")
    if _DOTTED.match(text):
        text = re.split(r"\.|::|#", text)[-1]
    words = text.split()
    return words if words and all(_IDENTIFIER.fullmatch(word) for word in words) else []


def definition_pattern(words: list[str], *, exact: bool) -> str:
    """An extended regular expression for the declarations of a name (``exact``) or of a name
    that holds these words."""
    escaped = [_ERE_SPECIAL.sub(r"\\\1", word) for word in words]
    name = r"[A-Za-z0-9_$]*".join(escaped)
    if not exact:
        name = rf"[A-Za-z0-9_$]*{name}[A-Za-z0-9_$]*"
    end = r"([^A-Za-z0-9_$]|$)"
    before = [f"{head}{name}{end}" for head in _BEFORE_NAME]
    around = [f"{head}{name}{tail}" for head, tail in _AROUND_NAME]
    return "|".join([*before, *around])


async def find_lines(
    where: Where, pattern: str, keep: int, *, ignore_case: bool = True
) -> list[str]:
    """Up to ``keep`` matching ``path:line:text`` lines, vendored copies left out."""

    async def search(glob: str | None) -> str:
        case = ["-i"] if ignore_case else []
        found = search_command(
            [
                "--line-number",
                "--no-heading",
                "--with-filename",
                "--color=never",
                "--sort=path",
                *case,
            ],
            ["-nHI", "-E", *case],
            _sh_quote(pattern),
            where.path,
            glob,
        )
        skipped = [name for name in _VENDORED if name not in where.path.split("/")]
        excluded = _sh_quote(rf"^([^:]*/)?({'|'.join(map(re.escape, skipped))})/|^[^:]*\.min\.js:")
        command = f"{{ {found}; }} 2>/dev/null | grep -vE {excluded} | head -n {keep}"
        result = await where.driver.exec_command(
            session_id=where.session_id, command=command, timeout_seconds=60
        )
        return (result.stdout or "").strip()

    output = await search_from(search, where.path, where.file_glob)
    return output.splitlines()


def _is_note(line: str) -> bool:
    return line.startswith("[")


def _exact_case_first(lines: list[str], words: list[str]) -> list[str]:
    name = words[0] if len(words) == 1 else ""
    exactly = re.compile(rf"(?<![\w$]){re.escape(name)}(?![\w$])")
    return sorted(lines, key=lambda line: (_is_note(line), not (name and exactly.search(line))))


def _declarations(lines: list[str]) -> list[str]:
    return [
        line
        for line in lines
        if _is_note(line)
        or not any(
            unlike.match(line.split(":", 2)[-1])
            for unlike in (_NOT_A_DECLARATION, _CALL_OPENING_A_BLOCK)
        )
    ]


async def _definitions(where: Where, words: list[str]) -> list[str]:
    """Definitions of the name itself first, then of names that hold it."""
    exact = await find_lines(where, definition_pattern(words, exact=True), where.limit + 1)
    found = _exact_case_first(_declarations(exact), words)
    if len(found) <= where.limit:
        partial = await find_lines(where, definition_pattern(words, exact=False), where.limit * 2)
        found += [line for line in _declarations(partial) if line not in found]
    return found


def _shown(lines: list[str], limit: int) -> str:
    """The lines a result carries: each short, the whole within the limit and the budget."""
    notes = [line for line in lines if _is_note(line)]
    matches = [line[:MAX_LINE_CHARS] for line in lines if not _is_note(line)]
    body = capped_matches("\n".join(matches), limit, 500)
    return clamp_output("\n".join([body, *dict.fromkeys(notes)]))


async def search_code(
    driver: SandboxDriverProtocol,
    session_id: str,
    query: str,
    path: str = ".",
    file_glob: str | None = None,
    max_results: int = 100,
    related: Related | None = None,
) -> str:
    """Where ``query`` is defined; without a definition, what mentions it or comes close."""
    where = Where(driver, session_id, path, file_glob, max(1, min(max_results, 500)))
    words = symbol_words(query)
    if words and (found := await _definitions(where, words)):
        return f"Definitions:\n{_shown(found, where.limit)}"

    literal = _ERE_SPECIAL.sub(r"\\\1", query.strip())
    mentions = await find_lines(where, literal, where.limit + 1)
    sections = [f"No definition of {query!r} found under {path!r}."]
    if mentions:
        sections = [f"{sections[0]} Lines that mention it:\n{_shown(mentions, where.limit)}"]
    if related is not None and (more := await related()):
        sections.append(more)
    return "\n\n".join(sections)
