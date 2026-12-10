"""External harnesses: the Claude Code and Codex CLIs as a turn's agent loop.

``HarnessEngine`` runs a turn through a CLI under the ``majordome-harness`` supervisor and speaks
the same ``AgentEvent``s as the native loop; ``claude`` and ``codex`` translate each CLI's
protocol; ``bridge`` serves the platform's tools to the CLI over MCP; ``cli_tools`` maps the
CLI's own tools onto the platform's permission classes. See
``specifications/interfaces/harness.py``.
"""
