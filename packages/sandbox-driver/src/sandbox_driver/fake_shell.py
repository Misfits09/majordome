"""What the fake sandbox understands of a shell command: enough to refuse what a shell refuses,
and to answer a program by its name rather than by a word found anywhere in the line."""

from __future__ import annotations

import posixpath
import shlex
from collections.abc import Callable

from specifications.interfaces.sandbox import ExecResult

_WORKSPACE = "/workspace"
# The folders of an image; the fake holds no files in them.
_SYSTEM_FOLDERS = frozenset(
    {"etc", "home", "mnt", "opt", "root", "run", "srv", "tmp", "usr", "var"}
)
_SEPARATORS = frozenset({"&&", "||", ";", "|", "&"})
# Wrappers that run the program named after them.
_WRAPPERS: tuple[tuple[str, ...], ...] = (
    ("uv", "run"),
    ("poetry", "run"),
    ("pnpm", "exec"),
    ("npx",),
    ("python", "-m"),
    ("python3", "-m"),
    ("env",),
    ("nice",),
)
# Segments that change nothing about which output a command line shows.
_AROUND = frozenset({"cd", "export", "set", "true", ":", "head", "tail", "tee", "sort", "cat"})

# Deterministic output for the programs the harness runs; the longer forms come first.
_CANNED: tuple[tuple[tuple[str, ...], ExecResult], ...] = (
    (("ruff", "format", "--check"), ExecResult(0, "42 files already formatted\n", "", 5)),
    (("ruff", "check"), ExecResult(0, "All checks passed!\n", "", 5)),
    (("mypy",), ExecResult(0, "Success: no issues found in 7 source files\n", "", 5)),
    (("pytest",), ExecResult(0, "===== 3 passed in 0.11s =====\n", "", 5)),
    (("npm", "test"), ExecResult(0, "Tests: 5 passed, 5 total\n", "", 5)),
    (
        ("git", "status"),
        ExecResult(0, "On branch main\nnothing to commit, working tree clean\n", "", 5),
    ),
    (("git", "rev-parse", "HEAD"), ExecResult(0, "a" * 40 + "\n", "", 5)),
    # The fake workspace is itself one repository (as `git status` above says).
    (("git", "rev-parse", "--show-toplevel"), ExecResult(0, f"{_WORKSPACE}\n", "", 5)),
    (("git", "rev-parse", "--git-dir"), ExecResult(0, ".git\n", "", 5)),
)
# The platform writing the sandbox's git gateway file.
_GATEWAY_FILE = "umask 077 && mkdir -p"
# The platform's own scripts, known by how they begin: a workspace of one clean repository.
_SCRIPTS: tuple[tuple[str, ExecResult], ...] = (
    ("prefix='majordome-checkpoint-'", ExecResult(0, f"{_WORKSPACE}\n", "", 5)),
    ("top=$(git rev-parse --show-toplevel", ExecResult(0, f"@root {_WORKSPACE}\n", "", 5)),
    # The git setup of a new sandbox: identity, gateway include, older versions' cleanup.
    ("git config --global user.name ", ExecResult(0, "", "", 1)),
)


def _words(command: str) -> list[str]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    return list(lexer)


def _segments(command: str) -> list[list[str]]:
    segments: list[list[str]] = [[]]
    for line in command.splitlines():
        for word in _words(line):
            if word in _SEPARATORS:
                segments.append([])
            else:
                segments[-1].append(word)
        segments.append([])
    return [segment for segment in segments if segment]


def shell_error(command: str, is_folder: Callable[[str], bool]) -> ExecResult | None:
    """The refusal of a line no shell would run: an open quote, or a ``cd`` to nowhere."""
    # A here-document holds text of any shape.
    if "<<" in command:
        return None
    # Lexed whole: a quoted argument may run over several lines.
    try:
        words = _words(command)
    except ValueError:
        message = "bash: syntax error: unexpected end of file\n"
        return ExecResult(2, "", message, 0)
    if len(words) > 2 and words[0] == "cd" and words[2] in ("&&", ";"):
        folder = posixpath.normpath(posixpath.join(_WORKSPACE, words[1]))
        inside = folder == _WORKSPACE or folder.startswith(f"{_WORKSPACE}/")
        system = folder == "/" or folder.split("/")[1] in _SYSTEM_FOLDERS
        if not system and "$" not in folder and not (inside and is_folder(folder)):
            return ExecResult(1, "", f"bash: cd: {words[1]}: No such file or directory\n", 0)
    return None


def _program(segment: list[str]) -> list[str]:
    """The segment without what only surrounds the program it runs."""
    words = list(segment)
    while words and "=" in words[0] and words[0].split("=", 1)[0].isidentifier():
        words = words[1:]
    if words[:1] == ["timeout"]:
        words = words[1:]
        while words and (words[0].startswith("-") or words[0][:1].isdigit()):
            words = words[1:]
    for wrapper in _WRAPPERS:
        if tuple(words[: len(wrapper)]) == wrapper:
            return _program(words[len(wrapper) :])
    if words[:1] == ["git"]:
        rest = words[1:]
        while rest[:1] in (["-C"], ["-c"]):
            rest = rest[2:]
        return ["git", *rest]
    return [posixpath.basename(words[0]), *words[1:]] if words else []


def canned_result(command: str) -> ExecResult | None:
    """The output of a line that runs known programs and nothing else; None otherwise."""
    if command.startswith(_GATEWAY_FILE):
        return ExecResult(0, "", "", 1)
    for beginning, result in _SCRIPTS:
        if command.startswith(beginning):
            return result
    try:
        segments = _segments(command)
    except ValueError:
        return None
    found: ExecResult | None = None
    for segment in segments:
        program = _program(segment)
        answer = next(
            (result for name, result in _CANNED if tuple(program[: len(name)]) == name), None
        )
        if answer is None and program[:1] and program[0] not in _AROUND | {"exit"}:
            return None
        found = found or answer
        # ``probe && exit 0; fallback``: the probe answers, so the fallback never runs.
        if found is not None and program[:1] == ["exit"]:
            break
    return found
