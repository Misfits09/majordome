"""The CLIs' tools as the platform names and gates them."""

from agent_core.harness.cli_tools import (
    bridge_tool_name,
    claude_display,
    claude_gate,
    codex_gate,
    exposed_tool_name,
)


def test_claude_tools_map_onto_platform_tools() -> None:
    assert claude_display("Bash", {"command": "ls"}).name == "bash_exec"
    edit = claude_display("Edit", {"file_path": "/w/a.py", "old_string": "a", "new_string": "b"})
    assert edit.name == "file_edit" and edit.arguments["path"] == "/w/a.py"
    assert claude_display("mcp__majordome__git_push", {}).name == "git_push"
    assert (
        claude_display("mcp__majordome__linear__create_issue", {}).name
        == "mcp__linear__create_issue"
    )


def test_reads_and_bridge_calls_are_not_gated_twice() -> None:
    assert claude_gate("Read", {"file_path": "x"}) is None
    assert claude_gate("mcp__majordome__git_push", {}) is None
    assert claude_gate("Bash", {"command": "rm -rf /"}).name == "bash_exec"  # type: ignore[union-attr]
    unknown = claude_gate("SomethingNew", {})
    assert unknown is not None and unknown.name == "cli:SomethingNew"


def test_codex_requests_map_onto_commands_and_patches() -> None:
    assert codex_gate("command", {"command": ["git", "push"]}).arguments["command"] == "git push"
    assert codex_gate("file_change", {"changes": {"a": 1}}).name == "apply_patch"


def test_mcp_names_round_trip_through_the_bridge() -> None:
    assert exposed_tool_name("mcp__linear__create_issue") == "linear__create_issue"
    assert bridge_tool_name("linear__create_issue") == "mcp__linear__create_issue"
    assert bridge_tool_name("git_push") == "git_push"
