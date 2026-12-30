"""No function or class is defined that only the tests reach.

A test of such a function passes whatever the product does. A name the code mentions nowhere but
at its definition is one of these, unless a library calls it (decorated, or listed below).
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCES = ("apps/api/src/**/*.py", "packages/*/src/**/*.py", "specifications/**/*.py")
OTHER_CALLERS = ("scripts/**/*.py", "scripts/**/*.sh", "migrations/**/*.py", "deploy/**/*")

# Called by the library whose class they override.
HOOKS = {"handle_starttag", "handle_endtag", "handle_data", "readinto", "connect_unix_socket"}
# Seams the tests use: clearing in-memory state, or driving a fake.
FOR_TESTS = {
    "clear_role_cache",
    "reset_caches",
    "reset_memory",
    "reset_memory_feedback",
    "reset_memory_grants",
    "reset_memory_personas",
    "reset_memory_settings",
    "reset_memory_store",
    "reset_memory_subagents",
    "reset_memory_teams",
    "reset_memory_watches",
    "reset_memory_workspaces",
    "script_command",
    "file_snapshot",
}
# Known to be reached by tests alone. Remove one (moving its test to the live path) rather than
# add to this list.
STILL_UNUSED = {
    "HarnessQuotaWindowPayload",
    "RunningTurnPayload",
    "SessionEventCounterModel",
    "_resolve_identity",
    "_slack_whitelisted_tools",
    "bind_sandbox",
    "check_budget",
    "delete_artifacts",
    "execute_turn_background",
    "get_approval_decision",
    "get_question_answer",
    "get_session_state",
    "handle_webhook",
    "is_held",
    "next_fire_after",
    "resolve_destinations",
    "save_org_config",
    "save_team_config",
    "search_code_index",
    "set_approval_callback",
    "set_diff_callback",
    "set_ensure_sandbox_callback",
    "set_execute_skill_callback",
    "set_kb_search_callback",
    "set_plan_callback",
    "set_question_callback",
    "set_rename_callback",
    "set_state",
    "set_subagent_callback",
}


def _files(patterns: tuple[str, ...]) -> Iterator[Path]:
    for pattern in patterns:
        for path in ROOT.glob(pattern):
            if path.is_file() and not {"node_modules", "__pycache__"} & set(path.parts):
                yield path


def test_nothing_is_defined_for_the_tests_alone() -> None:
    words: Counter[str] = Counter()
    for path in _files(SOURCES + OTHER_CALLERS):
        words.update(re.findall(r"[A-Za-z_]\w*", path.read_text(errors="ignore")))
    definitions: Counter[str] = Counter()
    plain: set[str] = set()
    for path in _files(SOURCES):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                definitions[node.name] += 1
                if not node.decorator_list and not node.name.startswith("__"):
                    plain.add(node.name)
    unused = {name for name in plain if words[name] <= definitions[name]}

    listed = HOOKS | FOR_TESTS | STILL_UNUSED
    assert unused - listed == set(), "nothing calls these: delete them"
    assert listed - unused == set(), "no longer true: remove from the lists"


_WEB_DECLARATION = re.compile(
    r"^export (?:declare )?(?:async )?(?:const|let|function|interface|type|class|enum) "
    r"([A-Za-z_$][\w$]*)",
    re.MULTILINE,
)


def test_the_web_app_exports_nothing_that_is_never_named_again() -> None:
    web = ROOT / "apps" / "web"
    sources = [p for folder in ("src", "e2e") for p in (web / folder).rglob("*.ts*")]
    words: Counter[str] = Counter()
    for path in [*sources, *web.glob("*.ts")]:
        words.update(re.findall(r"[A-Za-z_$][\w$]*", path.read_text()))
    # Pages and the proxy are read by the framework; these folders only by the app itself.
    unused = {
        f"{path.relative_to(web)}: {name}"
        for folder in ("components", "lib", "types")
        for path in (web / "src" / folder).rglob("*.ts*")
        for name in _WEB_DECLARATION.findall(path.read_text())
        if words[name] <= 1
    }

    assert unused == set(), "nothing uses these: delete them"
