"""A command that wipes the workspace or the machine waits for a person, however it is spelled."""

from __future__ import annotations

import pytest
from agent_core.permissions import approval_needed

WIPES = [
    "rm -rf /workspace",
    'rm -rf "/workspace"',
    "rm -rf -- /workspace",
    "rm --recursive --force /workspace",
    "rm -fr //workspace/.",
    "rm -rf --no-preserve-root /",
    "rm -rf ${HOME}",
    "rm -rf ~/*",
    "sudo rm -rf /*",
    "cd /workspace && rm -rf *",
    "cd /workspace/api && cd .. && rm -rf ./* ./.*",
    "rm -rf /workspace/{*,.*} 2>/dev/null",
    "make clean; rm -r /workspace/*",
    "find /workspace -mindepth 1 -delete",
    "find . ! -name .git -exec rm -rf {} +",
    "find /workspace -mindepth 1 -maxdepth 1 | xargs rm -rf",
    "bash -lc 'rm -rf /workspace'",
    "cat <<'EOF' > notes\nit's fine\nEOF\nrm -rf /workspace",
    "mkfs.ext4 /dev/sda1",
    "dd if=/dev/zero of=/dev/sda",
    "ls  # look first\nrm -rf /workspace",
    "cd /workspace/api # that one\ncd ..\nrm -rf *",
    "echo a#b; rm -rf /workspace",
    "bash <<EOF\nrm -rf /workspace\nEOF",
    "cat <<'EOF' | sudo sh\nrm -rf /workspace\nEOF",
    "timeout -s KILL 10 rm -rf /workspace",
    "sudo -u root rm -rf /workspace",
    "env -u FOO rm -rf /workspace",
    "find /workspace -mindepth 1 | xargs -I {} rm -rf {}",
    "if rm -rf /workspace; then echo gone; fi",
    "flock /tmp/lock rm -rf /workspace",
]

ORDINARY = [
    "rm -rf build",
    "rm -rf ./dist node_modules",
    "rm -rf /workspace/api/node_modules",
    "rm -rf build/* > /dev/null",
    "rm -rf /tmp/*",
    "cd /workspace/api && rm -rf *",
    "(cd build && rm -rf *); ls",
    'rm -rf "$BUILD_DIR"/*',
    "find . -name '*.pyc' -delete",
    "find /workspace -type d -name __pycache__ -exec rm -rf {} +",
    "find . -type f | grep x",
    "dd if=/dev/urandom of=/dev/null count=1",
    "echo 'rm -rf /workspace'",
    'git commit -m "stop doing rm -rf /"',
    "ls # then rm -rf /workspace",
    "cat > clean.sh <<EOF\nrm -rf /workspace\nEOF",
    "sudo -u root rm -rf build",
    "timeout -s KILL 10 npm run build",
]


@pytest.mark.parametrize("command", WIPES)
def test_a_wipe_is_critical_in_auto_mode(command: str) -> None:
    need = approval_needed("auto", "bash_exec", {"command": command})

    assert need is not None and need.risk_level == "critical"


@pytest.mark.parametrize("command", ORDINARY)
def test_ordinary_cleaning_does_not_wait(command: str) -> None:
    assert approval_needed("auto", "bash_exec", {"command": command}) is None


@pytest.mark.parametrize(
    ("tool", "arguments", "repository"),
    [
        ("run_tests", {"command": "rm -rf /workspace"}, ""),
        ("build", {"command": "rm -rf .."}, "api"),
        ("lint", {"command": "rm -rf /"}, ""),
        ("typecheck", {"command": "rm -rf ~"}, ""),
        ("process_start", {"command": "rm -rf *", "cwd": "/workspace"}, "/workspace/api"),
        ("repo_foreach", {"command": "rm -rf *"}, "/workspace/api"),
    ],
)
def test_every_tool_that_takes_a_command_is_looked_at(
    tool: str, arguments: dict[str, str], repository: str
) -> None:
    need = approval_needed("auto", tool, arguments, repository)

    assert need is not None and need.risk_level == "critical"


def test_the_same_glob_inside_a_repository_is_ordinary() -> None:
    assert approval_needed("auto", "bash_exec", {"command": "rm -rf *"}, "/workspace/api") is None
