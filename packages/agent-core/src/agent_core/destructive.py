"""Whether a shell command wipes the workspace or the machine, which a person is asked about.

It reads the command as a shell would split it: quotes, option spellings, ``cd``, nested
``sh -c`` and ``find``. It catches accidents, not intent: a script, a variable or another
language can delete anything, and no reading of the command line can see it. Deliberately
narrow: only wide roots count, so deleting a build or dependency folder stays ordinary work.
"""

from __future__ import annotations

import itertools
import posixpath
import re
import shlex
from collections.abc import Iterable

WORKSPACE = "/workspace"
_HOME = "~"
_WIDE_ROOTS = frozenset({"/", WORKSPACE, _HOME, "/root", "/home", "/usr", "/etc", "/var"})
_HOME_OF_SOMEONE = re.compile(r"\A/home/[^/]+\Z")
_EVERYTHING_GLOBS = frozenset({"*", ".*", "**", "{*,.*}", "{.*,*}", ".[!.]*", "..?*", ".??*"})
_HARMLESS_DEVICES = (
    "/dev/null",
    "/dev/zero",
    "/dev/stdout",
    "/dev/stderr",
    "/dev/fd/",
    "/dev/shm/",
)
_SEPARATORS = frozenset(";&|()\n")
_SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ash", "ksh"})
# Named beside a here-document, they run it as a script.
_SCRIPT_READERS = _SHELLS | {"su", "ssh"}
# The commands this module reads, besides ``mkfs``.
_READ = _SHELLS | {"cd", "pushd", "rm", "find", "dd", "eval", "su"}
# Shell words the command follows directly.
_KEYWORDS = frozenset({"if", "then", "elif", "else", "while", "until", "do", "{", "!"})
# Programs that run the command following them, after options of their own.
_WRAPPERS = frozenset(
    {"sudo", "doas", "env", "command", "exec", "nice", "nohup", "time", "timeout", "xargs",
     "builtin", "setsid", "stdbuf", "ionice", "flock", "busybox"}
)  # fmt: skip
_ASSIGNMENT = re.compile(r"\A[A-Za-z_]\w*=")
# A ``find`` that picks what it deletes by one of these is a cleanup, unless the pick is negated.
_SELECTIVE = frozenset(
    {"-name", "-iname", "-path", "-ipath", "-regex", "-iregex", "-newer", "-mtime", "-mmin",
     "-ctime", "-atime", "-size", "-empty", "-user", "-group", "-perm", "-samefile", "-links"}
)  # fmt: skip
_HEREDOC_BODY = re.compile(r"(<<-?\s*(['\"]?)(\w+)\2[^\n]*\n).*?^\s*\3\s*$", re.DOTALL | re.M)
# Quotes and escapes are matched first: a ``#`` inside them, or inside a word, is no comment.
_COMMENT = re.compile(r"""(\\.|'[^']*'|"(?:\\.|[^"\\])*")|(?<![^\s;&|()<>])#[^\n]*""", re.DOTALL)
_MAX_DEPTH = 3


