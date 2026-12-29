"""A GitHub that answers the platform's API reads from what a test sets, in place of
``agent_core.tools.github_client.request``."""

from __future__ import annotations

import re
from typing import Any

from agent_core.tools import github_client

from specifications.interfaces.agent import GithubAccess

ACCESS = GithubAccess("ghp_invented_for_tests", "https://api.github.test", "@tester")


def check_run(name: str, conclusion: str | None, status: str = "completed") -> dict[str, Any]:
    return {"name": name, "status": status, "conclusion": conclusion}


class FakeGithub:
    def __init__(self) -> None:
        self.head = ""
        self.head_ref = "agent/fix"
        self.check_runs: list[dict[str, Any]] = []
        # ``None``: the credential may not read commit statuses.
        self.statuses: list[dict[str, Any]] | None = []
        self.suites: list[dict[str, Any]] = []
        # ``None``: the credential may not read Actions.
        self.workflow_runs: list[dict[str, Any]] | None = []
        self.reviews: list[dict[str, Any]] = []
        self.pull: dict[str, Any] = {}
        self.calls: list[str] = []

    async def request(self, access: GithubAccess, method: str, path: str, **kwargs: Any) -> Any:
        self.calls.append(f"{method} {path}")
        params = kwargs.get("params") or {}
        page, per_page = int(params.get("page", 1)), int(params.get("per_page", 30))

        def part(items: list[Any]) -> list[Any]:
            return items[(page - 1) * per_page : page * per_page]

        if path.endswith("/check-runs"):
            return {"total_count": len(self.check_runs), "check_runs": part(self.check_runs)}
        if path.endswith("/status"):
            if self.statuses is None:
                raise github_client.GithubError("GitHub refused.", denied=True)
            return {"statuses": part(self.statuses)}
        if path.endswith("/check-suites"):
            return {"check_suites": part(self.suites)}
        if path.endswith("/actions/runs"):
            if self.workflow_runs is None:
                raise github_client.GithubError("GitHub refused.", denied=True)
            return {"workflow_runs": part(self.workflow_runs)}
        if path.endswith("/reviews"):
            return part(self.reviews)
        if re.search(r"/pulls/\d+$", path):
            return {"head": {"sha": self.head, "ref": self.head_ref}, **self.pull}
        raise github_client.GithubError(f"Not faked: {path}", denied=True)
