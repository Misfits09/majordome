"""File globs and searches, matched on whole paths."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable

from sandbox_driver.workspace import WORKSPACE

# What means something in an extended regular expression and must be escaped to be read as is.
_SPECIAL = frozenset(".^$*+?()[]{}|\\")


def sh_quote(value: str) -> str:
    """POSIX-quote a string for safe interpolation inside a single-quoted shell literal."""
    return "'" + value.replace("'", "'\\''") + "'"


def _braces(pattern: str) -> set[int]:
    """The positions of the ``{`` and ``}`` that pair up; any other brace is an ordinary one."""
    opened: list[int] = []
    paired: set[int] = set()
    unescaped = re.sub(r"\\.", "  ", pattern)
    for index, char in enumerate(unescaped):
        if char == "{":
            opened.append(index)
        elif char == "}" and opened:
            paired.update((opened.pop(), index))
    return paired


def _stars(pattern: str, start: int) -> tuple[str, int]:
    """``*`` stays in one folder; ``**`` alone between separators crosses any number of them."""
    end = start
    while end < len(pattern) and pattern[end] == "*":
        end += 1
    alone = (start == 0 or pattern[start - 1] in "/{,") and (
        end == len(pattern) or pattern[end] in "/,}"
    )
    if end - start < 2 or not alone:
        return "[^/]*", end
    if pattern[end : end + 1] == "/":
        return "([^/]*/)*", end + 1
    return ".*", end


def _literal(text: str) -> str:
    return "".join(f"\\{char}" if char in _SPECIAL else char for char in text)


def _set_regex(body: str) -> str | None:
    """``abc``, ``a-z``, ``!abc`` as a set of characters; None when it is not one (``user-id``
    runs backwards from ``r`` to ``i``, which ``grep`` and ``rg`` refuse)."""
    negated = body[0] in "!^"
    chars = body[1:] if negated else body
    if not chars or any(first > last for first, last in re.findall(r"(?s)(.)-(.)", chars)):
        return None
    if re.search(r"\[[.:=]", chars):
        # ``[.``, ``[:`` and ``[=`` open a named class in an extended regular expression.
        chars = chars.replace("[", "") + "["
    return f"[^/{chars}]" if negated else f"[{chars}]"


def _class(pattern: str, start: int) -> tuple[str, int]:
    """``[abc]``, ``[a-z]``, ``[!abc]``; an unclosed bracket is an ordinary one.

    The same text written out matches too: web frameworks name folders ``[id]`` and
    ``[...slug]``, and a pattern copied from such a path means the folder.
    """
    end = pattern.find("]", start + 2)
    if end < 0:
        return "\\[", start + 1
    written = _literal(pattern[start : end + 1])
    one_of = _set_regex(pattern[start + 1 : end])
    return (f"({one_of}|{written})" if one_of else written), end + 1


def _whole_path(folder: str) -> str:
    """``folder`` as the start of a path; one relative to the current folder starts there."""
    return "/".join(["", *(part for part in folder.split("/") if part not in ("", "."))])


def whole_path_globs(pattern: str, folder: str) -> list[str]:
    """The globs that say, of whole paths (each starts with ``/``), what ``pattern`` says of the
    files of ``folder``.

    A name, or what follows ``**/``, is found at any depth. A pattern that names folders starts
    at ``folder``. When it spells out the way to ``folder`` (``/workspace/repo/src/*.ts`` or
    ``repo/src/*.ts`` in ``/workspace/repo``) it is that path too, since ``repo`` may hold a
    ``repo``.
    """
    sign = "!" if pattern.startswith("!") else ""
    bare = pattern.removeprefix("!").removeprefix("./")
    if "/" not in bare or bare.startswith("**/"):
        return [sign + bare]
    whole = _whole_path(folder)
    rest = bare.removeprefix("/")
    globs = [re.sub(r"([\\*?\[\]{}])", r"\\\1", whole) + f"/{rest}"]
    start = WORKSPACE if folder.startswith("/") and not bare.startswith("/") else ""
    if f"{whole}/".startswith(f"{start}/{rest.split('/')[0]}/"):
        globs.append(f"{start}/{rest}")
    return [sign + each for each in dict.fromkeys(globs)]


def any_depth(pattern: str, folder: str) -> str | None:
    """``src/*.ts`` as found in any folder, for when it was asked from the one that holds the
    repository; None when it already is, or names a whole path."""
    if pattern.startswith("/") or not whole_path_globs(pattern, folder)[0].startswith("/"):
        return None
    return "**/" + pattern.removeprefix("./")


def glob_to_regex(pattern: str) -> str:
    """An extended regular expression for one of :func:`whole_path_globs`."""
    start = "^" if pattern.startswith("/") else "(^|/)"
    paired = _braces(pattern)
    out: list[str] = []
    index = depth = 0
    while index < len(pattern):
        char = pattern[index]
        step = index + 1
        if char == "*":
            piece, step = _stars(pattern, index)
        elif char == "?":
            piece = "[^/]"
        elif char == "[":
            piece, step = _class(pattern, index)
        elif char == "\\" and step < len(pattern):
            piece, step = _literal(pattern[step]), step + 1
        elif index in paired:
            depth += 1 if char == "{" else -1
            piece = "(" if char == "{" else ")"
        elif char == "," and depth:
            piece = "|"
        else:
            piece = _literal(char)
        out.append(piece)
        index = step
    return start + "".join(out) + "$"


def rg_globs(file_glob: str, folder: str) -> list[str]:
    """``rg``'s flags for a file filter in ``folder``; ``rg`` must start where whole paths do."""
    return [flag for each in whole_path_globs(file_glob, folder) for flag in _rg_glob(each)]


def _rg_glob(file_glob: str) -> list[str]:
    """``rg``'s flags for one glob, which also matches a folder named ``[id]``: ``rg`` alone
    reads the brackets as a set of characters, and stops on ``[user-id]``."""
    written = re.sub(r"\\.|[\[\]]", lambda m: m[0] if m[0][1:] else f"\\{m[0]}", file_glob)
    bodies = re.findall(r"\[(.[^\]]*)\]", re.sub(r"\\.", "", file_glob))
    as_sets = [file_glob] if all(_set_regex(body) for body in bodies) else []
    globs = dict.fromkeys([*as_sets, written])
    return [flag for each in globs for flag in ("-g", sh_quote(each))]


def matching(folder: str, listing: str, globs: list[str]) -> str:
    """The files that ``listing``, run inside ``folder``, prints and one of ``globs`` (whole-path
    ones) matches; with ``!`` globs, those none matches. A ``folder`` that is a file is that file."""
    path = _whole_path(folder)
    whole = re.sub(r"([\\|&])", r"\\\1", path)
    regex = "|".join(glob_to_regex(each.removeprefix("!")) for each in globs)
    negated = globs[0].startswith("!")
    command = (
        f"(if [ -f {sh_quote(folder)} ]; then printf '%s\\n' {sh_quote(path)}; "
        f"else (cd {sh_quote(folder)} && {listing}) | sed -e 's|^\\./||' "
        f"-e {sh_quote(f's|^|{whole}/|')}; fi) | grep {'-vE' if negated else '-E'} {sh_quote(regex)}"
    )
    return command if folder.startswith("/") else f"{command} | sed 's|^/||'"


def rg_in(flags: list[str], pattern: str, path: str, file_glob: str | None) -> str:
    """``rg`` over ``path``, started where its globs are read from: ripgrep reads a glob that
    holds a ``/`` from the current folder, whatever the path it searches."""
    if not file_glob:
        return " ".join(["rg", *flags, "-e", pattern, sh_quote(path)])
    command = " ".join(["rg", *flags, *rg_globs(file_glob, path), "-e", pattern, sh_quote(path)])
    return f"(cd / && {command})" if path.startswith("/") else command


def _grep_in(flags: list[str], pattern: str, path: str, file_glob: str | None) -> str:
    """The ``grep`` fallback, over files listed first: BusyBox knows no ``--exclude-dir``, and
    ``--include`` only sees names and knows no braces."""
    grep = " ".join(["grep", *flags, "-e", pattern])
    without_git = "-name .git -prune -o -type f"
    if file_glob:
        files = matching(path, f"find . {without_git} -print", whole_path_globs(file_glob, path))
        files += " | tr '\\n' '\\0'"
    else:
        files = f"find -H {sh_quote(path)} {without_git} -print0"
    return (
        f"if [ -d {sh_quote(path)} ]; then {files} | xargs -0 -r {grep} -H --; "
        f"else {grep} {sh_quote(path)}; fi"
    )


def search_command(
    rg_flags: list[str], grep_flags: list[str], pattern: str, path: str, file_glob: str | None
) -> str:
    """A search of ``path`` for the quoted ``pattern``, by ``rg`` or by ``grep`` without it."""
    return (
        f"if command -v rg >/dev/null 2>&1; then {rg_in(rg_flags, pattern, path, file_glob)}; "
        f"else {_grep_in(grep_flags, pattern, path, file_glob)}; fi"
    )


def capped_matches(output: str, limit: int, most: int) -> str:
    """The first ``limit`` lines of a search that asked for one more, saying when there were."""
    lines = output.splitlines()
    if len(lines) <= limit:
        return output
    advice = (
        f"raise max_results (up to {most}) or narrow the search"
        if limit < most
        else ("narrow the search")
    )
    return "\n".join(lines[:limit]) + f"\n[stopped at {limit:,} lines, there are more: {advice}]"


async def search_from(
    search: Callable[[str | None], Awaitable[str]], path: str, file_glob: str | None
) -> str:
    """What ``search`` finds in the files ``file_glob`` names from ``path``, else in those it
    names from any folder below, with a note that says so."""
    if output := await search(file_glob):
        return output
    deeper = any_depth(file_glob, path) if file_glob else None
    if deeper and (output := await search(deeper)):
        return f"{output}\n[{file_glob} matched at any depth: nothing from {path!r} itself.]"
    return ""