def _tokens(line: str) -> list[str]:
    lexer = shlex.shlex(line, posix=True, punctuation_chars="();<>|&\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    # shlex ends a comment past its newline, which joins two commands: see ``_COMMENT``.
    lexer.commenters = ""
    return list(lexer)


def _heredoc(match: re.Match[str]) -> str:
    """A here-document is data for its command, unless a shell reads it as a script."""
    opening = match.string[match.string.rfind("\n", 0, match.start()) + 1 : match.end(1)]
    words = re.split(r"[\s;&|()<>]+", opening)
    script = any(posixpath.basename(word) in _SCRIPT_READERS for word in words)
    return match[0] if script else match[1]


def _split(command: str) -> list[str]:
    command = _HEREDOC_BODY.sub(_heredoc, command.replace("\\\n", " "))
    command = _COMMENT.sub(lambda match: match[1] or "", command)
    try:
        return _tokens(command)
    except ValueError:
        # An unbalanced quote: read what can be read, line by line.
        tokens: list[str] = []
        for line in command.splitlines():
            try:
                tokens += [*_tokens(line), "\n"]
            except ValueError:
                tokens += [*line.split(), "\n"]
        return tokens


def _resolve(target: str, cwd: str | None) -> str | None:
    """The absolute path (``~`` for the home) a word names, or ``None`` when it cannot be told."""
    path = target.replace("${HOME}", _HOME).replace("$HOME", _HOME)
    path = path.replace("${PWD}", ".").replace("$PWD", ".")
    if path.startswith("$") or path.startswith("`"):
        return None
    if path != _HOME and not path.startswith((f"{_HOME}/", "/")):
        if cwd is None:
            return None
        path = f"{cwd}/{path}"
    normal = posixpath.normpath(path)
    return "/" + normal.lstrip("/") if normal.startswith("/") else normal


def _wide(target: str, cwd: str | None) -> bool:
    """Whether deleting ``target`` recursively takes a whole root with it."""
    parts = target.rstrip("/").split("/") if target != "/" else ["", ""]
    while len(parts) > 1 and parts[-1] in _EVERYTHING_GLOBS:
        parts = parts[:-1]
    if parts == [""]:
        base = "/"
    elif len(parts) == 1 and parts[0] in _EVERYTHING_GLOBS:
        base = "."
    else:
        base = "/".join(parts)
    resolved = _resolve(base, cwd)
    if resolved is None:
        return False
    return resolved in _WIDE_ROOTS or _HOME_OF_SOMEONE.match(resolved) is not None


def _rm_wipes(arguments: list[str], cwd: str | None) -> bool:
    recursive, targets, options_over = False, [], False
    for word in arguments:
        if options_over or not word.startswith("-") or word == "-":
            targets.append(word)
        elif word == "--":
            options_over = True
        elif word == "--recursive" or (not word.startswith("--") and set("rR") & set(word)):
            recursive = True
    # ``rm`` refuses to remove ``.`` itself, so that spelling deletes nothing.
    return recursive and any(t not in (".", "./") and _wide(t, cwd) for t in targets)


def _find_roots(arguments: list[str]) -> list[str]:
    roots: list[str] = []
    for word in arguments:
        if word in ("-H", "-L", "-P"):
            continue
        if word.startswith("-") or word in ("!", "(", "\\("):
            break
        roots.append(word)
    return roots or ["."]


def _find_takes_all(arguments: list[str], cwd: str | None) -> bool:
    """Whether a ``find`` walks a wide root and picks nothing in particular from it."""
    negated = False
    for word in arguments:
        if word in _SELECTIVE and not negated:
            return False
        negated = word in ("!", "-not")
    return any(_wide(root, cwd) for root in _find_roots(arguments))


def _find_deletes(arguments: list[str]) -> bool:
    if "-delete" in arguments:
        return True
    return any(
        word in ("-exec", "-execdir") and posixpath.basename(following) == "rm"
        for word, following in itertools.pairwise(arguments)
    )


def _unwrap(words: list[str]) -> tuple[list[str], bool]:
    """The command behind assignments and wrappers, and whether ``xargs`` feeds it."""
    fed, wrapped = False, False
    for index, word in enumerate(words):
        name = posixpath.basename(word)
        if name in _WRAPPERS:
            wrapped, fed = True, fed or name == "xargs"
        elif not (word in _KEYWORDS or _ASSIGNMENT.match(word)):
            # After a wrapper come its options and their values (``-u root``, ``-s KILL``,
            # ``-I {}``): the command is the first word this module reads.
            if not wrapped or name in _READ or name.startswith("mkfs"):
                return words[index:], fed
    return [], fed


class _Reader:
    """Follows one command line: where each of its commands runs and what it deletes."""

    def __init__(self, cwd: str | None, depth: int) -> None:
        self.cwd = cwd
        self.depth = depth
        # A ``find`` over a whole root was just piped on: ``xargs rm -r`` then deletes it all.
        self.listed_all = False

    def wipes(self, words: list[str]) -> bool:
        words, fed = _unwrap(words)
        if not words:
            return False
        name, arguments = posixpath.basename(words[0]), words[1:]
        if name in ("cd", "pushd"):
            self._change_folder(arguments)
            return False
        if name == "rm":
            return _rm_wipes(arguments, self.cwd) or (
                fed and self.listed_all and _rm_wipes([*arguments, "/"], self.cwd)
            )
        if name == "find":
            takes_all = _find_takes_all(arguments, self.cwd)
            self.listed_all = takes_all
            return takes_all and _find_deletes(arguments)
        if name.startswith("mkfs"):
            return True
        if name == "dd":
            return any(
                word.startswith("of=/dev/") and not word[3:].startswith(_HARMLESS_DEVICES)
                for word in arguments
            )
        return self._nested_wipes(name, arguments)

    def _nested_wipes(self, name: str, arguments: list[str]) -> bool:
        if self.depth >= _MAX_DEPTH:
            return False
        script = ""
        if name == "eval":
            script = " ".join(arguments)
        elif name in _SHELLS or name == "su":
            for flag, following in itertools.pairwise(arguments):
                if flag.startswith("-") and not flag.startswith("--") and "c" in flag:
                    script = following
                    break
        return bool(script) and wipes_workspace(script, self.cwd, self.depth + 1)

    def _change_folder(self, arguments: list[str]) -> None:
        targets = [word for word in arguments if not word.startswith("-")]
        if "-" in arguments:
            self.cwd = None
        else:
            self.cwd = _resolve(targets[0] if targets else _HOME, self.cwd)


def _commands(tokens: Iterable[str]) -> Iterable[tuple[str, list[str]]]:
    """``(separator before, words)`` of each simple command, redirections left out."""
    separator, redirected = "", False
    words: list[str] = []
    for token in tokens:
        if token and set(token) <= _SEPARATORS:
            yield separator, words
            separator, words = token, []
        elif token and set(token) <= set("<>&|") and set(token) & set("<>"):
            redirected = True
            continue
        elif not redirected:
            words.append(token)
        redirected = False
    yield separator, words


def wipes_workspace(command: str, cwd: str | None = WORKSPACE, depth: int = 0) -> bool:
    """Whether ``command``, run in ``cwd``, deletes a whole root or formats a device."""
    reader = _Reader(cwd, depth)
    folders: list[str | None] = []
    for separator, words in _commands(_split(command)):
        # ``(cd build && rm -rf *)``: the folder is the subshell's.
        for mark in separator:
            if mark == "(":
                folders.append(reader.cwd)
            elif mark == ")" and folders:
                reader.cwd = folders.pop()
        if separator.strip("()") not in ("", "|"):
            reader.listed_all = False
        if reader.wipes(words):
            return True
    return False
