"""How a tool call ended, read from how the platform begins its result.

A call's status and exit code are written by the platform's own tools at the head of the result.
Words further down are the command's or the file's: a passing run prints "0 failed", and login
code says "unauthorized".
"""

from __future__ import annotations

import re

SHELL_TOOLS = frozenset({"bash_exec", "process_start", "repo_foreach"})
# Lines the platform puts before a result, which are not the result.
_PREAMBLE = re.compile(
    r"\A(?:\s*\[(?:Setup of [^\n]* ran \(\d+ s\)|Platform Guidance: [^\n]*)\]\n)+"
)
# The call never ran: refused, rejected or broken before its command started.
_NOT_RUN = (
    "Blocked",
    "Not run:",
    "Denied",
    "Rejected:",
    "[Setup of ",
    "Failed to ",
    "Tool execution failed",
    "Tool execution error",
    "MCP tool error:",
)
# A verdict line of a verification or package tool, and a repository loop's section.
_VERDICT = re.compile(r"\A\[[^\]\n]+\] [^\n]*\bFAILED \(exit (\d+)\)")
_SECTION = re.compile(r"^=== .* \(exit ([1-9]\d*)\) ===$", re.MULTILINE)
_SHELL_EXIT = re.compile(r"\ACommand failed with exit code (-?\d+)")
_TIMED_OUT = ("Command timed out after ", "Tool execution timed out")


def _body(output: str) -> str:
    return _PREAMBLE.sub("", output).lstrip()


def refused(name: str, output: str) -> bool:
    """Whether nothing ran, so the result says nothing about the work."""
    body = _body(output)
    if body.startswith(_NOT_RUN):
        return True
    # A shell's successful output is whatever the command printed, "Error:" included.
    if name in SHELL_TOOLS:
        return body.startswith("Error: Sandbox")
    return re.match(r"Error\b", body) is not None


def exit_code(name: str, output: str) -> int:
    """The exit status a command's result reports; 0 when it reports none."""
    body = _body(output)
    found = _SHELL_EXIT.match(body) or _VERDICT.match(body)
    if found is None and name == "repo_foreach":
        found = _SECTION.search(body)
    if found:
        return int(found.group(1))
    return 1 if body.startswith(_TIMED_OUT) else 0


def call_failed(name: str, output: str) -> bool:
    return exit_code(name, output) != 0 or refused(name, output)
