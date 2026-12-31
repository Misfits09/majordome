"""Package boundaries are enforced, not just agreed on.

* Applications may import packages; packages never import an application (``api``).
* ``specifications`` (the shared contracts) imports no workspace package at all.
* The package dependency graph has no cycles.
* Inside the API, ``routers`` use ``turns`` and ``services``, and ``turns`` use ``services``; the
  modules that still go the other way are listed, and the list only shrinks.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

PACKAGES = {
    "agent_core": "packages/agent-core/src/agent_core",
    "chat_bridges": "packages/chat-bridges/src/chat_bridges",
    "config_engine": "packages/config-engine/src/config_engine",
    "git_engine": "packages/git-engine/src/git_engine",
    "llm_gateway": "packages/llm-gateway/src/llm_gateway",
    "majordome_runner": "packages/harness-runner/src/majordome_runner",
    "mcp_runner": "packages/mcp-runner/src/mcp_runner",
    "sandbox_driver": "packages/sandbox-driver/src/sandbox_driver",
    "slack_assistant": "packages/slack-assistant/src/slack_assistant",
}
CONTRACTS = {"specifications": "specifications"}
APPLICATIONS = {"api": "apps/api/src/api"}

# What each layer of the API may not import. ``turns`` is above ``services``.
ABOVE = {
    "services": ("turns", "sockets", "routers", "bootstrap", "main"),
    "turns": ("sockets", "routers", "bootstrap", "main"),
}
# Modules that import the layer above them today. Remove a line when its import goes; new code
# takes what it needs as an argument, or moves to the layer it belongs to.
UPWARD_TODAY = {
    "services/accepted_turns.py": {"turns"},
    "services/cluster.py": {"turns"},
    "services/github_events.py": {"turns"},
    "services/harness/launch.py": {"turns"},
    "services/input_requests.py": {"turns"},
    "services/live/lifecycle.py": {"turns"},
    "services/memory.py": {"turns"},
    "services/merge_conflicts.py": {"turns"},
    "services/metrics.py": {"turns"},
    "services/mission_alerts.py": {"turns"},
    "services/mission_delivery.py": {"turns"},
    "services/mission_runs.py": {"turns"},
    "services/mission_sessions.py": {"turns"},
    "services/plan_approval.py": {"turns"},
    "services/queued_messages.py": {"turns"},
    "services/session_purge.py": {"turns"},
    "services/slack_routing.py": {"turns"},
    "turns/shared.py": {"bootstrap"},
}


def _imported_modules(source: Path) -> set[str]:
    """Every absolute import of a file, wherever it stands in it, ``from a import b`` as ``a.b``."""
    modules: set[str] = set()
    for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.update(f"{node.module}.{alias.name}" for alias in node.names)
    return modules


def _imported_roots(directory: str) -> set[str]:
    return {
        module.split(".")[0]
        for source in (ROOT / directory).rglob("*.py")
        for module in _imported_modules(source)
    }


def _graph() -> dict[str, set[str]]:
    known = {*PACKAGES, *CONTRACTS, *APPLICATIONS}
    return {
        name: _imported_roots(directory) & known - {name}
        for name, directory in {**PACKAGES, **CONTRACTS}.items()
    }


def test_no_package_imports_an_application() -> None:
    offenders = {
        name: sorted(deps & set(APPLICATIONS))
        for name, deps in _graph().items()
        if deps & set(APPLICATIONS)
    }
    assert not offenders, f"packages must not import applications: {offenders}"


def test_the_shared_contracts_import_no_workspace_package() -> None:
    assert _graph()["specifications"] == set()


def test_the_members_runner_needs_nothing_of_the_platform() -> None:
    """It is installed alone on a member's machine."""
    assert _graph()["majordome_runner"] == set()


def test_a_layer_of_the_api_does_not_import_the_one_above_it() -> None:
    api = ROOT / APPLICATIONS["api"]
    upward: dict[str, set[str]] = {}
    for layer, above in ABOVE.items():
        for source in (api / layer).rglob("*.py"):
            parts = [m.split(".") for m in _imported_modules(source) if m.startswith("api.")]
            if found := {part[1] for part in parts} & set(above):
                upward[source.relative_to(api).as_posix()] = found
    assert upward == UPWARD_TODAY


def test_the_package_dependency_graph_has_no_cycles() -> None:
    graph = _graph()
    state: dict[str, str] = {}
    path: list[str] = []

    def visit(name: str) -> list[str] | None:
        if state.get(name) == "done":
            return None
        if state.get(name) == "visiting":
            return [*path[path.index(name) :], name]
        state[name] = "visiting"
        path.append(name)
        for dependency in sorted(graph.get(name, ())):
            if cycle := visit(dependency):
                return cycle
        path.pop()
        state[name] = "done"
        return None

    for node in sorted(graph):
        cycle = visit(node)
        assert cycle is None, f"import cycle between packages: {' -> '.join(cycle or [])}"
